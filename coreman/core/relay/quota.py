"""实例订阅额度：节点 Agent 定时上报与对话收尾时随响应带回，两条路径写同一组列。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, ValidationError, field_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode
from coreman.core.logging import get_logger
from coreman.core.relay import accounts

log = get_logger(__name__)

# 上报没带账号时，靠最近一次心跳里的席位清单认账号；心跳停了这么久，清单就不可信了。
ACCOUNT_FRESH = timedelta(minutes=10)


class QuotaWindow(BaseModel):
    used_percentage: float | None = Field(default=None, ge=0, le=100)
    resets_at: datetime | None = None
    observed_at: datetime | None = None

    @field_validator("resets_at", "observed_at")
    @classmethod
    def aware(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


class Quota(BaseModel):
    five_hour: QuotaWindow | None = None
    seven_day: QuotaWindow | None = None
    plan_type: str | None = Field(default=None, max_length=40, pattern=r"^[a-zA-Z0-9_.-]+$")
    account_verified: StrictBool | None = None
    seat_id: str | None = Field(default=None, pattern=r"^(default|[a-f0-9]{12})$")
    # 节点读额度时席位登录的账号；旧节点和对话收尾带回的额度没有。
    account: str | None = Field(default=None, max_length=255)
    observed_at: datetime | None = None
    source: Literal["conversation", "probe", "driver_cache", "unknown"] = "unknown"
    read_status: Literal["observed", "no_data", "unsupported", "error"] = "observed"
    error_code: str | None = Field(default=None, max_length=60, pattern=r"^[a-z0-9_]+$")
    window_applicability: dict[
        Literal["five_hour", "seven_day"], Literal["applicable", "not_applicable", "unknown"]
    ] = Field(default_factory=dict)

    @field_validator("observed_at")
    @classmethod
    def observed_time(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def parse_quota(value: Any) -> Quota | None:
    """解析运行时带回的额度；格式不对时返回 None，不让一轮对话因此失败。"""
    try:
        return Quota.model_validate(value)
    except ValidationError:
        return None


def _older_node_observation(at: datetime | None, previous: dict[str, Any]) -> bool:
    prior = previous.get("node_observed_at")
    return at is not None and prior is not None and at < datetime.fromisoformat(prior)


def _shareable(quota: Quota) -> bool:
    """只有真读到用量的结果才同步给同账号的实例；读失败、没数据是这台节点自己的事。"""
    return quota.read_status == "observed" and any(
        w is not None and w.used_percentage is not None for w in (quota.five_hour, quota.seven_day)
    )


def _account_ref(node: RuntimeNode | None, provider: str, quota: Quota) -> accounts.SeatRef | None:
    """这次上报算哪个账号的；认不准时返回 None。

    上报带了账号就以它为准：和心跳里的不一致（节点刚换了登录）时只写那个账号，不动上报实例，
    实例上显示的还是心跳里的账号。没带账号时按心跳里的席位清单认，但节点心跳停了（守护进程还在
    定时上报）时清单可能早已过期，不能用。OpenCode 的账号按席位区分，不看上报的账号。
    """
    ref = accounts.seat_ref(node, provider, quota.seat_id)
    reported = (quota.account or "").strip().casefold()
    if reported and provider != "opencode":
        if reported == ref.account:
            return ref
        return accounts.SeatRef(reported, ref.active and not ref.account, reported)
    if (
        node is not None
        and node.heartbeat_at is not None
        and node.heartbeat_at < datetime.now(UTC) - ACCOUNT_FRESH
    ):
        return None
    return ref


async def save_quota(session: AsyncSession, relay_id: uuid.UUID, quota: Quota) -> bool:
    """A failed/empty read never repaints old quota as fresh. Each window owns its time.

    额度属于账号：上报按它所属席位的账号写进 `runtime_accounts`（不要求是当前席位），再把账号行
    投到所有当前席位是这个账号的实例上，管理台上同账号的几行额度同时变。上报实例自己（上报的是
    它的当前席位时）照旧直接按自己的记录合并，读失败、没数据这类只关这台节点的结果也只记在它上面。
    解析不出账号（旧节点没报账号）时只写上报实例，和以前一样。

    返回是否真的写了东西（账号行或上报实例）：备用席位账号未知、节点心跳停了又没报账号、上报比
    已有的旧或时间在未来时什么也没写，返回 False。
    """
    await accounts.lock_node(session, relay_id)
    origin = await session.get(RelayServer, relay_id)
    if origin is None:
        return False
    provider = origin.model_provider
    node = (
        await session.get(RuntimeNode, origin.runtime_node_id, populate_existing=True)
        if origin.runtime_node_id
        else None
    )
    ref = _account_ref(node, provider, quota)
    if ref is None:
        log.info("runtime_quota_ignored_stale_node", relay_id=str(relay_id))
        return False
    # 加锁顺序：账号行 → 实例行（按 id）。能解析出账号就先锁账号行，哪怕这次不写它：同一事务
    # 里稍后记撞限（note_limit_hit）也要这把锁，先拿实例锁再拿它会和别的上报互相等。
    account = (await accounts.lock(session, provider, [ref.account])).get(ref.account)
    sharing = account is not None and _shareable(quota)
    peers = await accounts.instances_on(session, provider, ref.account) if sharing else []
    wanted = {*peers, *([relay_id] if ref.active else [])}
    locked = {
        r.id: r
        for r in await session.scalars(
            select(RelayServer)
            .where(RelayServer.id.in_(wanted))
            .order_by(RelayServer.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    # 拿到实例锁之后按库里最新的节点状态再认一次：和换席位并发时，以锁内看到的当前席位为准。
    if node is not None:
        await session.refresh(node)
    ref = _account_ref(node, provider, quota)
    if ref is None:
        return False
    now = datetime.now(UTC)
    relay = locked.get(relay_id) if ref.active else None
    before: dict[str, Any] | None = None
    wrote = False
    if relay is not None:
        before = accounts.relay_state(relay)
        values = _merge(before, quota, now=now, shared_from=None)
        if values is not None:
            await session.execute(
                update(RelayServer).where(RelayServer.id == relay_id).values(**values)
            )
            wrote = True
    if not sharing or account is None or ref.account != account.account:
        return wrote
    try:
        # 账号行与同账号其他实例的记账放在保存点里：出错只回滚这一步，不拖垮调用方的事务
        # （对话收尾也走这里）。上报实例自己的直接合并已在上面执行，不受影响。
        async with session.begin_nested():
            stored = await _write_account(
                session, account, quota, relay_id, relay, before, peers, locked, now
            )
    except Exception:
        log.warning("runtime_account_quota_not_recorded", relay_id=str(relay_id), exc_info=True)
        return wrote
    return wrote or stored


async def _write_account(
    session: AsyncSession,
    account: RuntimeAccount,
    quota: Quota,
    relay_id: uuid.UUID,
    relay: RelayServer | None,
    before: dict[str, Any] | None,
    peers: list[uuid.UUID],
    locked: dict[uuid.UUID, RelayServer],
    now: datetime,
) -> bool:
    """把这次上报写进账号行，再投到同账号的其他实例上；返回是否写了账号行。"""
    state = accounts.account_state(account)
    if account.observation is None and before is not None:
        # 账号行还没有记录（刚升级）：从上报实例现有的额度接着算，不从空白开始。
        state = dict(before)
    merged = _merge(state, quota.model_copy(update={"seat_id": None}), now=now, shared_from=None)
    if merged is None:
        return False
    accounts.store(account, {**state, **merged}, now)
    accounts.clear_if_recovered(account)
    await session.flush()
    await accounts.record_reading(session, account, now)
    for peer_id in await accounts.instances_on(
        session, account.provider, account.account, among=peers
    ):
        peer = locked.get(peer_id)
        if peer is None or (peer_id == relay_id and relay is not None):
            continue
        plan = (peer.quota_observation or {}).get("plan_type")
        if account.plan_type and plan and plan != account.plan_type:
            continue  # 同一邮箱的另一个工作区 / 套餐，额度不通用
        await session.execute(
            update(RelayServer)
            .where(RelayServer.id == peer_id)
            .values(**accounts.projection(account, shared_from=relay_id))
        )
    return True


def _merge(
    state: Mapping[str, Any], quota: Quota, *, now: datetime, shared_from: uuid.UUID | None
) -> dict[str, Any] | None:
    """把一次上报并进一份额度状态（实例行或账号行，键名见 accounts.QUOTA_FIELDS），返回要改的
    列；这次上报比已有的旧、或时间在未来时返回 None，什么都不改。"""
    at = quota.observed_at or now
    if at > now + timedelta(seconds=30):
        return None
    previous = dict(state.get("quota_observation") or {})
    # Receipt timestamps, including legacy columns, cannot order node observations.
    if _older_node_observation(quota.observed_at, previous):
        return None
    metadata = {
        **previous,
        "observed_at": at.isoformat(),
        "node_observed_at": quota.observed_at.isoformat() if quota.observed_at else None,
        "last_attempt_at": now.isoformat(),
        "source": quota.source,
        "read_status": quota.read_status,
        "error_code": quota.error_code,
        "shared_from": str(shared_from) if shared_from else None,
    }
    if quota.plan_type is not None:
        metadata["plan_type"] = quota.plan_type
    if quota.account_verified is not None:
        metadata["account_verified"] = quota.account_verified
    windows = dict(previous.get("windows") or {})
    probed = state.get("rate_limit_probed_at")
    for key, native in (("five_hour", "5h"), ("seven_day", "7d")):
        old = state.get(f"rate_limit_{native}_used_pct")
        reset = state.get(f"rate_limit_{native}_resets_at")
        if key not in windows and old is not None:
            windows[key] = {
                "used_percentage": float(old),
                "resets_at": reset.isoformat() if reset else None,
                "observed_at": probed.isoformat() if probed else None,
                "applicability": "unknown",
                "status": "legacy",
            }
    applicability = {str(key): str(value) for key, value in quota.window_applicability.items()}
    # Plan labels and missing percentages are not upstream window policy.
    # Only explicit window_applicability can mark a window not_applicable.
    values: dict[str, Any] = {}
    successful_times = []
    for name, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = getattr(quota, name)
        used = window.used_percentage if window else None
        node_observed = (window.observed_at if window else None) or quota.observed_at
        prior = windows.get(name) or {}
        if (used is not None or applicability.get(name) == "not_applicable") and (
            _older_node_observation(node_observed, prior)
            or (node_observed is not None and node_observed > now + timedelta(seconds=30))
        ):
            continue
        if used is not None:
            observed = node_observed or now
            node_stamp = node_observed.isoformat() if node_observed else None
            legacy_stamp = observed.isoformat()
            if node_stamp is not None and node_stamp == prior.get("node_observed_at"):
                legacy_stamp = prior.get("legacy_observed_at") or legacy_stamp
            elif quota.source == "conversation" and (
                quota.observed_at is None or node_observed == quota.observed_at
            ):
                legacy_stamp = now.isoformat()
            windows[name] = {
                "used_percentage": used,
                "resets_at": window.resets_at.isoformat() if window.resets_at else None,
                "observed_at": observed.isoformat(),
                "node_observed_at": node_stamp,
                "legacy_observed_at": legacy_stamp,
                "applicability": "applicable",
                "status": "observed",
            }
            successful_times.append(observed)
            values[f"rate_limit_{label}_used_pct"] = used
            values[f"rate_limit_{label}_resets_at"] = window.resets_at
        elif applicability.get(name) == "not_applicable":
            windows[name] = {
                "used_percentage": None,
                "resets_at": None,
                "observed_at": (node_observed or now).isoformat(),
                "node_observed_at": node_observed.isoformat() if node_observed else None,
                "applicability": "not_applicable",
                "status": "not_applicable",
            }
            values[f"rate_limit_{label}_used_pct"] = None
            values[f"rate_limit_{label}_resets_at"] = None
        else:
            # Retain historical figures with their original time. Legacy
            # numeric columns are cleared on a partial successful report so
            # their shared timestamp cannot make a missing window look fresh.
            prior = dict(prior)
            prior.update(
                status="not_provided",
                applicability=applicability.get(name, prior.get("applicability", "unknown")),
            )
            windows[name] = prior
            if quota.five_hour or quota.seven_day:
                values[f"rate_limit_{label}_used_pct"] = None
                values[f"rate_limit_{label}_resets_at"] = None
    if successful_times:
        latest = max(successful_times)
        metadata["last_success_at"] = latest.isoformat()
        # Old consumers have only one timestamp. Use the oldest retained
        # numeric window, so a new weekly read cannot repaint an old 5h value.
        legacy_times = [
            datetime.fromisoformat(
                windows[name].get("legacy_observed_at") or windows[name]["observed_at"]
            )
            for name, label in (("five_hour", "5h"), ("seven_day", "7d"))
            if values.get(f"rate_limit_{label}_used_pct", state.get(f"rate_limit_{label}_used_pct"))
            is not None
            and windows.get(name, {}).get("observed_at")
        ]
        values["rate_limit_probed_at"] = min(legacy_times) if legacy_times else latest
    if not successful_times and not applicability and quota.read_status == "observed":
        metadata["read_status"] = "no_data"
    metadata["windows"] = windows
    values["quota_observation"] = metadata
    return values
