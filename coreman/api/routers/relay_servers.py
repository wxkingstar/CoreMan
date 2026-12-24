"""运行时实例（relay_servers）：列表、健康探测与目录预填、有效模型集。

实例由运行时节点注册时自动创建（每个节点按 AI 类型各一行），管理台不再手工增删改。
读：任何登录用户，但 `visibility='admins'` 的实例只对 ai_committee / platform_admin 可见，
`visibility='private'` 的实例只对所有者本人可见；
探测：ai_committee / platform_admin。
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, current_user, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.routers.model_catalog import load_catalog
from coreman.api.security import verify_csrf
from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.audit import record_audit
from coreman.core.bots.relay_policy import (
    backend_unavailable_reason,
    relay_visible,
    relay_visible_clause,
)
from coreman.core.db.models import (
    Bot,
    ChatLog,
    ModelCatalog,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
    Team,
    User,
)
from coreman.core.relay import accounts, probe
from coreman.core.relay.client import RelayClient
from coreman.core.relay.custom_providers import (
    binding_summary,
    load_bindings,
    load_bindings_for_relay,
)
from coreman.core.relay.labels import relay_label
from coreman.core.relay.models import effective_models, relay_default_model
from coreman.core.runtime_nodes.transport import online

router = APIRouter(
    prefix="/api/admin/relay-servers", tags=["relay-servers"], dependencies=[Depends(verify_csrf)]
)
# B008：同 platform_apps，require_roles(...) 不能写进参数默认值里，挪成模块级单例。
_MANAGERS = require_roles("ai_committee", "platform_admin")


async def load_relay(session: AsyncSession, relay_id: uuid.UUID) -> RelayServer:
    """按 id 取 relay，取不到就 404（relay_agent 路由复用）。"""
    relay = await session.get(RelayServer, relay_id)
    if relay is None:
        raise not_found("运行时不存在")
    return relay


async def relay_out(
    session: AsyncSession,
    relay: RelayServer,
    catalog: Sequence[ModelCatalog],
    team_names: dict[uuid.UUID, str],
    bot_counts: dict[uuid.UUID, int],
    *,
    bindings: Sequence[RelayProviderBinding] | None = None,
    node: RuntimeNode | None = None,
) -> dict[str, Any]:
    """对外视图。目录、团队名、bot 计数由调用方批量查好传进来，避免列表里逐行查库。"""
    from coreman.core.relay.observations import telemetry_view

    if node is None and relay.runtime_node_id:
        node = await session.get(RuntimeNode, relay.runtime_node_id)
    if bindings is None:
        bindings = await load_bindings_for_relay(session, relay.id)
    eff = effective_models(relay, catalog, bindings, node=node)
    cap = ((node.capabilities or {}).get(relay.model_provider) or {}) if node else {}
    return {
        "id": str(relay.id),
        "name": relay_label(relay, node),
        "runtime_node_id": str(node.id) if node else None,
        "runtime_name": node.name if node else None,
        "workspace_root": node.workspace_root if node else None,
        # 节点心跳是否新鲜，与运行时页的「在线」同源。
        "runtime_online": bool(node and online(node)),
        "unavailable_reason": backend_unavailable_reason(relay, node, bindings),
        "relay_url": relay.relay_url,
        "model_provider": relay.model_provider,
        "supported_models_mode": relay.supported_models_mode,
        "supported_models": relay.supported_models,
        "allow_subscription_models": relay.allow_subscription_models is not False,
        "effective_models": eff,
        "default_model": relay_default_model(relay, catalog, bindings, node=node),
        "provider_bindings": [binding_summary(relay, b) for b in bindings],
        "team_id": str(relay.team_id) if relay.team_id else None,
        "team_name": team_names.get(relay.team_id) if relay.team_id else None,
        "visibility": relay.visibility,
        "description": relay.description,
        "is_active": relay.is_active,
        # 个人助理：是否在助理池里，节点是否声明能隔离运行助理。
        "assistant_pool": relay.assistant_pool,
        "assistant_sandbox": bool(
            node and assistant_runtime.node_sandboxed(node, relay.model_provider)
        ),
        "rate_limit_5h_used_pct": _pct(relay.rate_limit_5h_used_pct),
        "rate_limit_5h_resets_at": relay.rate_limit_5h_resets_at,
        "rate_limit_7d_used_pct": _pct(relay.rate_limit_7d_used_pct),
        "rate_limit_7d_resets_at": relay.rate_limit_7d_resets_at,
        "rate_limit_probed_at": relay.rate_limit_probed_at,
        # 不再写入，只为滚动升级期间的旧前端保留；各席位的额度见节点列表里席位的 quota。
        "seat_quotas": relay.seat_quotas or {},
        # 当前席位登录的账号（给人看的那个：邮箱小写，OpenCode 是服务商名）与套餐：换席位后
        # 跟着变。套餐取账号额度里的，没有时取节点报的。
        "account": accounts.seat_ref(node, relay.model_provider, None).name or None,
        "plan_type": (relay.quota_observation or {}).get("plan_type") or cap.get("plan_type"),
        "health_status": relay.health_status,
        "health_checked_at": relay.health_checked_at,
        "health_detail": relay.health_detail,
        "health_latency_ms": relay.health_latency_ms,
        "health_fail_count": relay.health_fail_count,
        "relay_version": relay.relay_version,
        "relay_mode": relay.relay_mode,
        "bot_count": bot_counts.get(relay.id, 0),
        "version": relay.version,
        "created_at": relay.created_at,
        "updated_at": relay.updated_at,
        **telemetry_view(relay),
    }


def _pct(value: Any) -> float | None:
    """Numeric 列到 JSON：Decimal 前端读不了，统一转 float。"""
    return float(value) if value is not None else None


async def team_names(session: AsyncSession, team_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not team_ids:
        return {}
    rows = (await session.execute(select(Team).where(Team.id.in_(team_ids)))).scalars().all()
    return {t.id: t.name_zh for t in rows}


async def bot_counts(session: AsyncSession, relay_ids: set[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not relay_ids:
        return {}
    rows = await session.execute(
        select(Bot.relay_server_id, func.count())
        .where(Bot.relay_server_id.in_(relay_ids))
        .group_by(Bot.relay_server_id)
    )
    return {rid: count for rid, count in rows.all() if rid is not None}


async def _one_out(session: AsyncSession, relay: RelayServer) -> dict[str, Any]:
    """单条 relay 的视图：目录只取它那个 provider。"""
    team_ids: set[uuid.UUID] = {relay.team_id} if relay.team_id else set()
    return await relay_out(
        session,
        relay,
        await load_catalog(session, relay.model_provider),
        await team_names(session, team_ids),
        await bot_counts(session, {relay.id}),
    )


async def _visible_relay(session: AsyncSession, relay_id: uuid.UUID, user: User) -> RelayServer:
    """读接口的取行：不可见的实例按「不存在」处理，不泄漏它的存在性。"""
    relay = await load_relay(session, relay_id)
    if not relay_visible(user, relay):
        raise not_found("运行时不存在")
    return relay


def _make_client(relay: RelayServer) -> RelayClient:
    """建客户端：实例未绑定运行时节点时按 422 回，不要变成 500。"""
    try:
        return probe.make_client(relay)
    except Exception as exc:
        raise ApiError(422, 422, "运行时未绑定节点，无法探测") from exc


@router.get("")
async def list_relays(
    user: User = Depends(current_user),
    team_id: uuid.UUID | None = None,
    model_provider: str | None = None,
    is_active: bool | None = None,
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    # 按给人看的名字（节点名 / provider）排，内部名是节点 id，排出来没有规律。
    stmt = (
        select(RelayServer)
        .join(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .order_by(RuntimeNode.name, RelayServer.model_provider, RelayServer.id)
    )
    stmt = stmt.where(relay_visible_clause(user))
    if team_id is not None:
        stmt = stmt.where(RelayServer.team_id == team_id)
    if model_provider:
        stmt = stmt.where(RelayServer.model_provider == model_provider)
    if is_active is not None:
        stmt = stmt.where(RelayServer.is_active == is_active)
    page = await paginate(session, stmt, params)
    relays: list[RelayServer] = page["items"]
    catalog = await load_catalog(session)
    names = await team_names(session, {r.team_id for r in relays if r.team_id})
    counts = await bot_counts(session, {r.id for r in relays})
    bindings = await load_bindings(session, {r.id for r in relays})
    items = [
        await relay_out(session, r, catalog, names, counts, bindings=bindings.get(r.id, []))
        for r in relays
    ]
    return {"code": 0, "data": {**page, "items": items}}


USAGE_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


@router.get("/bot-usage")
async def bot_usage(
    relay_id: Annotated[list[uuid.UUID], Query(min_length=1, max_length=200)],
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """绑定在这些实例上的 AI 员工，以及每位员工最近 `days` 天经这个实例产生的用量。

    用量只算在这个实例上的对话（chat_logs.relay_server_id），员工换过运行时，之前在别处的用量
    不计入。与统计页一样只给聚合数字，登录成员都能看；看不到的实例按不存在处理、直接略过。
    未上报的 Token 或费用保持 null，不用 0 冒充。
    """
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await session.execute(
            select(RelayServer, RuntimeNode.name)
            .outerjoin(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
            .where(RelayServer.id.in_(set(relay_id)))
        )
    ).all()
    relays = {r.id: (r, name) for r, name in rows if relay_visible(user, r)}
    bots: list[Bot] = []
    if relays:
        bots = list(
            await session.scalars(
                select(Bot).where(Bot.relay_server_id.in_(relays)).order_by(Bot.name, Bot.id)
            )
        )
    usage: dict[tuple[uuid.UUID, uuid.UUID], Any] = {}
    if bots:
        # 聚合查询有上限，不挤占实时对话的数据库资源（同统计页）。
        await session.execute(text("SELECT set_config('statement_timeout', '5000', true)"))
        fields: list[Any] = [func.count().label("messages")]
        for key in (*USAGE_TOKENS, "cost_usd"):
            fields.append(func.sum(getattr(ChatLog, key)).label(key))
        fields += [
            func.count(ChatLog.input_tokens).label("tokens_measured"),
            func.count(ChatLog.cost_usd).label("cost_measured"),
        ]
        result = await session.execute(
            select(ChatLog.bot_id, ChatLog.relay_server_id, *fields)
            .where(
                ChatLog.bot_id.in_({b.id for b in bots}),
                ChatLog.relay_server_id.in_(relays),
                ChatLog.request_at >= since,
            )
            .group_by(ChatLog.bot_id, ChatLog.relay_server_id)
        )
        usage = {(row.bot_id, row.relay_server_id): row for row in result}
    items = []
    for bot in bots:
        relay, runtime_name = relays[bot.relay_server_id]
        row = usage.get((bot.id, relay.id))
        cost = row.cost_usd if row else None
        items.append(
            {
                "bot_id": bot.id,
                "bot_key": bot.bot_key,
                "name": bot.name,
                "avatar_url": bot.avatar_url,
                "kind": bot.kind,
                "enabled": bot.enabled,
                "model": bot.model,
                "relay_id": relay.id,
                "runtime_name": runtime_name,
                "model_provider": relay.model_provider,
                "messages": row.messages if row else 0,
                **{key: getattr(row, key) if row else None for key in USAGE_TOKENS},
                "cost_usd": float(cost) if cost is not None else None,
                "tokens_measured": row.tokens_measured if row else 0,
                "cost_measured": row.cost_measured if row else 0,
            }
        )
    return {"code": 0, "data": {"days": days, "since": since.isoformat(), "items": items}}


@router.post("/{relay_id}/probe")
async def probe_endpoint(
    relay_id: uuid.UUID,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await load_relay(session, relay_id)
    before = relay.health_status
    client: RelayClient | None = None
    try:
        client = _make_client(relay)
        health, added = await probe.probe_relay(session, relay, client)
    finally:
        if client is not None:
            await client.aclose()
    await record_audit(
        session,
        action="relay.probe",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_server",
        target_id=str(relay.id),
        diff={"health_status": [before, relay.health_status]},
        ip=client_ip(request),
    )
    await session.commit()
    return {
        "code": 0,
        "data": {
            "health": dataclasses.asdict(health),
            "added_models": added,
            "relay": await _one_out(session, relay),
        },
    }


class AssistantPoolIn(BaseModel):
    enabled: bool


@router.put("/{relay_id}/assistant-pool")
async def set_assistant_pool(
    relay_id: uuid.UUID,
    body: AssistantPoolIn,
    request: Request,
    actor: User = Depends(_MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """把实例加入或移出个人助理池；加入的条件见 `assistant_runtime.pool_admission_error`。

    先对这个实例的节点取节点锁（只锁它），与普通员工的绑定、换运行时互斥，再检查、再写。
    移出不改绑：已经绑在上面的助理仍留在这个实例，但它不再在池里，所有者之外的助理下一轮会按
    「不在助理池里」暂停并私聊通知所有者，直到管理员改绑；开通时也不再选它。
    """
    relay = await load_relay(session, relay_id)
    node = await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
    if node is not None:
        await assistant_runtime.lock_node(session, node.id)
        # 等锁期间到的心跳、可见性与池开关修改：取锁之后重读，再判、再记审计的「之前」。
        await session.refresh(relay)
        await session.refresh(node)
    if body.enabled:
        problem = await assistant_runtime.pool_admission_error(session, relay, node)
        if problem is not None:
            raise ApiError(422, 422, problem)
    before = relay.assistant_pool
    relay.assistant_pool = body.enabled
    await record_audit(
        session,
        action="relay.assistant_pool",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="relay_server",
        target_id=str(relay.id),
        diff={"assistant_pool": [before, body.enabled]},
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": await _one_out(session, relay)}


@router.get("/{relay_id}/models")
async def relay_models(
    relay_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await _visible_relay(session, relay_id, user)
    catalog = await load_catalog(session, relay.model_provider)
    bindings = await load_bindings_for_relay(session, relay.id)
    node = await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
    return {
        "code": 0,
        "data": {
            "provider": relay.model_provider,
            "mode": relay.supported_models_mode,
            "allow_subscription_models": relay.allow_subscription_models is not False,
            "models": effective_models(relay, catalog, bindings, node=node),
            "default": relay_default_model(relay, catalog, bindings, node=node),
            "provider_bindings": [binding_summary(relay, b) for b in bindings],
        },
    }
