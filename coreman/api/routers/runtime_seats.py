"""运行时席位：一个节点上同一种 AI 登录多个账号，
由平台管理员与 AI 委员会在管理台添加、登录、切换、移除。

席位与登录状态以节点为准（节点在心跳的 capabilities.<AI>.seats 里上报，操作结果也会带回最新
清单）；登录由节点上的 CLI 完成，令牌留在节点，平台只转交授权链接与浏览器页面上的认证码。
额度按账号记在 runtime_accounts（见 core/relay/accounts.py）：切换后实例上的额度换成新席位账号的，
各席位显示的是它的账号此刻的额度。
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.db.models import RelayServer, RuntimeNode, User
from coreman.core.relay import accounts, seat_probe, seat_switch
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.relay.models import Backend
from coreman.core.relay.observations import HealthObservation, save_health
from coreman.core.relay.quota import parse_quota, save_quota
from coreman.core.runtime_nodes.transport import online

router = APIRouter(prefix="/api/admin/runtime-nodes", dependencies=[Depends(verify_csrf)])
MANAGERS = require_roles("ai_committee", "platform_admin")
Provider = Backend
SEAT_ID = r"^(default|[a-f0-9]{12})$"


class SeatIn(BaseModel):
    label: str = Field(min_length=1, max_length=60)


class LoginStartIn(BaseModel):
    # Claude：oauth 浏览器登录（约一个月要重登）；token 长期令牌（setup-token，1 年）。
    method: Literal["oauth", "token"] = "oauth"


class ClaudeTokenImportIn(BaseModel):
    method: Literal["import_token"]
    token: SecretStr = Field(min_length=1, max_length=2000)


class LoginCompleteIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=100)
    # Claude 浏览器页面给出的认证码；Codex 设备码登录不需要。
    code: str | None = Field(default=None, max_length=2000)


async def target(
    session: AsyncSession, node_id: uuid.UUID, provider: str
) -> tuple[RuntimeNode, RelayServer]:
    node = await session.get(RuntimeNode, node_id)
    if node is None:
        raise not_found("运行时不存在")
    relay = await session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == node_id, RelayServer.model_provider == provider
        )
    )
    if relay is None:
        raise not_found("运行时实例不存在")
    if not node.is_active or not online(node):
        raise ApiError(409, 409, "运行时不在线，请等它上线后再操作")
    cap = (node.capabilities or {}).get(provider) or {}
    if cap.get("installed") is not True:
        raise ApiError(409, 409, "这台运行时没有安装该 AI")
    if cap.get("seat_switch_v1") is not True:
        raise ApiError(409, 409, "请先升级 Runtime，再管理席位")
    # 下面要等节点（登录还要等管理员授权），不占着数据库事务。
    await session.commit()
    return node, relay


async def seat_call(
    relay: RelayServer, request: Request, operation: str, payload: dict[str, Any]
) -> dict[str, Any]:
    try:
        return await call_agent(relay, request.app.state.cipher, operation, payload)
    except AgentError as exc:
        if exc.detail:
            raise ApiError(422, 422, exc.detail) from exc
        raise ApiError(502, 502, "席位操作未完成，请检查运行时在线状态") from exc


async def store_seats(
    session: AsyncSession, node_id: uuid.UUID, provider: str, seats: Any
) -> list[dict[str, Any]]:
    """节点在操作结果里带回的最新席位清单，先写进 capabilities，管理台不必等下一次心跳。"""
    return await seat_switch.store_seats(session, node_id, provider, seats)


async def audit(
    session: AsyncSession,
    request: Request,
    actor: User,
    action: str,
    node_id: uuid.UUID,
    diff: dict[str, Any],
) -> None:
    await record_audit(
        session,
        action=action,
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="runtime_node",
        target_id=str(node_id),
        diff=diff,
        ip=client_ip(request),
    )


def active_seat(node: RuntimeNode, provider: str) -> str:
    return accounts.active_seat(node, provider)


async def seats_out(
    session: AsyncSession, node_id: uuid.UUID, provider: str
) -> list[dict[str, Any]]:
    """返回给管理台的席位清单：每个席位带上它的账号此刻的额度。"""
    node = await session.get(RuntimeNode, node_id, populate_existing=True)
    if node is None:
        return []
    relay = await session.scalar(
        select(RelayServer)
        .where(RelayServer.runtime_node_id == node_id, RelayServer.model_provider == provider)
        .execution_options(populate_existing=True)
    )
    rows = await accounts.load_accounts(session)
    return accounts.seats_with_quota(node, provider, relay, rows, datetime.now(UTC))


@router.post("/{node_id}/{provider}/seats", status_code=201)
async def create_seat(
    node_id: uuid.UUID,
    provider: Provider,
    body: SeatIn,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _, relay = await target(session, node_id, provider)
    result = await seat_call(relay, request, "seat-create", {"label": body.label})
    await store_seats(session, node_id, provider, result.get("seats"))
    await audit(
        session,
        request,
        actor,
        "runtime.seat_create",
        node_id,
        {
            "provider": [None, provider],
            "seat": [None, result.get("seat_id")],
            "label": [None, body.label],
        },
    )
    await session.commit()
    seats = await seats_out(session, node_id, provider)
    return {"code": 0, "data": {"seat_id": result.get("seat_id"), "seats": seats}}


@router.post("/{node_id}/{provider}/seats/{seat_id}/login")
async def start_login(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    body: LoginStartIn | None = None,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """节点上的 CLI 发起登录，返回授权链接（Codex 另给一次性代码）。"""
    del actor
    node, relay = await target(session, node_id, provider)
    payload: dict[str, Any] = {"seat_id": seat_path(seat_id)}
    if body is not None and body.method == "token":
        cap = (node.capabilities or {}).get(provider) or {}
        if provider != "claude" or cap.get("claude_setup_token_v1") is not True:
            raise ApiError(422, 422, "这台运行时不支持长期令牌登录，请先升级")
        payload["method"] = "token"
    data = await seat_call(relay, request, "seat-login-start", payload)
    keys = ("session_id", "authorization_url", "user_code", "needs_code", "expires_in")
    return {"code": 0, "data": {key: data.get(key) for key in keys}}


@router.post("/{node_id}/{provider}/seats/{seat_id}/login/complete")
async def complete_login(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    body: LoginCompleteIn | ClaudeTokenImportIn,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    node, relay = await target(session, node_id, provider)
    before = accounts.seat_ref(node, provider, seat_id)
    payload: dict[str, Any] = {"seat_id": seat_path(seat_id)}
    if isinstance(body, ClaudeTokenImportIn):
        if provider != "claude" or not node.capabilities[provider].get("claude_token_import_v1"):
            raise ApiError(
                422, 422, "此席位不支持导入 Claude Token，请检查客户端类型和 Runtime 版本"
            )
        token = body.token.get_secret_value().strip()
        if not re.fullmatch(r"sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{40,}", token):
            raise ApiError(422, 422, "请粘贴完整的 Claude Code OAuth Token")
        payload.update(method="import_token", token=token)
    else:
        payload.update(session_id=body.session_id, code=body.code)
    result = await seat_call(relay, request, "seat-login-complete", payload)
    await store_seats(session, node_id, provider, result.get("seats"))
    after = accounts.seat_ref(await session.get(RuntimeNode, node_id), provider, seat_id)
    if before.active and before.account and after.account and before.account != after.account:
        # 当前席位重新登录成了另一个账号：实例上的额度是旧账号的，换成新账号的。
        await accounts.switch_seat_quota(
            session,
            relay.id,
            provider,
            old_account=before.account,
            new_account=after.account,
            seat_id=seat_id,
        )
    if isinstance(body, ClaudeTokenImportIn):
        quota = parse_quota(result.get("rate_limits"))
        if quota is not None:
            await save_quota(
                session, relay.id, quota.model_copy(update={"seat_id": seat_id, "source": "probe"})
            )
        if after.active:
            await save_health(
                session,
                relay.id,
                HealthObservation(
                    status="healthy",
                    check_kind="model",
                    seat_id=seat_id,
                    reply_verified=True,
                ),
            )
    await audit(session, request, actor, "runtime.seat_login", node_id, {"seat": [None, seat_id]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}


@router.post("/{node_id}/{provider}/refresh-login")
async def refresh_login(
    node_id: uuid.UUID,
    provider: Provider,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    node, relay = await target(session, node_id, provider)
    if not node.capabilities[provider].get("login_refresh_v1"):
        raise ApiError(409, 409, "请先升级 Runtime，再刷新登录状态")
    try:
        async with seat_switch.guard(
            request.app.state.session_factory, node_id, provider, wait_seconds=0
        ):
            before = accounts.seat_ref(node, provider, None)
            result = await seat_call(relay, request, "seat-login-refresh", {})
            states = await store_seats(session, node_id, provider, result["seats"])
            active = next(s for s in states if s["active"])
            after = accounts.seat_ref(node, provider, None)
            if after.account and before.account != after.account:
                await accounts.switch_seat_quota(
                    session,
                    relay.id,
                    provider,
                    old_account=before.account,
                    new_account=after.account,
                    seat_id=active["id"],
                )
            await audit(
                session,
                request,
                actor,
                "runtime.login_refresh",
                node_id,
                {"provider": [None, provider]},
            )
            # 先提交账号，再由节点上报健康和额度，避免把新额度记给旧账号。
            await session.commit()
            if active["login"] == "ready":
                await seat_call(relay, request, "seat-login-verify", {"seat_id": active["id"]})
    except seat_switch.SeatSwitchBusy as exc:
        raise ApiError(409, 409, "正在检测登录状态或切换席位，请稍后再试") from exc
    return {"code": 0, "data": None}


@router.post("/{node_id}/{provider}/seats/{seat_id}/activate")
async def activate_seat(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """切换当前席位：新对话用新席位，节点上进行中的对话在原席位上跑完。"""
    node, relay = await target(session, node_id, provider)
    seat = seat_path(seat_id)
    if accounts.seat_paused(relay, node, seat):
        raise ApiError(409, 409, "这个席位已暂停服务，请先恢复服务再切换")

    async def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await seat_call(relay, request, operation, payload)

    try:
        # 与自动切换共用一把锁：同一台节点同一种 AI 的换席位一次只做一个。
        async with seat_switch.guard(
            request.app.state.session_factory, node_id, provider, wait_seconds=30.0
        ):
            previous = await seat_switch.activate(session, node_id, relay, provider, seat, call)
            if previous != seat_id:
                await audit(
                    session,
                    request,
                    actor,
                    "runtime.seat_activate",
                    node_id,
                    {"seat": [previous, seat_id]},
                )
            await session.commit()
    except seat_switch.SeatSwitchBusy as exc:
        raise ApiError(409, 409, "这台运行时正在切换席位，请稍后再试") from exc
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}


@router.post("/{node_id}/{provider}/seats/{seat_id}/quota-probe")
async def probe_seat_quota(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """用这个席位读一次额度（Claude 会发一次最小请求，消耗极少量用量），写到它的账号上。"""
    _, relay = await target(session, node_id, provider)
    try:
        observed = await seat_probe.probe_seat_quota(
            session, relay, seat_path(seat_id), request.app.state.cipher
        )
    except seat_probe.SeatProbeUnsupported as exc:
        raise ApiError(409, 409, str(exc)) from exc
    except AgentError as exc:
        if exc.detail:
            raise ApiError(422, 422, exc.detail) from exc
        raise ApiError(502, 502, "席位操作未完成，请检查运行时在线状态") from exc
    await audit(
        session, request, actor, "runtime.seat_quota_probe", node_id, {"seat": [None, seat_id]}
    )
    await session.commit()
    seats = await seats_out(session, node_id, provider)
    return {"code": 0, "data": {"observed": observed, "seats": seats}}


@router.delete("/{node_id}/{provider}/seats/{seat_id}")
async def remove_seat(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _, relay = await target(session, node_id, provider)
    result = await seat_call(relay, request, "seat-remove", {"seat_id": seat_path(seat_id)})
    await store_seats(session, node_id, provider, result.get("seats"))
    # 节点上已经移除：等应答期间别处改过这个实例时，在最新的一行上改。用 select 而不是 get：
    # get 加锁时核对会话里旧对象的版本，对不上会报冲突。
    row = await session.scalar(
        select(RelayServer)
        .where(RelayServer.id == relay.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is not None and seat_id in (row.seat_quotas or {}):
        row.seat_quotas = {k: v for k, v in (row.seat_quotas or {}).items() if k != seat_id}
    await audit(session, request, actor, "runtime.seat_remove", node_id, {"seat": [seat_id, None]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}


@router.post("/{node_id}/{provider}/seats/{seat_id}/pause")
async def pause_seat(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """暂停这个席位的服务。它是当前席位时，这个实例不再接新员工，上面的员工马上各走一次自动切换
    （本机别的可用席位优先，其次换到别的运行时；手上有对话的等这一轮做完再换），结果记进自动切换
    记录。只改平台的记录，不连节点，节点离线也能暂停。"""
    return await set_paused(node_id, provider, seat_id, True, request, actor, session)


@router.post("/{node_id}/{provider}/seats/{seat_id}/resume")
async def resume_seat(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """恢复这个席位的服务。已经换走的员工不会自动换回来。"""
    return await set_paused(node_id, provider, seat_id, False, request, actor, session)


async def set_paused(
    node_id: uuid.UUID,
    provider: str,
    seat_id: str,
    paused: bool,
    request: Request,
    actor: User,
    session: AsyncSession,
) -> dict[str, Any]:
    seat = seat_path(seat_id)
    # 与心跳同一个加锁顺序：先节点（KEY SHARE），再实例。
    node = await session.get(RuntimeNode, node_id, with_for_update={"key_share": True})
    relay = await session.scalar(
        select(RelayServer)
        .where(RelayServer.runtime_node_id == node_id, RelayServer.model_provider == provider)
        .with_for_update()
    )
    if node is None or relay is None:
        raise not_found("运行时实例不存在")
    known = {
        str(s.get("id"))
        for s in ((node.capabilities or {}).get(provider) or {}).get("seats") or []
        if isinstance(s, dict)
    }
    if seat not in known:
        raise not_found("席位不存在")
    before = list(relay.paused_seats or [])
    if paused == (seat in before):
        await session.commit()
        return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}
    relay.paused_seats = sorted({*before, seat}) if paused else [s for s in before if s != seat]
    active = accounts.active_seat(node, provider) == seat
    await audit(
        session,
        request,
        actor,
        "runtime.seat_pause" if paused else "runtime.seat_resume",
        node_id,
        {"provider": [None, provider], "seat": [None, seat]},
    )
    await session.commit()
    mode = await auto_switch.mode(request.app.state.settings_store)
    if paused and active:
        auto_switch_act.start_move_off_paused(
            request.app.state.session_factory,
            request.app.state.settings_store,
            request.app.state.cipher,
            relay_id=relay.id,
        )
    return {
        "code": 0,
        "data": {
            "seats": await seats_out(session, node_id, provider),
            # 当前席位暂停、自动切换开着时，上面的员工正在被换走。
            "moving": paused and active and mode == "on",
            "auto_switch_mode": mode,
        },
    }


def seat_path(seat_id: str) -> str:
    if not re.fullmatch(SEAT_ID, seat_id):
        raise ApiError(422, 422, "席位标识无效")
    return seat_id
