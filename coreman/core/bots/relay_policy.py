"""Relay 可见性与模型校验。API 路由与 worker 共用。

原先住在 `coreman/api/routers/relay_servers.py` / `bots.py` 里，被限流自动切换
拉了进来：worker 不该为了两个判定去 import FastAPI 路由模块。原位置改成再导出，既有导入
路径与测试一字不改。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayProviderBinding, RelayServer, RuntimeNode, User
from coreman.core.errors import ApiError
from coreman.core.relay import accounts
from coreman.core.relay.custom_providers import (
    CustomProviderError,
    has_valid_external_binding,
    is_ext_model,
    load_bindings_for_relay,
    validate_external_model,
)
from coreman.core.relay.models import effective_models, load_catalog, supports_effort

MANAGER_ROLES = ("ai_committee", "platform_admin")


def relay_visible(user: User, relay: RelayServer) -> bool:
    """能否选这个实例（bots 路由复用）：visibility='admins' 只对 managers，
    'private' 只对所有者本人，managers 也不例外。"""
    if relay.visibility == "private":
        return relay.owner_id == user.id
    return relay.visibility == "all" or user.role in MANAGER_ROLES


def member_can_use(
    user: User,
    relay: RelayServer,
    *,
    bot_team_id: uuid.UUID | None,
    creator_team_id: uuid.UUID | None,
) -> bool:
    """把 `user` 当普通成员看，这个实例能不能用：可见性与团队策略都不看管理者身份。

    无人值守的自动切换用它（没有人在场确认）：只去所有人可见的公共池实例、员工或创建人所在
    团队的实例，以及 `user` 本人的私有实例；「仅管理员可见」和别的团队的实例一律不去。
    """
    if relay.visibility == "private":
        visible = relay.owner_id == user.id
    else:
        visible = relay.visibility == "all"
    teams = {t for t in (bot_team_id, creator_team_id) if t is not None}
    return visible and (relay.team_id is None or relay.team_id in teams)


def relay_visible_clause(user: User) -> ColumnElement[bool]:
    """relay_visible 的 SQL 版，用于列表查询。"""
    clause = or_(
        RelayServer.visibility == "all",
        and_(RelayServer.visibility == "private", RelayServer.owner_id == user.id),
    )
    if user.role in MANAGER_ROLES:
        clause = or_(clause, RelayServer.visibility == "admins")
    return clause


def relay_available(relay: RelayServer) -> bool:
    """实例能承接机器人：已启用且属于某个运行时节点（独立中继实例已不再支持）。"""
    return bool(relay.is_active) and relay.runtime_node_id is not None


def backend_unavailable_reason(
    relay: RelayServer,
    node: RuntimeNode | None,
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> str | None:
    """Only admission is gated; existing bots continue to run unchanged."""
    if not relay_available(relay) or node is None or not node.is_active:
        return "disabled"
    if (node.root_change or {}).get("status") == "pending":
        return "root_pending"
    cap = (node.capabilities or {}).get(relay.model_provider, {})
    if cap.get("installed") is False:
        return "not_installed"
    if cap.get("installed") is not True:
        return "unknown"
    if cap.get("login") == "required":
        # 纯外部 API 节点没有本地订阅登录：只要节点支持外部供应商且绑定有效，实例对外部模型可用。
        if not (
            cap.get("custom_provider_v1") is True
            and has_valid_external_binding(relay, bindings, node=node)
        ):
            return "login_required"
    elif cap.get("login") != "ready":
        return "unknown"
    if accounts.seat_paused(relay, node):
        return "seat_paused"
    return None


async def validate_backend_ready(session: AsyncSession, relay: RelayServer) -> None:
    node = await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
    bindings = await load_bindings_for_relay(session, relay.id)
    reason = backend_unavailable_reason(relay, node, bindings)
    if reason:
        message = {
            "disabled": "目标运行时未启用",
            "root_pending": "项目主目录修改等待 Runtime 确认",
            "not_installed": "AI 未安装",
            "login_required": "AI 未登录",
            "unknown": "AI 状态未知，请升级 Runtime 并确认登录状态",
            "seat_paused": "这个运行时的当前席位已暂停服务",
        }[reason]
        raise ApiError(422, 422, message)


async def validate_model_for_relay(
    session: AsyncSession, relay: RelayServer | None, model: str, effort: str | None
) -> None:
    """模型必须落在目标 relay 的有效集内；未绑 relay 时只要求在目录里且未退役。"""
    catalog = await load_catalog(session)
    bindings = None
    node = None
    if relay:
        bindings = await load_bindings_for_relay(session, relay.id)
        node = (
            await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
        )
        if is_ext_model(model):
            try:
                await validate_external_model(session, relay, model, node=node, bindings=bindings)
            except CustomProviderError as exc:
                raise ApiError(422, 422, str(exc)) from exc
        allowed = effective_models(relay, catalog, bindings, node=node)
    else:
        allowed = [r.model for r in catalog if not r.retired]
    if model not in allowed:
        raise ApiError(422, 422, "模型不在目标运行时的有效模型集内" if relay else "模型不在目录中")
    if effort and not supports_effort(model, effort, catalog, bindings):
        raise ApiError(422, 422, f"该模型不支持 {effort}")
