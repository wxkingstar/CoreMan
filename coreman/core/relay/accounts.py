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
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    RelayServer,
    RuntimeAccount,
    RuntimeAccountReading,
    RuntimeNode,
)
from coreman.core.logging import get_logger

log = get_logger(__name__)

# 一份额度状态的六项，键名就是实例上的列名：账号行与实例行用同一套规则合并上报。
QUOTA_FIELDS = (
    "rate_limit_5h_used_pct",
    "rate_limit_5h_resets_at",
    "rate_limit_7d_used_pct",
    "rate_limit_7d_resets_at",
    "rate_limit_probed_at",
    "quota_observation",
)
EMPTY_STATE: dict[str, Any] = dict.fromkeys(QUOTA_FIELDS)


# 撞限后按哪些窗口估恢复时间：用量到这个百分比的窗口才算「是它用完了」。
EXHAUSTED_PCT = Decimal("90")
# 撞了限但看不出是哪个窗口：过这么久再试。
RETRY_AFTER = timedelta(minutes=30)
# 额度历史：数值动了不到这么多个百分点、离上一条又不到这么久的读数不另记一条。
READING_STEP = Decimal("1")
READING_INTERVAL = timedelta(minutes=10)
# 两次读数的重置时间差在这以内算同一个窗口（有的 AI 报的是「还剩多少秒」，换算出来差几秒）。
SAME_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True)
class SeatRef:
    """一个席位登录的账号。`account` 是记额度用的键（小写；读不到为空串），`active` 表示它是不是
    节点上的当前席位，`name` 是给人看的账号。

    Claude、Codex 的键就是小写邮箱，`name` 与它相同。Claude 用长期令牌登录的席位读不到邮箱，
    键按席位区分（`token#节点 id:席位 id`），`name` 是席位名。OpenCode 节点只报服务商名，
    同名的几个席位各用各的 API Key、额度互不相干，所以键按席位区分（`服务商名#节点 id:席位 id`），
    `name` 仍是节点报的服务商名：界面、接口、命令行里只出现 `name`，不出现键。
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
    entry = current
    if current is None:
        reported, seat, active = cap.get("account"), "default", True
    elif seat_id is None or seat_id == current.get("id"):
        reported, seat, active = current.get("account"), str(current.get("id") or ""), True
    else:
        entry = next((s for s in seats if s.get("id") == seat_id), None)
        reported, seat, active = (entry.get("account") if entry else ""), seat_id, False
    key = _norm(reported)
    if provider == "claude" and not key and node is not None and entry is not None:
        if entry.get("auth") == "token":
            return SeatRef(
                f"token#{node.id}:{seat}".casefold(), active, str(entry.get("label") or "")
            )
    if provider != "opencode":
        return SeatRef(key, active, key)
    if key and node is not None:
        key = f"{key}#{node.id}:{seat}".casefold()
    return SeatRef(key, active, str(reported or "").strip())


def active_seat(node: RuntimeNode | None, provider: str) -> str:
    """节点上这种 AI 的当前席位；没报席位清单的旧节点只有 default。"""
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    seats = [s for s in (cap.get("seats") or []) if isinstance(s, dict)]
    return next((str(s.get("id")) for s in seats if s.get("active")), "default")


def seat_paused(
    relay: RelayServer | None, node: RuntimeNode | None, seat_id: str | None = None
) -> bool:
    """这个席位（不给就是节点上的当前席位）被管理员暂停了服务。"""
    if relay is None or not relay.paused_seats:
        return False
    return (seat_id or active_seat(node, relay.model_provider)) in relay.paused_seats


async def lock_node(session: AsyncSession, relay_id: uuid.UUID) -> None:
    """改实例行之前先给它所在的节点行加 KEY SHARE 锁，和心跳「先锁节点、再改实例」同一顺序。

    同一事务里第二次改同一实例行时，PostgreSQL 会重查外键、给节点行加 KEY SHARE；那时实例行
    已经被我们锁着，正好撞上持有节点 FOR UPDATE、等着改这一行的心跳，互相等成死锁。
    """
    node_id = select(RelayServer.runtime_node_id).where(RelayServer.id == relay_id)
    await session.execute(
        select(RuntimeNode.id)
        .where(RuntimeNode.id == node_id.scalar_subquery())
        .with_for_update(key_share=True)
    )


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


def snapshot_state(saved: Mapping[str, Any]) -> dict[str, Any]:
    """旧版切席位时存在 relay_servers.seat_quotas 里的快照（JSON）还原成一份额度状态。"""
    state: dict[str, Any] = {}
    for field in QUOTA_FIELDS:
        value = saved.get(field)
        if value is not None and field.endswith("_pct"):
            value = Decimal(str(value))
        elif isinstance(value, str):
            value = datetime.fromisoformat(value)
        state[field] = value
    return state


def has_quota(state: Mapping[str, Any]) -> bool:
    return any(state.get(field) is not None for field in QUOTA_FIELDS)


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


def _same_window(a: datetime | None, b: datetime | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= SAME_WINDOW


def _moved(old: Decimal | None, new: Decimal | None) -> Decimal:
    """两次读数差了多少个百分点；一边有数一边没有按差了一整步算。"""
    if old is None or new is None:
        return Decimal("0") if old is new else READING_STEP
    return abs(new - old)


async def record_reading(session: AsyncSession, account: RuntimeAccount, now: datetime) -> bool:
    """账号行刚写进一次新读数：和上一条历史比有变化就记一条，返回记没记。

    记的是变化：换了窗口（重置时间变了）一定记；数值动了 `READING_STEP` 个百分点以上，或者动了
    一点但离上一条已经过了 `READING_INTERVAL` 才记。每轮对话收尾都会上报，不这样一个账号一天
    能记几千条。两个窗口都没有数的不记。
    """
    if account.five_hour_used_pct is None and account.seven_day_used_pct is None:
        return False
    last = await session.scalar(
        select(RuntimeAccountReading)
        .where(
            RuntimeAccountReading.provider == account.provider,
            RuntimeAccountReading.account == account.account,
        )
        .order_by(RuntimeAccountReading.observed_at.desc(), RuntimeAccountReading.id.desc())
        .limit(1)
    )
    if last is not None:
        rolled = not (
            _same_window(last.five_hour_resets_at, account.five_hour_resets_at)
            and _same_window(last.seven_day_resets_at, account.seven_day_resets_at)
        )
        moved = max(
            _moved(last.five_hour_used_pct, account.five_hour_used_pct),
            _moved(last.seven_day_used_pct, account.seven_day_used_pct),
        )
        if not rolled and (
            moved == 0 or (moved < READING_STEP and now - last.observed_at < READING_INTERVAL)
        ):
            return False
    session.add(
        RuntimeAccountReading(
            provider=account.provider,
            account=account.account,
            observed_at=now,
            five_hour_used_pct=account.five_hour_used_pct,
            five_hour_resets_at=account.five_hour_resets_at,
            seven_day_used_pct=account.seven_day_used_pct,
            seven_day_resets_at=account.seven_day_resets_at,
        )
    )
    await session.flush()
    return True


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


def exhausted_until(account: RuntimeAccount, now: datetime) -> datetime:
    """撞限后预计恢复的时间：用量到 90% 的窗口里最早的那个未来重置时间；看不出来就半小时后再试。"""
    resets = [
        reset
        for used, reset in (
            (account.five_hour_used_pct, account.five_hour_resets_at),
            (account.seven_day_used_pct, account.seven_day_resets_at),
        )
        if used is not None and used >= EXHAUSTED_PCT and reset is not None and reset > now
    ]
    return min(resets) if resets else now + RETRY_AFTER


def clear_if_recovered(account: RuntimeAccount) -> None:
    """撞限之后的观测显示两个窗口都低于 90%：不再算用完。数值是撞限之前观测到的不清，等
    `exhausted_until` 自己过期。上游明确不适用的窗口不拦着。

    从来没有数的窗口（如 Codex 不报 5 小时窗口）：撞限时的恢复时间取自某个有数窗口的重置时间，
    说明是它用完的，它撞限后降回 90% 以下就清；恢复时间是半小时兜底的（撞的是看不见的限额），
    照旧不清。"""
    if account.exhausted_until is None:
        return
    hit = account.last_limit_hit_at
    explained = hit is not None and account.exhausted_until > hit + RETRY_AFTER
    windows = (account.observation or {}).get("windows") or {}
    recovered = False
    for name, used, observed in (
        ("five_hour", account.five_hour_used_pct, account.five_hour_observed_at),
        ("seven_day", account.seven_day_used_pct, account.seven_day_observed_at),
    ):
        if (windows.get(name) or {}).get("applicability") == "not_applicable":
            recovered = True
            continue
        if explained and used is None and observed is None:
            continue
        if used is None or used >= EXHAUSTED_PCT or observed is None:
            return
        if hit is not None and observed <= hit:
            return
        recovered = True
    if recovered:
        account.exhausted_until = None


async def note_limit_hit(
    session: AsyncSession,
    relay_id: uuid.UUID,
    seat_id: str | None,
    *,
    require_high_usage: bool = False,
) -> None:
    """一轮撞了限：给跑这一轮的席位的账号记下「已用完」和预计恢复时间。

    撞限也是一次观测，OpenCode 和只有 7 天窗口的账号靠它才有「已用完」状态。解析不出账号就不记；
    任何一步出错只记日志，不让这一轮的收尾失败（在保存点里做，出错只回滚这一步）。
    `require_high_usage=True` 用于单轮覆盖模型的场景：仅在存在未过期且已达 100% 的账号级窗口时
    才标记整个账号耗尽，避免单模型限额或陈数据连坐同账号的其他员工。
    """
    try:
        async with session.begin_nested():
            relay = await session.get(RelayServer, relay_id)
            if relay is None:
                return
            node = (
                await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
                if relay.runtime_node_id
                else None
            )
            ref = seat_ref(node, relay.model_provider, seat_id)
            account = (await lock(session, relay.model_provider, [ref.account])).get(ref.account)
            if account is None:
                return
            now = datetime.now(UTC)
            if require_high_usage:
                # 单轮覆盖模型撞限时，仅在存在未过期且已达 100% 的账号级窗口时才标整个账号耗尽，
                # 避免单模型限额或已过重置时刻的陈数据误伤同账号其他员工。
                exhausted_window = any(
                    pct is not None
                    and float(pct) >= 100
                    and (resets_at is None or resets_at > now)
                    for pct, resets_at in (
                        (account.five_hour_used_pct, account.five_hour_resets_at),
                        (account.seven_day_used_pct, account.seven_day_resets_at),
                    )
                )
                if not exhausted_window:
                    return
            account.exhausted_until = exhausted_until(account, now)
            account.last_limit_hit_at = now
            account.updated_at = now
            await session.flush()
    except Exception:
        log.warning("runtime_account_limit_hit_not_recorded", relay_id=str(relay_id), exc_info=True)


async def switch_seat_quota(
    session: AsyncSession,
    relay_id: uuid.UUID,
    provider: str,
    *,
    old_account: str,
    new_account: str,
    seat_id: str,
) -> None:
    """节点确认换了席位之后：把实例的额度列换成新席位账号的，健康记录清空等下一次检查。

    新席位的账号还没有观测时清空额度列（旧版切走时给这个席位存过快照的先用快照），等下一次上报。
    旧席位的账号还没有记录（刚升级）时，先把实例上现有的额度留给它，换回来时不会是空的。
    """
    rows = await lock(session, provider, [old_account, new_account])
    relay = await session.get(RelayServer, relay_id, with_for_update=True, populate_existing=True)
    if relay is None:
        return
    now = datetime.now(UTC)
    current = relay_state(relay)
    old = rows.get(old_account)
    if old is not None and old.observation is None and has_quota(current):
        store(old, current, now)
    new = rows.get(new_account)
    legacy = (relay.seat_quotas or {}).get(seat_id)
    if new is not None and new.observation is not None:
        values = projection(new, shared_from=None)
    elif isinstance(legacy, dict):
        values = snapshot_state(legacy)
    else:
        values = dict(EMPTY_STATE)
    for field, value in values.items():
        setattr(relay, field, value)
    relay.model_health, relay.last_model_failure, relay.driver_health = None, None, None
    relay.health_status, relay.health_detail, relay.health_checked_at = "unknown", None, None
    relay.health_fail_count, relay.health_latency_ms = 0, None


async def load_accounts(session: AsyncSession) -> dict[tuple[str, str], RuntimeAccount]:
    """全部账号额度行，按（AI，账号）。账号数量与登录的席位同一量级，一次取完。"""
    rows = await session.scalars(select(RuntimeAccount).limit(5000))
    return {(row.provider, row.account): row for row in rows}


def _quota_view(
    state: Mapping[str, Any] | None, exhausted: datetime | None
) -> dict[str, Any] | None:
    if (state is None or not has_quota(state)) and exhausted is None:
        return None
    view: dict[str, Any] = dict(state or EMPTY_STATE)
    for field in ("rate_limit_5h_used_pct", "rate_limit_7d_used_pct"):
        view[field] = float(view[field]) if view[field] is not None else None
    view["exhausted_until"] = exhausted
    return view


def seats_with_quota(
    node: RuntimeNode,
    provider: str,
    relay: RelayServer | None,
    rows: Mapping[tuple[str, str], RuntimeAccount],
    now: datetime,
) -> list[dict[str, Any]]:
    """节点上报的席位清单，每项加上 `quota`：这个席位的账号此刻的额度（与实例额度列同名的几项，
    外加 `exhausted_until`），没有任何数据时为 None；以及 `paused`：是不是暂停了服务。

    账号行还没有观测时（刚升级）：当前席位用实例上的额度，其它席位用旧版切走时存的快照。
    """
    cap = (node.capabilities or {}).get(provider) or {}
    out = []
    for seat in cap.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        seat_id = str(seat.get("id") or "")
        account = rows.get((provider, seat_ref(node, provider, seat_id).account))
        legacy = (relay.seat_quotas or {}).get(seat_id) if relay is not None else None
        state: Mapping[str, Any] | None = None
        if account is not None and account.observation is not None:
            state = account_state(account)
        elif seat.get("active") and relay is not None:
            state = relay_state(relay)
        elif isinstance(legacy, dict):
            state = snapshot_state(legacy)
        exhausted = account.exhausted_until if account is not None else None
        if exhausted is not None and exhausted <= now:
            exhausted = None
        out.append(
            {
                **seat,
                "quota": _quota_view(state, exhausted),
                "paused": seat_paused(relay, node, seat_id),
            }
        )
    return out
