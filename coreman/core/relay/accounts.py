"""运行时账号：席位 → 账号的解析、账号的额度行，以及它在实例额度列上的投影。

额度属于席位登录的账号。节点在心跳的 capabilities.<AI>.seats 里上报各席位的账号，平台据此把
「节点 + AI + 席位」解析成账号，额度写在 `runtime_accounts`；实例上的 rate_limit_* 与
quota_observation 只是当前席位账号的投影，读这些列的地方不用改。

加锁顺序（所有事务一致，避免死锁）：账号行（多行时按账号排序）→ 实例行（按 id）。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode

# 一份额度状态的六项，键名就是实例上的列名：账号行与实例行用同一套规则合并上报。
QUOTA_FIELDS = (
    "rate_limit_5h_used_pct",
    "rate_limit_5h_resets_at",
    "rate_limit_7d_used_pct",
    "rate_limit_7d_resets_at",
    "rate_limit_probed_at",
    "quota_observation",
)


@dataclass(frozen=True)
class SeatRef:
    """一个席位登录的账号。`account` 是记额度用的键（小写；读不到为空串），`active` 表示它是不是
    节点上的当前席位，`name` 是给人看的账号。

    Claude、Codex 的键就是小写邮箱，`name` 与它相同。OpenCode 节点只报服务商名，同名的几个席位
    各用各的 API Key、额度互不相干，所以键按席位区分（`服务商名#节点 id:席位 id`），`name` 仍是
    节点报的服务商名：界面、接口、命令行里只出现 `name`，不出现键。
    """

    account: str
    active: bool
    name: str


def _norm(value: object) -> str:
    return str(value or "").strip().casefold()


def seat_ref(node: RuntimeNode | None, provider: str, seat_id: str | None) -> SeatRef:
    """节点 + AI + 席位 → 账号。`seat_id` 为空（旧节点的上报不带席位号）按当前席位算；
    节点没有上报席位清单时只有一个席位，也按当前席位算。清单里找不到的席位解析不出账号。"""
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    seats = [s for s in (cap.get("seats") or []) if isinstance(s, dict)]
    current = next((s for s in seats if s.get("active")), None)
    if current is None:
        reported, seat, active = cap.get("account"), "default", True
    elif seat_id is None or seat_id == current.get("id"):
        reported, seat, active = current.get("account"), str(current.get("id") or ""), True
    else:
        found = next((s for s in seats if s.get("id") == seat_id), None)
        reported, seat, active = (found.get("account") if found is not None else ""), seat_id, False
    key = _norm(reported)
    if provider != "opencode":
        return SeatRef(key, active, key)
    if key and node is not None:
        key = f"{key}#{node.id}:{seat}".casefold()
    return SeatRef(key, active, str(reported or "").strip())


async def lock(
    session: AsyncSession, provider: str, accounts: list[str]
) -> dict[str, RuntimeAccount]:
    """取（没有就建空行）并锁住这些账号的额度行；按账号排序加锁。空账号跳过。"""
    names = sorted({a for a in accounts if a})
    for name in names:
        await session.execute(
            insert(RuntimeAccount).values(provider=provider, account=name).on_conflict_do_nothing()
        )
    if not names:
        return {}
    rows = await session.scalars(
        select(RuntimeAccount)
        .where(RuntimeAccount.provider == provider, RuntimeAccount.account.in_(names))
        .order_by(RuntimeAccount.account)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.account: row for row in rows}


def relay_state(relay: RelayServer) -> dict[str, Any]:
    return {field: getattr(relay, field) for field in QUOTA_FIELDS}


def account_state(account: RuntimeAccount) -> dict[str, Any]:
    return {
        "rate_limit_5h_used_pct": account.five_hour_used_pct,
        "rate_limit_5h_resets_at": account.five_hour_resets_at,
        "rate_limit_7d_used_pct": account.seven_day_used_pct,
        "rate_limit_7d_resets_at": account.seven_day_resets_at,
        "rate_limit_probed_at": account.probed_at,
        "quota_observation": account.observation,
    }


def _decimal(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _window_time(observation: Mapping[str, Any], name: str) -> datetime | None:
    try:
        return datetime.fromisoformat(
            str(((observation.get("windows") or {}).get(name) or {})["observed_at"])
        )
    except (KeyError, TypeError, ValueError):
        return None


def store(account: RuntimeAccount, state: Mapping[str, Any], now: datetime) -> None:
    """把一份额度状态写到账号行上。"""
    observation = dict(state.get("quota_observation") or {})
    observation["shared_from"] = None
    account.five_hour_used_pct = _decimal(state.get("rate_limit_5h_used_pct"))
    account.five_hour_resets_at = state.get("rate_limit_5h_resets_at")
    account.seven_day_used_pct = _decimal(state.get("rate_limit_7d_used_pct"))
    account.seven_day_resets_at = state.get("rate_limit_7d_resets_at")
    account.five_hour_observed_at = (
        _window_time(observation, "five_hour") if account.five_hour_used_pct is not None else None
    )
    account.seven_day_observed_at = (
        _window_time(observation, "seven_day") if account.seven_day_used_pct is not None else None
    )
    account.probed_at = state.get("rate_limit_probed_at")
    account.observation = observation
    account.plan_type = observation.get("plan_type")
    account.updated_at = now


def projection(account: RuntimeAccount, *, shared_from: uuid.UUID | None) -> dict[str, Any]:
    """账号行投到实例额度列上的值。`shared_from` 是带来这次数值的实例（自己上报的为空）。"""
    state = account_state(account)
    if account.observation is not None:
        state["quota_observation"] = {
            **account.observation,
            "shared_from": str(shared_from) if shared_from else None,
        }
    return state


async def instances_on(
    session: AsyncSession, provider: str, account: str, *, among: list[uuid.UUID] | None = None
) -> list[uuid.UUID]:
    """当前席位登录着这个账号的启用实例。给了 `among` 时只在这些实例里按库里最新的节点状态重查
    （拿到实例锁之后用：并发的换席位以锁内看到的为准）。"""
    stmt = (
        select(RelayServer.id, RuntimeNode)
        .join(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .where(
            RelayServer.model_provider == provider,
            RelayServer.is_active.is_(True),
            RuntimeNode.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if among is not None:
        stmt = stmt.where(RelayServer.id.in_(among))
    rows = await session.execute(stmt)
    return [rid for rid, node in rows if seat_ref(node, provider, None).account == account]
