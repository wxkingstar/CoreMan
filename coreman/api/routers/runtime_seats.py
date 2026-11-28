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
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.db.models import RelayServer, RuntimeNode, User
from coreman.core.relay import accounts, seat_probe
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.relay.models import Backend
from coreman.core.runtime_nodes.transport import online

router = APIRouter(prefix="/api/admin/runtime-nodes", dependencies=[Depends(verify_csrf)])
MANAGERS = require_roles("ai_committee", "platform_admin")
Provider = Backend
SEAT_ID = r"^(default|[a-f0-9]{12})$"


class SeatIn(BaseModel):
    label: str = Field(min_length=1, max_length=60)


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
    from coreman.api.routers.runtime_protocol import SeatState

    states = [SeatState.model_validate(s).model_dump() for s in (seats or [])][:21]
    node = await session.get(RuntimeNode, node_id, with_for_update=True)
    if node is not None:
        caps = dict(node.capabilities or {})
        previous = active_seat(node, provider)
        entry = {**(caps.get(provider) or {}), "seats": states}
        active = next((s for s in states if s.get("active")), None)
        if active is not None:
            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
            if active.get("id") != previous:
                # 套餐与验证状态是旧席位的：先去掉，下一次心跳带来新席位的。
                entry.pop("plan_type", None)
                entry.pop("account_verified", None)
        caps[provider] = entry
        node.capabilities = caps
    return states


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
    seats = ((node.capabilities or {}).get(provider) or {}).get("seats") or []
    return next((s["id"] for s in seats if s.get("active")), "default")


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
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """节点上的 CLI 发起登录，返回授权链接（Codex 另给一次性代码）。"""
    del actor
    _, relay = await target(session, node_id, provider)
    data = await seat_call(relay, request, "seat-login-start", {"seat_id": seat_path(seat_id)})
    keys = ("session_id", "authorization_url", "user_code", "needs_code", "expires_in")
    return {"code": 0, "data": {key: data.get(key) for key in keys}}


@router.post("/{node_id}/{provider}/seats/{seat_id}/login/complete")
async def complete_login(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    body: LoginCompleteIn,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    node, relay = await target(session, node_id, provider)
    before = accounts.seat_ref(node, provider, seat_id)
    result = await seat_call(
        relay,
        request,
        "seat-login-complete",
        {"seat_id": seat_path(seat_id), "session_id": body.session_id, "code": body.code},
    )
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
    await audit(session, request, actor, "runtime.seat_login", node_id, {"seat": [None, seat_id]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}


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
    previous = active_seat(node, provider)
    old_account = accounts.seat_ref(node, provider, None).account
    # 新席位的账号取切换前清单里它自己那一项（备用席位的账号是节点逐个查出来的）；未升级的节点
    # 在切换结果里给新当前席位的仍是旧账号，不能用。清单里没有时才用切换结果里的。
    new_account = accounts.seat_ref(node, provider, seat_id).account
    known = next(
        (
            s.get("account")
            for s in ((node.capabilities or {}).get(provider) or {}).get("seats") or []
            if isinstance(s, dict) and s.get("id") == seat_id
        ),
        None,
    )
    result = await seat_call(relay, request, "seat-activate", {"seat_id": seat_path(seat_id)})
    reported = result.get("seats")
    if known and previous != seat_id:
        # 同样的原因，存进 capabilities 的新当前席位也用切换前清单里的账号，下一次心跳会覆盖。
        reported = [
            {**s, "account": known} if isinstance(s, dict) and s.get("id") == seat_id else s
            for s in reported or []
        ]
    await store_seats(session, node_id, provider, reported)
    if previous != seat_id:
        if not new_account:
            fresh = await session.get(RuntimeNode, node_id)
            new_account = accounts.seat_ref(fresh, provider, None).account
        await accounts.switch_seat_quota(
            session,
            relay.id,
            provider,
            old_account=old_account,
            new_account=new_account,
            seat_id=seat_id,
        )
        await audit(
            session, request, actor, "runtime.seat_activate", node_id, {"seat": [previous, seat_id]}
        )
    await session.commit()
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
    row = await session.get(RelayServer, relay.id, with_for_update=True)
    if row is not None and seat_id in (row.seat_quotas or {}):
        row.seat_quotas = {k: v for k, v in (row.seat_quotas or {}).items() if k != seat_id}
    await audit(session, request, actor, "runtime.seat_remove", node_id, {"seat": [seat_id, None]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}


def seat_path(seat_id: str) -> str:
    if not re.fullmatch(SEAT_ID, seat_id):
        raise ApiError(422, 422, "席位标识无效")
    return seat_id
