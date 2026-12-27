"""MCP 技能的账号池：管理台开关与账号授权，以及员工每轮挂载的代理端点。"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api import mcp_rpc
from coreman.api.deps import current_user, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.routers.skill_catalog import audited, require_manager
from coreman.api.security import verify_csrf
from coreman.core.bots.events import notify_bot_changed
from coreman.core.db.models import (
    Bot,
    BotSkill,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpAccount,
    SkillMcpPool,
    User,
)
from coreman.core.knowledge import global_skills
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge import mcp_pool as pool
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.timeutils import utcnow

admin_router = APIRouter(prefix="/api/admin", tags=["skills"], dependencies=[Depends(verify_csrf)])
router = APIRouter(tags=["skills"])
MAX_BODY = 1_048_576
# 找替账号池授权的节点时最多问几个实例。
LOGIN_PROBES = 20


class PoolIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class LoginCompleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_id: str = Field(min_length=8, max_length=4000)
    callback_url: str = Field(min_length=1, max_length=8000)
    label: str = Field(default="", max_length=100)


class AccountIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str | None = Field(default=None, min_length=1, max_length=100)
    enabled: bool | None = None


def account_out(row: SkillMcpAccount, names: dict[uuid.UUID, str | None]) -> dict[str, Any]:
    now = utcnow()
    today = now.date()
    cooling = row.cooldown_until is not None and row.cooldown_until > now
    return {
        "id": row.id,
        "label": row.label,
        "enabled": row.enabled,
        "status": row.status,
        "cooling_until": row.cooldown_until if cooling else None,
        "last_limited_at": row.last_limited_at,
        "limited_today": row.limited_count
        if row.last_limited_at and row.last_limited_at.date() == today
        else 0,
        "usage_today": row.usage_count if row.usage_day == today else 0,
        "last_used_at": row.last_used_at,
        "last_error": row.last_error,
        "authorized_by": names.get(row.authorized_by),
        "authorized_at": row.authorized_at,
    }


async def pool_skill(session: AsyncSession, identity: uuid.UUID) -> Skill:
    row = await session.get(Skill, identity)
    if row is None or row.deleted_at is not None:
        raise not_found("技能不存在")
    return row


async def pool_out(session: AsyncSession, skill: Skill) -> dict[str, Any]:
    accounts = list(
        await session.scalars(
            select(SkillMcpAccount)
            .where(SkillMcpAccount.skill_id == skill.id)
            .order_by(SkillMcpAccount.created_at)
        )
    )
    ids = {row.authorized_by for row in accounts}
    names = {
        user.id: user.display_name or user.login_name
        for user in await session.scalars(select(User).where(User.id.in_(ids)))
    }
    return {
        "enabled": await pool.pooled(session, skill.id),
        "poolable": pool.poolable(skill) is None,
        "accounts": [account_out(row, names) for row in accounts],
    }


@admin_router.get("/skills/{identity}/mcp-pool")
async def get_pool(
    identity: uuid.UUID,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    require_manager(actor)
    return {"code": 0, "data": await pool_out(session, await pool_skill(session, identity))}


@admin_router.put("/skills/{identity}/mcp-pool")
async def set_pool(
    identity: uuid.UUID,
    body: PoolIn,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """打开或关闭账号池。已装的员工各排一次重装：打开时去掉直连的那一项（改由平台每轮挂载代理），
    关闭时恢复按员工授权的直连。"""
    require_manager(actor)
    skill = await session.get(Skill, identity, with_for_update={"read": True})
    if skill is None or skill.deleted_at is not None:
        raise not_found("技能不存在")
    entry = await session.get(SkillMcpPool, identity, with_for_update=True)
    if body.enabled == (entry is not None):
        return {"code": 0, "data": await pool_out(session, skill)}
    if body.enabled:
        if reason := pool.poolable(skill):
            raise ApiError(422, 422, reason)
        session.add(SkillMcpPool(skill_id=identity, set_by=actor.id))
    else:
        if await global_skills.is_global(session, identity):
            raise ApiError(409, 409, "这是全局技能，关闭账号池后员工要各自授权；请先取消全局")
        await session.delete(entry)
    await session.flush()
    bot_ids = list(
        await session.scalars(
            select(BotSkill.bot_id)
            .where(BotSkill.skill_id == identity, BotSkill.status == "installed")
            .order_by(BotSkill.bot_id)
        )
    )
    reinstalled = 0
    for bot_id in bot_ids:
        # 与安装、卸载同一顺序：先锁员工，再看安装行；等锁时刚被卸载的不再装回来。
        bot = await session.scalar(select(Bot).where(Bot.id == bot_id).with_for_update())
        row = await session.get(BotSkill, (bot_id, identity))
        if bot is None or row is None or row.status != "installed":
            continue
        reinstalled += 1
        if not bot.relay_server_id:
            continue
        await installs.reinstall_after_switch(
            session, request.app.state.cipher, bot=bot, rows=[row], actor=actor
        )
        await notify_bot_changed(session, bot.id)
    await audited(
        session,
        request,
        actor,
        "skill.mcp_pool_on" if body.enabled else "skill.mcp_pool_off",
        str(identity),
        {"mcp_pool": [not body.enabled, body.enabled], "reinstalled": [None, reinstalled]},
    )
    return {"code": 0, "data": await pool_out(session, skill)}


async def login_relays(session: AsyncSession) -> list[RelayServer]:
    """能替账号池授权的候选实例：平台的公共实例（不用个人运行时、个人助理池），Claude 优先。"""
    rows = list(
        await session.scalars(
            select(RelayServer)
            .join(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
            .where(
                RelayServer.is_active.is_(True),
                RelayServer.visibility == "all",
                RelayServer.assistant_pool.is_(False),
                RuntimeNode.is_active.is_(True),
            )
        )
    )
    rows.sort(key=lambda r: (r.model_provider != "claude", r.name))
    return rows[:LOGIN_PROBES]


@admin_router.post("/skills/{identity}/mcp-pool/login")
async def login_start(
    identity: uuid.UUID,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """找一台能替账号池授权的节点发起登录，返回授权链接。"""
    require_manager(actor)
    skill = await pool_skill(session, identity)
    if not await pool.pooled(session, identity):
        raise ApiError(409, 409, "请先打开账号池")
    try:
        url = pool.upstream_url(request.app.state.cipher, skill)
    except pool.PoolError as exc:
        raise ApiError(422, 422, exc.reason) from exc
    relays = await login_relays(session)
    await session.commit()
    cipher = request.app.state.cipher
    for relay in relays:
        try:
            if (await call_agent(relay, cipher, "ping")).get("mcp_pool_login") != 1:
                continue
            data = await call_agent(relay, cipher, "mcp-pool-login-start", {"url": url})
        except AgentError as exc:
            if exc.detail:
                raise ApiError(422, 422, exc.detail) from exc
            continue
        login_id = pool.seal_login(
            cipher,
            relay_id=relay.id,
            node_session=str(data.get("session_id", "")),
            skill_id=identity,
            actor_id=actor.id,
        )
        return {
            "code": 0,
            "data": {
                "login_id": login_id,
                "authorization_url": data.get("authorization_url"),
                "expires_in": data.get("expires_in"),
            },
        }
    raise ApiError(
        409,
        409,
        "没有能替账号池授权的运行时节点：需要一台在线的 Linux 节点装有 Claude Code 并已升级",
    )


@admin_router.post("/skills/{identity}/mcp-pool/login/complete")
async def login_complete(
    identity: uuid.UUID,
    body: LoginCompleteIn,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    require_manager(actor)
    cipher = request.app.state.cipher
    try:
        login = pool.open_login(cipher, body.login_id)
    except pool.PoolError as exc:
        raise ApiError(422, 422, exc.reason) from exc
    if login.get("skill") != str(identity) or login.get("actor") != str(actor.id):
        raise ApiError(422, 422, "授权已过期，请重新开始")
    skill = await pool_skill(session, identity)
    relay = await session.get(RelayServer, uuid.UUID(login["relay"]))
    if relay is None:
        raise ApiError(422, 422, "授权已过期，请重新开始")
    try:
        url = pool.upstream_url(cipher, skill)
    except pool.PoolError as exc:
        raise ApiError(422, 422, exc.reason) from exc
    await session.commit()
    try:
        data = await call_agent(
            relay,
            cipher,
            "mcp-pool-login-complete",
            {"session_id": login["session"], "callback_url": body.callback_url},
        )
    except AgentError as exc:
        raise ApiError(422, 422, exc.detail or "授权操作未完成，请检查运行时在线状态") from exc
    raw = data.get("credentials")
    try:
        issuer = str(raw.get("issuer") or "") if isinstance(raw, dict) else ""
        credentials = pool.credentials_from_node(
            raw, await pool.discover_token_endpoint(issuer, url)
        )
        await pool.verify(url, credentials)
    except pool.PoolError as exc:
        raise ApiError(422, 422, exc.reason) from exc
    if not await pool.pooled(session, identity):
        raise ApiError(409, 409, "账号池已关闭")
    count = len(
        list(
            await session.scalars(
                select(SkillMcpAccount.id).where(SkillMcpAccount.skill_id == identity)
            )
        )
    )
    now = utcnow()
    account = SkillMcpAccount(
        skill_id=identity,
        label=body.label.strip() or f"账号 {count + 1}",
        credentials_enc=pool.seal(cipher, credentials),
        authorized_by=actor.id,
        authorized_at=now,
    )
    session.add(account)
    await session.flush()
    await audited(
        session,
        request,
        actor,
        "skill.mcp_pool_account_add",
        str(identity),
        {"account": [None, str(account.id)], "label": [None, account.label]},
    )
    return {"code": 0, "data": await pool_out(session, skill)}


async def pool_account(
    session: AsyncSession, identity: uuid.UUID, account_id: uuid.UUID
) -> SkillMcpAccount:
    row = await session.get(SkillMcpAccount, account_id, with_for_update=True)
    if row is None or row.skill_id != identity:
        raise not_found("账号不存在")
    return row


@admin_router.patch("/skills/{identity}/mcp-pool/accounts/{account_id}")
async def update_account(
    identity: uuid.UUID,
    account_id: uuid.UUID,
    body: AccountIn,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    require_manager(actor)
    skill = await pool_skill(session, identity)
    row = await pool_account(session, identity, account_id)
    diff: dict[str, Any] = {}
    if body.label is not None and body.label.strip() != row.label:
        diff["label"] = [row.label, body.label.strip()]
        row.label = body.label.strip()
    if body.enabled is not None and body.enabled != row.enabled:
        diff["enabled"] = [row.enabled, body.enabled]
        row.enabled = body.enabled
        if body.enabled:
            # 重新启用即人工确认过：清掉暂停，下次调用就能轮到它。
            row.cooldown_until = None
    if diff:
        await audited(
            session, request, actor, "skill.mcp_pool_account_update", str(account_id), diff
        )
    return {"code": 0, "data": await pool_out(session, skill)}


@admin_router.delete("/skills/{identity}/mcp-pool/accounts/{account_id}")
async def delete_account(
    identity: uuid.UUID,
    account_id: uuid.UUID,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """从池里移除账号，平台删掉它的令牌（要彻底撤销请到该服务的账号设置里移除授权）。"""
    require_manager(actor)
    skill = await pool_skill(session, identity)
    row = await pool_account(session, identity, account_id)
    label = row.label
    await session.delete(row)
    await session.flush()
    await audited(
        session,
        request,
        actor,
        "skill.mcp_pool_account_remove",
        str(identity),
        {"account": [str(account_id), None], "label": [label, None]},
    )
    return {"code": 0, "data": await pool_out(session, skill)}


@router.post(pool.API_PATH + "{skill_id}")
async def proxy(
    skill_id: uuid.UUID, request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    """员工经账号池调用远程 MCP：令牌是这一轮挂载时签的，每次请求重新核对员工与技能。"""
    if "origin" in request.headers:
        raise ApiError(403, 403, "Browser origins are not supported")
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or len(auth) > 4096:
        raise ApiError(401, 401, "Invalid skill capability")
    cipher = request.app.state.cipher
    try:
        _, skill = await pool.caller_scope(session, cipher, auth[7:], skill_id)
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ApiError(401, 401, "Invalid skill capability") from None
    parsed = mcp_rpc.parse(await mcp_rpc.read_body(request, MAX_BODY), request.headers)
    if isinstance(parsed, Response):
        return parsed
    rid, method, params = parsed
    hello = mcp_rpc.hello(rid, method, params, f"skill_{skill.name}")
    if hello is not None:
        return hello
    if method == "ping":
        return mcp_rpc.response({"jsonrpc": "2.0", "id": rid, "result": {}})
    if method not in ("tools/list", "tools/call"):
        return mcp_rpc.error(rid, -32601, "Method not found")
    try:
        reply = await pool.call(session, cipher, skill, rid, method, params)
    except pool.PoolError as exc:
        return mcp_rpc.error(rid, -32603, exc.reason)
    return mcp_rpc.response(reply)


@router.get(pool.API_PATH + "{skill_id}")
async def proxy_no_sse() -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})
