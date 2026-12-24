"""重新分配运行时：按各账号还剩的额度和员工的用量，算出每位员工该放在哪个实例上。

管理员在运行时页面发起：先算出方案给人看（只读，什么都不改），人勾掉不想动的，再一键把剩下的
排成切换作业（与管理台手动切换同一种作业，见 `queue`）。目的是把用量摊开，免得员工都挤在
同一个账号上、用完了再集体自动切换。

怎么算（`plan`）：

- 额度按账号算：当前席位是同一个账号的几个实例共用一份额度（`pool`）。
- 主要看 7 天窗口。一个账号的容量（Token）用它这个 7 天窗口里各实例实际产生的 Token 除以已用
  百分比估出来；用量太少估不准的，借同一种 AI 别的账号估出的中位数，再没有就借全部账号的中位数。
  OpenCode 没有额度数据，当作不限量。
- 员工的需求是最近 7 天的 Token 用量，按账号离 7 天重置还剩的时间折算：到重置前大概还要用多少。
- 一个账号计划用到 `TARGET_PCT`（7 天）为止，两头都要过：到这次重置前不超；排在它上面的员工
  按整周的用量加起来（重置之后的一个完整周期）也不超。只看到重置前的话，离重置近的账号看着
  都装得下，重置一过就超。5 小时用量到了预警线的账号不再接新员工。
- 5 小时窗口也算进去：排在一个账号上的员工最近 7 天逐小时的用量叠起来，最忙的 5 小时（`busiest`，
  去掉最忙的一天）不超过这个账号一个 5 小时窗口的 `TARGET_PCT`。同一时段忙的员工挤在一个账号
  上，7 天额度够用也会在高峰把 5 小时额度用完。一个 5 小时窗口有多大，按它相当于 7 天额度的
  多少来估（`_shares`）：先看额度历史读数里两个窗口一起涨了多少，历史不够用当前窗口实测的，
  再没有借同一种 AI 别的账号的中位数；没有 5 小时窗口的账号（或都估不出）不加这一条。
- 能不动就不动，分四步：
  1. 现在的实例不能用、或账号已经用完的员工必须挪。
  2. 预计会超过 `TARGET_PCT` 的账号往外挪人，只挪到不超为止，分两遍：
     - 先管 7 天额度（到重置前会超、按整周会超）：先挑一个人就够的里面用量最小的，没有一个人
       就够的，再从不够的里面挑挪走后降得最多的，一个一个挪；用量大的员工尽量不动，单人挪走
       仍降不到线内且降幅不到 `MIN_SHED_DROP` 的极小员工不跟着折腾（除非把这些极小员工合起
       来就能降回线内）。去处严格按底座先后逐层挑：先同一种 AI（三样都装得下 → 7 天额度装
       得下），再按 `PRIORITY` 依次看有计量的其他 AI（如 Antigravity → Codex）；都不在
       `TARGET_PCT` 内时，先看同一种 AI 能不能显著减压，原账号严重超载或临近耗尽时再看还有余
       量的高优先有计量 AI；只有所有有计量 AI 都没有余量了，才落到不计量的兜底 AI（OpenCode）。
       挑谁、够不够只看 7 天额度这一头。
     - 再管最忙的 5 小时：只在同一种 AI 里挪，不为它换 AI（5 小时额度几个小时就恢复，换 AI 丢的
       是会话）；挪完这个账号还是超，就一个都不挪（白搭一次切换），留在原处。
  3. 留在原处、最近 7 天用过的员工，更优先的 AI（`PRIORITY`：Claude → Gemini → GPT → OpenCode）
     装得下就挪过去。这一步换的是 AI（会话接不上），不是为了腾地方，所以门槛更高：去处装完
     不超过 `FILL_PCT`（比 `TARGET_PCT` 低，留出的余量给估不准的用量，也免得刚装满下次又往外
     挪）；用量不到全部员工合计 `MIN_PRIORITY_SHARE` 的员工不为这个挪。
  4. 回看一遍挪走的员工：原处现在装得下就留在原处；换了 AI 的，原来那种 AI 或更优先的 AI
     现在有地方了就换过去。
- 同一种 AI 里装到预计用量最低的账号。固定了模型的员工只在提供它当前模型的同一种 AI 里挑
  （`auto_switch.broad`）。

候选去处与自动切换同一套排法（`auto_switch.plan_switch`），可见性、团队策略、助理池的限制都按
发起的管理员的身份过；个人助理不参与（只有所有者能给它换），但它们的用量算在所在账号上。
"""

from __future__ import annotations

import statistics
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.assistants.records import is_assistant
from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bots.permissions import can_switch_relay
from coreman.core.bots.relay_policy import backend_unavailable_reason
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.bots.switch_weight import token_sum as _tokens
from coreman.core.bus import tasks
from coreman.core.chat.rate_limit import _UNHEALTHY, WARN_5H_PCT, WARN_7D_PCT, allowed_providers
from coreman.core.db.models import (
    Bot,
    BotMember,
    ChatLog,
    RelayProviderBinding,
    RelayServer,
    RuntimeAccountReading,
    RuntimeNode,
    Task,
    User,
)
from coreman.core.logging import get_logger
from coreman.core.relay import accounts
from coreman.core.relay.capacity import UNMETERED, of_account
from coreman.core.relay.custom_providers import is_ext_model, load_bindings, load_bindings_for_relay
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import effective_models, load_catalog, relay_default_model
from coreman.core.work_tasks.runtime_switch import _restore_model

log = get_logger(__name__)

# 往里装的先后：Claude、Gemini（Antigravity）、GPT（Codex）、MiniMax、OpenCode。
PRIORITY = ("claude", "antigravity", "codex", "minimax", "opencode")
# 一个账号的 7 天窗口计划用到这里为止（留出余量，低于聊天里 95% 的预警线）。
TARGET_PCT = 90.0
# 为了换到更优先的 AI 而挪（不是非挪不可）时，去处装完不超过这里。
FILL_PCT = 70.0
# 用量不到全部员工 7 天合计这个比例的员工，不为换到更优先的 AI 而挪：换一次要丢会话、搬目录，
# 它用得少，换过去得到的也少。
MIN_PRIORITY_SHARE = 0.01
# 7 天用量低于这个百分比时不拿它估容量：分母太小，估出来的数不可信。
MIN_CALIBRATION_PCT = 5.0
WEEK = timedelta(days=7)
# 员工最近 7 天的用量按小时分格。
HOURS = 7 * 24
# 5 小时窗口占几格。
SPAN = 5
# 额度历史里两个窗口一起涨的那些读数，5 小时那边累计涨了这么多个百分点才拿来估：太少估不准。
MIN_SHARE_POINTS = 50.0
# 5 小时已用低于这个百分比时不拿当前窗口实测。
MIN_WINDOW_PCT = 20.0
# 同一种 AI 之间超线减压时，目标账号装入后的 7 天负载至少要比原账号低这么多百分点，避免在两个
# 都超的账号之间来回倒腾。
RELIEF_MARGIN = 15.0
# 挪走一位仍降不到 TARGET_PCT 时，对原账号 7 天负载降幅不到这么多百分点的极小员工不跟着挪
# （除非把这些极小员工合起来挪走就能降回线内）。
MIN_SHED_DROP = 1.0

Reason = Literal[
    # 挪了的
    "priority",  # 更优先的 AI 有余量
    "over",  # 现在的账号按预计用量撑不到重置
    "over_week",  # 现在的账号撑得到这次重置，但按整周的用量下个周期会超
    "over_5h",  # 7 天额度够用，但排在这个账号上的员工最忙的 5 小时会把 5 小时额度用完
    "exhausted",  # 现在的账号已经用完
    "unavailable",  # 现在的实例不能用（不健康、节点下线、暂停了席位……）
    # 留下的
    "fits",  # 现在的位置装得下，也没有更优先的 AI 装得下
    "idle",  # 最近 7 天没用过
    "no_better",  # 现在的账号会超，但别处也装不下，留在原处
    "busy_5h",  # 现在的账号只是最忙的 5 小时会超，同一种 AI 里没有地方，不为这个换 AI
    "nowhere",  # 现在的位置不能用，但也没有能去的地方
    # 不参与的
    "not_ready",
    "in_flight",
    "no_permission",
]


def _rank(provider: str) -> int:
    return PRIORITY.index(provider) if provider in PRIORITY else len(PRIORITY)


def busiest(hours: Sequence[float]) -> float:
    """逐小时的用量里最忙的 5 小时用了多少。

    从头起每 24 格算一天，每天取连续 `SPAN` 格合计的最大值，去掉最高的那一天再取最高：偶尔一次
    的大批量不代表平时的高峰，按它排会为了一周一次的事把人挪来挪去。
    """
    if len(hours) < SPAN:
        return float(sum(hours))
    days = [0.0] * ((len(hours) - SPAN) // 24 + 1)
    run = float(sum(hours[:SPAN]))
    for start in range(len(hours) - SPAN + 1):
        if start:
            run += hours[start + SPAN - 1] - hours[start - 1]
        days[start // 24] = max(days[start // 24], run)
    days.sort(reverse=True)
    return days[1] if len(days) > 1 else days[0]


@dataclass
class Pool:
    """一个账号（同一种 AI、当前席位是同一个账号的实例共用一份额度）。

    `used_7d` / `used_5h` 是此刻的用量百分比（重置时间已过的窗口按 0），`left` 是离 7 天重置还剩
    的时间占一周的比例（不知道重置时间时按 1）。`capacity` 是估出来的 7 天容量（Token），None 表示
    不限量或估不出；`capacity_source` 说明它是怎么来的。`load` 是此刻排在这里的员工到重置前还要
    用的 Token，`weekly` 是这些员工最近 7 天的 Token 合计（一个完整周期的用量），`hours` 是他们
    最近 7 天逐小时的 Token 叠在一起。`share` 是一个 5 小时窗口相当于 7 天额度的多少（None 表示
    这个账号没有 5 小时窗口或估不出），`share_source` 说明它是怎么来的。
    """

    key: tuple[str, str]
    provider: str
    account: str
    relays: list[uuid.UUID]
    used_7d: float | None
    resets_7d: datetime | None
    used_5h: float | None
    resets_5h: datetime | None
    state: str
    left: float
    window_tokens: int = 0
    capacity: float | None = None
    capacity_source: Literal["measured", "provider", "global", "unmetered", "unknown"] = "unknown"
    load: float = 0.0
    load_before: float = 0.0
    weekly: float = 0.0
    weekly_before: float = 0.0
    hours: list[float] = field(default_factory=lambda: [0.0] * HOURS)
    hours_before: list[float] = field(default_factory=list)
    share: float | None = None
    share_source: Literal["history", "window", "provider", "unknown"] = "unknown"
    bots_before: int = 0
    bots_after: int = 0

    def projected(self, load: float | None = None) -> float | None:
        """按 `load`（不给就是现在的）算到 7 天重置时会用到百分之多少；容量未知为 None。"""
        if self.capacity is None or self.capacity <= 0:
            return None
        return (self.used_7d or 0.0) + (self.load if load is None else load) / self.capacity * 100

    def steady(self, weekly: float | None = None) -> float | None:
        """按 `weekly`（不给就是现在的）算一个完整的 7 天周期会用到百分之多少；容量未知为 None。"""
        if self.capacity is None or self.capacity <= 0:
            return None
        return (self.weekly if weekly is None else weekly) / self.capacity * 100

    def peak(self, hours: Sequence[float] | None = None) -> float | None:
        """按 `hours`（不给就是现在的）算最忙的 5 小时会用到 5 小时额度的百分之多少；这个账号
        没有 5 小时窗口、或估不出一个窗口有多大为 None。"""
        if self.capacity is None or self.capacity <= 0 or not self.share:
            return None
        return busiest(self.hours if hours is None else hours) / (self.capacity * self.share) * 100

    def week(self, need: float = 0.0, weekly: float = 0.0) -> float | None:
        """再放进到重置前要用 `need`、整周要用 `weekly` 的员工后，7 天额度这一头「到这次重置」
        和「整周」两个百分比里较高的那个；容量未知为 None。"""
        projected = self.projected(self.load + need)
        steady = self.steady(self.weekly + weekly)
        if projected is None or steady is None:
            return None
        return max(projected, steady)

    def worst(
        self,
        need: float = 0.0,
        weekly: float = 0.0,
        hours: Sequence[float] | None = None,
        *,
        with_peak: bool = True,
    ) -> float | None:
        """再放进一位员工（逐小时用量是 `hours`）后，「到这次重置」「整周」「最忙的 5 小时」三个
        百分比里最高的那个；`with_peak` 为假时不看最忙的 5 小时。容量未知为 None。"""
        week = self.week(need, weekly)
        if week is None or not with_peak:
            return week
        peak = self.peak(
            None if hours is None else [a + b for a, b in zip(self.hours, hours, strict=True)]
        )
        return max(week, peak or 0.0)

    def fits(
        self,
        need: float = 0.0,
        weekly: float = 0.0,
        hours: Sequence[float] | None = None,
        limit: float = TARGET_PCT,
        *,
        with_peak: bool = True,
    ) -> bool:
        worst = self.worst(need, weekly, hours, with_peak=with_peak)
        return worst is None or worst <= limit

    def take(self, need: float, weekly: float, hours: Sequence[float], sign: int = 1) -> None:
        """放进（`sign` 为 -1 是拿走）一位员工的用量。"""
        self.load += sign * need
        self.weekly += sign * weekly
        for index, value in enumerate(hours):
            self.hours[index] += sign * value

    @property
    def hot_5h(self) -> bool:
        return self.used_5h is not None and self.used_5h >= WARN_5H_PCT

    def as_json(self, names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
        before = self.projected(self.load_before)
        after = self.projected()
        week_before = self.steady(self.weekly_before)
        week_after = self.steady()
        peak_before = self.peak(self.hours_before)
        peak_after = self.peak()
        return {
            "provider": self.provider,
            "account": self.account,
            "runtimes": [
                {"relay_id": str(relay_id), "name": names.get(relay_id, "")}
                for relay_id in self.relays
            ],
            "state": self.state,
            "used_7d": self.used_7d,
            "resets_7d": self.resets_7d.isoformat() if self.resets_7d else None,
            "used_5h": self.used_5h,
            "resets_5h": self.resets_5h.isoformat() if self.resets_5h else None,
            "capacity_tokens": round(self.capacity) if self.capacity is not None else None,
            "capacity_source": self.capacity_source,
            "window_tokens": self.window_tokens,
            "projected_before": round(before, 1) if before is not None else None,
            "projected_after": round(after, 1) if after is not None else None,
            "week_before": round(week_before, 1) if week_before is not None else None,
            "week_after": round(week_after, 1) if week_after is not None else None,
            "peak_before": round(peak_before, 1) if peak_before is not None else None,
            "peak_after": round(peak_after, 1) if peak_after is not None else None,
            "share_5h": round(self.share, 4) if self.share is not None else None,
            "share_5h_source": self.share_source,
            "bots_before": self.bots_before,
            "bots_after": self.bots_after,
        }


@dataclass(frozen=True)
class Option:
    """员工可以去的一个实例（不含它现在的实例）。"""

    relay: RelayServer
    pool: Pool
    node_name: str
    tier: int
    bound: int


@dataclass
class _Seat:
    """一位参与分配的员工：现在在哪、能去哪、算到要去哪。`at` 为 None 表示留在原处。"""

    bot: Bot
    tokens: int
    messages: int
    current: RelayServer
    here: Pool
    current_ok: bool
    options: list[Option]
    hours: list[float] = field(default_factory=lambda: [0.0] * HOURS)
    at: Option | None = None
    reason: Reason | None = None

    @property
    def pool(self) -> Pool:
        return self.at.pool if self.at is not None else self.here

    @property
    def provider(self) -> str:
        return (self.at.relay if self.at is not None else self.current).model_provider

    def need(self, pool: Pool) -> float:
        """放在 `pool` 上时，到它 7 天重置前大概还要用的 Token。"""
        return self.tokens * pool.left

    def place(self, to: Option | None, reason: Reason) -> None:
        """改去 `to`（None 是回原处），账号上的预计用量跟着挪。"""
        self.pool.take(self.need(self.pool), self.tokens, self.hours, -1)
        self.at = to
        self.pool.take(self.need(self.pool), self.tokens, self.hours)
        self.reason = reason

    def away(self) -> list[Option]:
        """别的账号上的去处：同一账号的别的实例共用这份额度，挪过去不减轻负担。"""
        return [o for o in self.options if o.pool is not self.here]


@dataclass
class Row:
    bot: Bot
    weekly_tokens: int
    messages: int
    from_relay: RelayServer
    from_pool: Pool | None
    to_relay: RelayServer
    to_pool: Pool | None
    reason: Reason
    movable: bool
    model_to: str | None = None
    tier: int | None = None

    @property
    def changed(self) -> bool:
        return self.to_relay.id != self.from_relay.id


@dataclass
class Plan:
    pools: list[Pool] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    names: dict[uuid.UUID, str] = field(default_factory=dict)
    assistants: int = 0
    computed_at: datetime | None = None

    def as_json(self) -> dict[str, Any]:
        def side(relay: RelayServer, model: str | None) -> dict[str, Any]:
            return {
                "relay_id": str(relay.id),
                "runtime": self.names.get(relay.id, ""),
                "provider": relay.model_provider,
                "model": model,
            }

        return {
            "computed_at": self.computed_at.isoformat() if self.computed_at else None,
            "target_pct": TARGET_PCT,
            "fill_pct": FILL_PCT,
            "priority": list(PRIORITY),
            "pools": [pool.as_json(self.names) for pool in self.pools],
            "assistants": self.assistants,
            "items": [
                {
                    "bot_id": str(row.bot.id),
                    "bot_key": row.bot.bot_key,
                    "name": row.bot.name,
                    "avatar_url": row.bot.avatar_url,
                    "model_pinned": row.bot.model_pinned,
                    "weekly_tokens": row.weekly_tokens,
                    "messages": row.messages,
                    "changed": row.changed,
                    "movable": row.movable,
                    "reason": row.reason,
                    "lossy": row.changed
                    and row.to_relay.model_provider != row.from_relay.model_provider,
                    "from": side(row.from_relay, row.bot.model),
                    "to": side(row.to_relay, row.model_to if row.changed else row.bot.model),
                }
                for row in self.rows
            ],
        }


def _state(account: Any, relay: RelayServer) -> Mapping[str, Any]:
    """账号的额度状态；账号行还没有观测时用实例上的额度列（与 `of_account` 同一个规则）。"""
    if account is not None and account.observation is not None:
        return accounts.account_state(account)
    return accounts.relay_state(relay)


def _window(
    used: Any, reset: datetime | None, now: datetime
) -> tuple[float | None, datetime | None]:
    """重置时间已过的窗口是上一个周期的读数：按 0、没有重置时间。"""
    if used is None:
        return None, None
    if reset is not None and reset <= now:
        return 0.0, None
    return float(used), reset


def usable_relay(
    relay: RelayServer,
    node: RuntimeNode | None,
    bindings: Sequence[RelayProviderBinding] | None = None,
) -> bool:
    """这个实例现在能接员工：节点可用、AI 装好登录好、席位没暂停、最近没失败。"""
    return (
        auto_switch.usable(node)
        and backend_unavailable_reason(relay, node, bindings) is None
        and relay.health_status not in _UNHEALTHY
    )


async def _pools(
    session: AsyncSession,
    relays: Sequence[RelayServer],
    nodes: Mapping[uuid.UUID | None, RuntimeNode],
    now: datetime,
) -> tuple[dict[tuple[str, str], Pool], dict[uuid.UUID, Pool]]:
    rows = await accounts.load_accounts(session)
    pools: dict[tuple[str, str], Pool] = {}
    of_relay: dict[uuid.UUID, Pool] = {}
    for relay in relays:
        node = nodes.get(relay.runtime_node_id) if relay.runtime_node_id else None
        provider = relay.model_provider
        ref = accounts.seat_ref(node, provider, None)
        key = (provider, ref.account or f"relay:{relay.id}")
        pool = pools.get(key)
        if pool is None:
            account = rows.get((provider, ref.account)) if ref.account else None
            state = _state(account, relay)
            room = of_account(account, provider, now, relay=relay)
            used_7d, resets_7d = _window(
                state.get("rate_limit_7d_used_pct"), state.get("rate_limit_7d_resets_at"), now
            )
            used_5h, resets_5h = _window(
                state.get("rate_limit_5h_used_pct"), state.get("rate_limit_5h_resets_at"), now
            )
            left = 1.0
            if resets_7d is not None:
                left = min(1.0, max(0.0, (resets_7d - now) / WEEK))
            pool = pools[key] = Pool(
                key=key,
                provider=provider,
                account=ref.name or "-",
                relays=[],
                used_7d=used_7d,
                resets_7d=resets_7d,
                used_5h=used_5h,
                resets_5h=resets_5h,
                state=room.state,
                left=left,
            )
        pool.relays.append(relay.id)
        of_relay[relay.id] = pool
    return pools, of_relay


async def _calibrate(session: AsyncSession, pools: Iterable[Pool], now: datetime) -> None:
    """估各账号的 7 天容量：窗口里实际用的 Token ÷ 已用百分比；估不出的借中位数。"""
    pools = list(pools)
    for pool in pools:
        if pool.provider in UNMETERED:
            pool.capacity_source = "unmetered"
            continue
        start = (pool.resets_7d - WEEK) if pool.resets_7d is not None else now - WEEK
        pool.window_tokens = int(
            await session.scalar(
                select(func.coalesce(func.sum(_tokens()), 0)).where(
                    ChatLog.relay_server_id.in_(pool.relays), ChatLog.request_at >= start
                )
            )
            or 0
        )
        if (pool.used_7d or 0.0) >= MIN_CALIBRATION_PCT and pool.window_tokens > 0:
            pool.capacity = pool.window_tokens / ((pool.used_7d or 0.0) / 100)
            pool.capacity_source = "measured"
    measured = [p for p in pools if p.capacity_source == "measured" and p.capacity]
    overall = statistics.median(p.capacity for p in measured if p.capacity) if measured else None
    for pool in pools:
        if pool.capacity_source != "unknown":
            continue
        same = [p.capacity for p in measured if p.provider == pool.provider and p.capacity]
        if same:
            pool.capacity, pool.capacity_source = statistics.median(same), "provider"
        elif overall is not None:
            pool.capacity, pool.capacity_source = overall, "global"


async def _history(
    session: AsyncSession, now: datetime
) -> dict[tuple[str, str], tuple[float, float]]:
    """最近 7 天的额度历史里，各账号 5 小时、7 天两个百分比一起涨了多少个百分点：只算相邻两条
    读数在同一个 5 小时窗口、同一个 7 天窗口里的那些步。按（AI，账号）。"""
    reading = RuntimeAccountReading
    span: dict[str, Any] = {
        "partition_by": (reading.provider, reading.account),
        "order_by": (reading.observed_at, reading.id),
    }

    def gap(column: Any) -> Any:
        return func.abs(func.extract("epoch", column - func.lag(column).over(**span)))

    steps = (
        select(
            reading.provider,
            reading.account,
            (reading.five_hour_used_pct - func.lag(reading.five_hour_used_pct).over(**span)).label(
                "up_5h"
            ),
            (reading.seven_day_used_pct - func.lag(reading.seven_day_used_pct).over(**span)).label(
                "up_7d"
            ),
            gap(reading.five_hour_resets_at).label("gap_5h"),
            gap(reading.seven_day_resets_at).label("gap_7d"),
        ).where(reading.observed_at >= now - WEEK)
    ).subquery()
    same = accounts.SAME_WINDOW.total_seconds()
    return {
        (provider, account): (float(up_5h), float(up_7d))
        for provider, account, up_5h, up_7d in await session.execute(
            select(
                steps.c.provider,
                steps.c.account,
                func.sum(steps.c.up_5h),
                func.sum(steps.c.up_7d),
            )
            .where(
                steps.c.up_5h >= 0,
                steps.c.up_7d >= 0,
                steps.c.gap_5h <= same,
                steps.c.gap_7d <= same,
            )
            .group_by(steps.c.provider, steps.c.account)
        )
    }


async def _shares(session: AsyncSession, pools: Iterable[Pool], now: datetime) -> None:
    """估各账号一个 5 小时窗口相当于 7 天额度的多少（`Pool.share`）；只管有 5 小时窗口、7 天
    容量估得出的账号。

    - 先看最近 7 天的额度历史：相邻两条读数在同一个 5 小时窗口、同一个 7 天窗口里时，两边各涨了
      多少个百分点，加起来相除。两个百分比是上游按同一批用量算的，这样估不受 Token 种类的影响。
    - 历史不够（5 小时那边累计没涨到 `MIN_SHARE_POINTS`）：用当前 5 小时窗口里实际产生的 Token
      ÷ 已用百分比，再除以 7 天容量。
    - 还估不出：借同一种 AI 别的账号估出来的中位数。
    """
    pools = [p for p in pools if p.used_5h is not None and p.capacity]
    if not pools:
        return
    history = await _history(session, now)
    for pool in pools:
        assert pool.capacity is not None and pool.used_5h is not None
        up_5h, up_7d = history.get(pool.key, (0.0, 0.0))
        if up_5h >= MIN_SHARE_POINTS and 0 < up_7d <= up_5h:
            pool.share, pool.share_source = up_7d / up_5h, "history"
            continue
        if pool.used_5h < MIN_WINDOW_PCT or pool.resets_5h is None:
            continue
        tokens = int(
            await session.scalar(
                select(func.coalesce(func.sum(_tokens()), 0)).where(
                    ChatLog.relay_server_id.in_(pool.relays),
                    ChatLog.request_at >= pool.resets_5h - SPAN * timedelta(hours=1),
                )
            )
            or 0
        )
        share = tokens / (pool.used_5h / 100) / pool.capacity
        if 0 < share <= 1:
            pool.share, pool.share_source = share, "window"
    for pool in pools:
        if pool.share is not None:
            continue
        same_ai = [p.share for p in pools if p.provider == pool.provider and p.share is not None]
        if same_ai:
            pool.share, pool.share_source = statistics.median(same_ai), "provider"


async def _usage(
    session: AsyncSession, bot_ids: Sequence[uuid.UUID], now: datetime
) -> dict[uuid.UUID, tuple[int, int, list[float]]]:
    """每位员工最近 7 天的 Token 合计、对话数，和逐小时的 Token（不论在哪个实例上）。逐小时那
    一份从 7 天前起每小时一格，共 `HOURS` 格。"""
    if not bot_ids:
        return {}
    start = now - WEEK
    hour = func.date_trunc("hour", ChatLog.request_at).label("hour")
    result = await session.execute(
        select(ChatLog.bot_id, hour, func.coalesce(func.sum(_tokens()), 0), func.count())
        .where(ChatLog.bot_id.in_(bot_ids), ChatLog.request_at >= start)
        .group_by(ChatLog.bot_id, hour)
    )
    totals: dict[uuid.UUID, list[int]] = {}
    hours: dict[uuid.UUID, list[float]] = {}
    for bot_id, at, tokens, count in result:
        total = totals.setdefault(bot_id, [0, 0])
        total[0] += int(tokens)
        total[1] += int(count)
        slot = min(HOURS - 1, max(0, int((at - start) // timedelta(hours=1))))
        hours.setdefault(bot_id, [0.0] * HOURS)[slot] += float(tokens)
    return {bot_id: (total[0], total[1], hours[bot_id]) for bot_id, total in totals.items()}


async def plan(session: AsyncSession, actor: User, now: datetime) -> Plan:
    """算出方案。只读：不取锁、不写库。"""
    # 聚合查询有上限，不挤占实时对话的数据库资源（同统计页）。
    await session.execute(text("SELECT set_config('statement_timeout', '10000', true)"))
    relays = list(
        await session.scalars(
            select(RelayServer).where(
                RelayServer.is_active.is_(True), RelayServer.runtime_node_id.is_not(None)
            )
        )
    )
    nodes = await load_nodes(session, relays)
    names = {
        r.id: f"{node.name if (node := nodes.get(r.runtime_node_id)) else '?'} / {r.model_provider}"
        for r in relays
    }
    by_id = {r.id: r for r in relays}
    pools, of_relay = await _pools(session, relays, nodes, now)
    await _calibrate(session, pools.values(), now)
    await _shares(session, pools.values(), now)
    bots = list(
        await session.scalars(
            select(Bot)
            .where(Bot.relay_server_id.in_(by_id), Bot.enabled.is_(True))
            .order_by(Bot.name, Bot.id)
        )
    )
    idle: tuple[int, int, list[float]] = (0, 0, [0.0] * HOURS)
    usage = await _usage(session, [b.id for b in bots], now)
    bound: dict[uuid.UUID, int] = {}
    for bot in bots:
        assert bot.relay_server_id is not None
        bound[bot.relay_server_id] = bound.get(bot.relay_server_id, 0) + 1
        pool = of_relay[bot.relay_server_id]
        used, _, hourly = usage.get(bot.id, idle)
        pool.take(used * pool.left, used, hourly)
        pool.bots_before += 1
    for pool in pools.values():
        pool.load_before, pool.weekly_before = pool.load, pool.weekly
        pool.hours_before = list(pool.hours)
    out = Plan(names=names, computed_at=now)
    catalog = await load_catalog(session)
    bindings_by_relay = await load_bindings(session, {r.id for r in relays})
    movable: list[Bot] = []
    for bot in bots:
        if is_assistant(bot):
            out.assistants += 1
            continue
        movable.append(bot)
    members: dict[uuid.UUID, set[uuid.UUID]] = {}
    for bot_id, user_id in await session.execute(
        select(BotMember.bot_id, BotMember.user_id).where(
            BotMember.bot_id.in_([b.id for b in movable])
        )
    ):
        members.setdefault(bot_id, set()).add(user_id)
    seats: list[_Seat] = []
    for bot in movable:
        assert bot.relay_server_id is not None
        current = by_id[bot.relay_server_id]
        here = of_relay[current.id]
        tokens, messages, hourly = usage.get(bot.id, idle)
        blocked: Reason | None = None
        if not can_switch_relay(actor, bot, members.get(bot.id, set())):
            blocked = "no_permission"
        elif not auto_switch.plannable(bot):
            blocked = "not_ready"
        elif await auto_switch_act._switch_in_flight(session, bot):
            blocked = "in_flight"
        if blocked is not None:
            out.rows.append(
                Row(
                    bot=bot,
                    weekly_tokens=tokens,
                    messages=messages,
                    from_relay=current,
                    from_pool=here,
                    to_relay=current,
                    to_pool=here,
                    reason=blocked,
                    movable=False,
                )
            )
            continue
        here_node = nodes.get(current.runtime_node_id) if current.runtime_node_id else None
        options: list[Option] = []
        for c in await auto_switch.plan_switch(
            session, bot, now, setting=auto_switch.broad(bot), actor=actor, same_account=True
        ):
            relay = by_id.get(c.relay_id)
            if c.kind != "relay" or relay is None or relay.id == current.id:
                continue
            options.append(
                Option(relay, of_relay[relay.id], c.node_name, c.tier, bound.get(relay.id, 0))
            )
        seats.append(
            _Seat(
                bot=bot,
                tokens=tokens,
                messages=messages,
                current=current,
                here=here,
                current_ok=usable_relay(current, here_node, bindings_by_relay.get(current.id, [])),
                options=options,
                hours=hourly,
            )
        )
    _allocate(seats, pools.values())
    for seat in seats:
        result = Row(
            bot=seat.bot,
            weekly_tokens=seat.tokens,
            messages=seat.messages,
            from_relay=seat.current,
            from_pool=seat.here,
            to_relay=seat.at.relay if seat.at else seat.current,
            to_pool=seat.pool,
            reason=seat.reason or "fits",
            movable=True,
            tier=seat.at.tier if seat.at else None,
        )
        if result.changed:
            target_bindings = bindings_by_relay.get(result.to_relay.id, [])
            target_node = nodes.get(result.to_relay.runtime_node_id)
            restored = await _restore_model(session, seat.bot, result.to_relay, catalog)
            models = effective_models(result.to_relay, catalog, target_bindings, node=target_node)
            result.model_to = restored or (
                seat.bot.model
                if seat.bot.model in models
                else relay_default_model(
                    result.to_relay,
                    catalog,
                    target_bindings,
                    node=target_node,
                    include_external=is_ext_model(seat.bot.model),
                )
            )
        out.rows.append(result)
    for row_ in out.rows:
        if row_.to_pool is not None:
            row_.to_pool.bots_after += 1
    # 个人助理和不参与的员工留在原处：方案后的人数里也算上它们。
    for bot in bots:
        if is_assistant(bot):
            assert bot.relay_server_id is not None
            of_relay[bot.relay_server_id].bots_after += 1
    out.pools = sorted(
        (
            p
            for p in pools.values()
            if p.bots_before
            or p.bots_after
            or _has_room(p, of_relay, by_id, nodes, bindings_by_relay)
        ),
        key=lambda p: (_rank(p.provider), p.account),
    )
    out.rows.sort(key=lambda r: (not r.changed, -r.weekly_tokens, r.bot.name))
    return out


def _choose(
    seat: _Seat,
    options: Sequence[Option],
    *,
    fallback: bool = False,
    limit: float = TARGET_PCT,
    with_peak: bool = True,
) -> Option | None:
    """`options` 里装得下的最好去处（不算这位员工自己现在压在哪个账号上的那份）。

    装得下：放进去之后，到那个账号 7 天重置前（需求按离重置还剩的时间折算）、按整周算、按最忙的
    5 小时算都不超过 `limit`。AI 越优先越好；同一种 AI 里挑容量知道的、预计用量最低的（三种算法
    取最高的）、离得近的（同一份目录）、人少的。5 小时用量到了预警线的账号不接新员工。
    `with_peak` 为假时不看最忙的 5 小时。`fallback` 时都装不下就挑没用完的里面预计用量最低的。
    """
    mine = seat.pool
    taken = seat.need(mine)
    mine.take(taken, seat.tokens, seat.hours, -1)
    try:

        def projected(o: Option) -> float:
            value = o.pool.worst(seat.need(o.pool), seat.tokens, seat.hours, with_peak=with_peak)
            return value if value is not None else 0.0

        fitting = [
            o
            for o in options
            if o.pool.state != "exhausted"
            and not o.pool.hot_5h
            and o.pool.fits(seat.need(o.pool), seat.tokens, seat.hours, limit, with_peak=with_peak)
        ]
        found = min(
            fitting,
            key=lambda o: (
                _rank(o.relay.model_provider),
                o.pool.capacity is None,
                projected(o),
                o.tier,
                o.bound,
                o.node_name,
            ),
            default=None,
        )
        if found is None and fallback:
            found = min(
                (o for o in options if o.pool.state != "exhausted"),
                key=lambda o: (
                    _rank(o.relay.model_provider),
                    o.pool.hot_5h,
                    o.pool.state == "tight",
                    o.pool.capacity is None,
                    projected(o),
                    o.tier,
                ),
                default=None,
            )
        return found
    finally:
        mine.take(taken, seat.tokens, seat.hours)


def _same_ai(seat: _Seat, options: Sequence[Option]) -> list[Option]:
    return [o for o in options if o.relay.model_provider == seat.current.model_provider]


def _metered(option: Option) -> bool:
    return option.relay.model_provider not in UNMETERED


def _relief_eligible(pool: Pool) -> bool:
    """能承接减压的常规有计量账号：没用完、没到 7 天/5 小时预警线、容量已知。"""
    return (
        pool.state not in ("exhausted", "tight")
        and not pool.hot_5h
        and pool.provider not in UNMETERED
        and pool.capacity is not None
    )


def _metered_has_room(options: Sequence[Option]) -> bool:
    """候选里是否还有没满的有计量账号：只要还有，就不把有计量底座的员工挪到不计量兜底 AI。"""
    return any(_relief_eligible(o.pool) and (o.pool.week() or 0.0) < TARGET_PCT for o in options)


def _provider_order(
    home: str, options: Sequence[Option], *, metered_only: bool = True
) -> list[str]:
    """候选去处里的底座顺序：先 `home`，再按 `PRIORITY` 排其余底座。"""
    present = {
        o.relay.model_provider
        for o in options
        if not metered_only or o.relay.model_provider not in UNMETERED
    }
    ordered = [home] if home in present else []
    ordered.extend(sorted((p for p in present if p != home), key=lambda p: (_rank(p), p)))
    return ordered


def _choose_relief(
    seat: _Seat,
    options: Sequence[Option],
    *,
    source_week: float | None = None,
    require_margin: bool = False,
) -> Option | None:
    """单员工太大、常规 `TARGET_PCT` 装不下时，在有计量账号里找能明显减压的最好去处。"""
    mine = seat.pool
    taken = seat.need(mine)
    mine.take(taken, seat.tokens, seat.hours, -1)
    try:
        candidates: list[tuple[float, Option]] = []
        for o in options:
            if not _relief_eligible(o.pool):
                continue
            week = o.pool.week(seat.need(o.pool), seat.tokens)
            if week is None:
                continue
            if require_margin and source_week is not None and week > source_week - RELIEF_MARGIN:
                continue
            candidates.append((week, o))
        if not candidates:
            return None
        _, found = min(
            candidates,
            key=lambda item: (
                _rank(item[1].relay.model_provider),
                item[0],
                item[1].tier,
                item[1].bound,
                item[1].node_name,
            ),
        )
        return found
    finally:
        mine.take(taken, seat.tokens, seat.hours)


def _same_ai_first(
    seat: _Seat, options: Sequence[Option], *, fallback: bool = False
) -> Option | None:
    """按底座先后找去处：先同一种 AI（三样都装得下 → 7 天装得下），再按 `PRIORITY` 逐个试有计量
    的其他 AI；`fallback` 时若常规线内都装不下，先选同一种 AI 或还有余量的高优先有计量 AI，
    都没有才落到不计量的兜底 AI（OpenCode）。"""
    home = seat.current.model_provider
    same = _same_ai(seat, options)
    found = _choose(seat, same) or _choose(seat, same, with_peak=False)
    if found is not None:
        return found
    for prov in _provider_order(home, options, metered_only=True):
        if prov == home:
            continue
        group = [o for o in options if o.relay.model_provider == prov]
        found = _choose(seat, group) or _choose(seat, group, with_peak=False)
        if found is not None:
            return found
    if not fallback:
        return None
    # 必须挪走（原实例不可用或已用完）但所有有计量账号放进去都超 90%：
    # 先在同一种 AI、再按 PRIORITY 在还有余量（< 90%）的有计量 AI 里挑最轻的，不直接跳去 OpenCode。
    for prov in _provider_order(home, options, metered_only=True):
        group = [
            o
            for o in options
            if o.relay.model_provider == prov
            and _relief_eligible(o.pool)
            and (o.pool.week() or 0.0) < TARGET_PCT
        ]
        found = _choose_relief(seat, group)
        if found is not None:
            return found
    unmetered = [o for o in options if not _metered(o)]
    found = _choose(seat, unmetered, with_peak=False)
    if found is not None:
        return found
    return _choose(seat, options, fallback=True, with_peak=False)


def _shed_order(seats: Sequence[_Seat], pool: Pool, *, with_peak: bool) -> list[_Seat]:
    """从 `pool` 往外挪人的先后：一个人就够的排前面（用量小的先），不够的按挪走后降得多的先。
    `with_peak` 为假时够不够、降多少只看 7 天额度这一头，且忽略单人挪走仍降不到线内、降幅又
    小于 `MIN_SHED_DROP` 的极小员工（除非把这些极小员工合起来挪走就能降回线内）。"""

    def after(seat: _Seat) -> float:
        need = seat.need(pool)
        pool.take(need, seat.tokens, seat.hours, -1)
        try:
            return pool.worst(with_peak=with_peak) or 0.0
        finally:
            pool.take(need, seat.tokens, seat.hours)

    left = {
        id(s): after(s)
        for s in seats
        if s.here is pool and s.at is None and s.reason is None and s.tokens > 0
    }
    residents = [s for s in seats if id(s) in left]
    single = sorted(
        (s for s in residents if left[id(s)] <= TARGET_PCT),
        key=lambda s: (s.tokens, s.bot.name),
    )
    multi_all = [s for s in residents if left[id(s)] > TARGET_PCT]
    if not with_peak and multi_all:
        current = pool.week() or 0.0
        tiny = [s for s in multi_all if (current - left[id(s)]) < MIN_SHED_DROP]
        tiny_can_fix = bool(tiny) and (
            (pool.week(-sum(s.need(pool) for s in tiny), -sum(s.tokens for s in tiny)) or 0.0)
            <= TARGET_PCT
        )
        if not tiny_can_fix:
            multi_all = [s for s in multi_all if (current - left[id(s)]) >= MIN_SHED_DROP]
    multi = sorted(multi_all, key=lambda s: (left[id(s)], -s.tokens, s.bot.name))
    return [*single, *multi]


def _allocate(seats: Sequence[_Seat], pools: Iterable[Pool]) -> None:
    """定下每位员工的去处和原因（见模块说明的四步）。"""
    pools = list(pools)
    # 1. 必须挪的：现在的实例不能用、账号已经用完。
    for seat in sorted(seats, key=lambda s: (not s.bot.model_pinned, -s.tokens, s.bot.name)):
        if not seat.current_ok:
            found = _same_ai_first(seat, seat.options, fallback=True)
            if found is not None:
                seat.place(found, "unavailable")
            else:
                seat.reason = "nowhere"
        elif seat.here.state == "exhausted":
            found = _same_ai_first(seat, seat.away(), fallback=True)
            if found is not None:
                seat.place(found, "exhausted")
            else:
                seat.reason = "nowhere"

    # 2. 会超的账号往外挪人，只挪到不超为止。先管 7 天额度：到重置前会超、按整周会超。
    for pool in sorted(pools, key=lambda p: -(p.week() or 0.0)):
        while (pool.week() or 0.0) > TARGET_PCT:
            why: Reason = "over" if (pool.projected() or 0.0) > TARGET_PCT else "over_week"
            order = _shed_order(seats, pool, with_peak=False)
            if not order:
                break
            moved = False
            all_away = [o for seat in order for o in seat.away()]
            # 2a. 严格按底座顺序逐层找 <= TARGET_PCT 的有计量去处：同底座 → Antigravity → Codex → …
            for prov in _provider_order(pool.provider, all_away, metered_only=True):
                for with_peak in (True, False):
                    for seat in order:
                        options = [o for o in seat.away() if o.relay.model_provider == prov]
                        found = _choose(seat, options, with_peak=with_peak)
                        if found is not None:
                            seat.place(found, why)
                            moved = True
                            break
                    if moved:
                        break
                if moved:
                    break
            if moved:
                continue

            # 2b. 单员工过大导致 90% 线内装不下：先在同一种 AI 里找能显著减压的账号。
            src_week = pool.week() or 0.0
            for seat in order:
                found = _choose_relief(
                    seat, _same_ai(seat, seat.away()), source_week=src_week, require_margin=True
                )
                if found is not None:
                    seat.place(found, why)
                    moved = True
                    break
            if moved:
                continue

            # 2c. 原账号已临近耗尽（>= 95%）或两头都超 100% 且同底座无法减压：
            #     按 PRIORITY 依次借还有余量（< 90%）的高优先有计量 AI。
            is_tight = (pool.used_7d or 0.0) >= WARN_7D_PCT
            critical = is_tight or (
                (pool.projected() or 0.0) > 100.0 and (pool.steady() or 0.0) > 100.0
            )
            if critical:
                for prov in _provider_order(pool.provider, all_away, metered_only=True):
                    if prov == pool.provider:
                        continue
                    for seat in order:
                        options = [
                            o
                            for o in seat.away()
                            if o.relay.model_provider == prov
                            and (o.pool.week() or 0.0) < TARGET_PCT
                        ]
                        found = _choose_relief(
                            seat, options, source_week=src_week, require_margin=not is_tight
                        )
                        if found is not None:
                            seat.place(found, why)
                            moved = True
                            break
                    if moved:
                        break
                if moved:
                    continue

            # 2d. 实在没有任何有计量 AI 还有余量时，才落到不计量的兜底 AI（OpenCode）。
            for seat in order:
                away = seat.away()
                if _metered_has_room(away):
                    continue
                unmetered = [o for o in away if not _metered(o)]
                found = _choose(seat, unmetered, with_peak=False)
                if found is not None:
                    seat.place(found, why)
                    moved = True
                    break
            if not moved:
                break

    #    再管最忙的 5 小时：只在同一种 AI 里挪；挪完这个账号还是超，就一个都不挪。
    for pool in sorted(pools, key=lambda p: -(p.peak() or 0.0)):
        shed: list[_Seat] = []
        while (pool.peak() or 0.0) > TARGET_PCT:
            for seat in _shed_order(seats, pool, with_peak=True):
                found = _choose(seat, _same_ai(seat, seat.away()))
                if found is not None:
                    seat.place(found, "over_5h")
                    shed.append(seat)
                    break
            else:
                break
        if (pool.peak() or 0.0) > TARGET_PCT:
            for seat in shed:
                seat.place(None, "over_5h")
                seat.reason = None

    # 3. 留在原处、用过的：更优先的 AI 装得下（装完不超过 FILL_PCT）就挪过去；用得太少的不挪。
    floor = sum(p.weekly for p in pools) * MIN_PRIORITY_SHARE
    for seat in sorted(seats, key=lambda s: (-s.tokens, s.bot.name)):
        if seat.reason is not None or seat.tokens == 0 or seat.tokens < floor:
            continue
        better = [
            o
            for o in seat.away()
            if _rank(o.relay.model_provider) < _rank(seat.current.model_provider)
        ]
        found = _choose(seat, better, limit=FILL_PCT)
        if found is not None:
            seat.place(found, "priority")

    # 4. 回看挪走的：原处又装得下就留在原处；换了 AI 的，原来那种 AI 或更优先的 AI 有地方了
    #    就换过去。
    for seat in sorted(seats, key=lambda s: (-s.tokens, s.bot.name)):
        if seat.at is None or seat.reason == "priority":
            continue
        home_ai = seat.current.model_provider
        if (
            seat.reason in ("over", "over_week", "over_5h")
            and seat.here.state != "exhausted"
            # 为 7 天额度挪走的，原处 7 天额度又装得下就回去：那里最忙的 5 小时本来就是这样。
            and seat.here.fits(
                seat.need(seat.here),
                seat.tokens,
                seat.hours,
                with_peak=seat.reason == "over_5h",
            )
        ):
            seat.place(None, "fits")
            continue
        if seat.provider == home_ai:
            continue
        better = [
            o
            for o in seat.away()
            if o.pool is not seat.pool
            and (
                o.relay.model_provider == home_ai
                or _rank(o.relay.model_provider) < _rank(seat.provider)
            )
        ]
        found = _same_ai_first(seat, better)
        if found is not None:
            assert seat.reason is not None
            seat.place(found, seat.reason)

    for seat in seats:
        if seat.reason is None:
            if seat.tokens == 0:
                seat.reason = "idle"
            elif seat.here.fits():
                seat.reason = "fits"
            elif (seat.here.week() or 0.0) <= TARGET_PCT:
                seat.reason = "busy_5h"
            else:
                seat.reason = "no_better"


def _has_room(
    pool: Pool,
    of_relay: Mapping[uuid.UUID, Pool],
    by_id: Mapping[uuid.UUID, RelayServer],
    nodes: Mapping[uuid.UUID | None, RuntimeNode],
    bindings_by_relay: Mapping[uuid.UUID, Sequence[RelayProviderBinding]],
) -> bool:
    """没有员工的账号也列出来，只要它有能用的实例（可以往里放人）。"""
    for relay_id in pool.relays:
        relay = by_id[relay_id]
        node = nodes.get(relay.runtime_node_id) if relay.runtime_node_id else None
        if usable_relay(relay, node, bindings_by_relay.get(relay.id, [])):
            return True
    return False


Status = Literal["queued", "skipped", "denied", "failed"]


@dataclass(frozen=True)
class Applied:
    bot_id: uuid.UUID
    status: Status
    reason: str | None = None
    task_id: int | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "bot_id": str(self.bot_id),
            "status": self.status,
            "reason": self.reason,
            "task_id": self.task_id,
        }


@dataclass(frozen=True)
class Move:
    bot_id: uuid.UUID
    from_relay_id: uuid.UUID
    to_relay_id: uuid.UUID
    model: str | None


async def queue(
    factory: async_sessionmaker[AsyncSession],
    *,
    moves: Sequence[Move],
    actor_id: uuid.UUID,
    ip: str | None,
) -> list[Applied]:
    """把选中的几位员工各排一个切换作业（与管理台手动切换同一种作业：origin=admin，先预同步、
    等手上这一轮结束再换）。逐个员工各用各的短事务，一位出错不影响别人。

    员工已经不在方案里的原处（`from_relay_id`）时跳过：方案算完之后它被换过了。
    """
    out: list[Applied] = []
    for move in moves:
        out.append(await _queue_one(factory, move=move, actor_id=actor_id, ip=ip))
    return out


async def _queue_one(
    factory: async_sessionmaker[AsyncSession], *, move: Move, actor_id: uuid.UUID, ip: str | None
) -> Applied:
    try:
        async with factory() as session:
            bot = await session.get(Bot, move.bot_id, populate_existing=True)
            actor = await session.get(User, actor_id)
            target = await session.get(RelayServer, move.to_relay_id)
            if bot is None or actor is None:
                return Applied(move.bot_id, "skipped", "员工不存在")
            if bot.relay_server_id != move.from_relay_id:
                return Applied(move.bot_id, "skipped", "员工已不在原来的运行时上，请重新计算")
            if is_assistant(bot):
                return Applied(move.bot_id, "denied", "个人助理只有所有者本人能换运行时")
            if (
                bot.model_pinned
                and target is not None
                and (current := await session.get(RelayServer, bot.relay_server_id)) is not None
                and target.model_provider not in allowed_providers(current.model_provider)
            ):
                return Applied(move.bot_id, "denied", "这位员工固定了模型，不换到另一种 AI")
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            model = move.model
            if model is not None and target is not None:
                catalog = await load_catalog(session)
                target_bindings = await load_bindings_for_relay(session, target.id)
                target_node = (
                    await session.get(RuntimeNode, target.runtime_node_id)
                    if target.runtime_node_id
                    else None
                )
                if model not in effective_models(
                    target, catalog, target_bindings, node=target_node
                ):
                    model = None
            await validate_switch(
                session, bot=bot, target=target, model=model, actor=actor, member_ids=member_ids
            )
            assert target is not None
            # 与管理台发起切换同一把锁、同一组判断：同一位员工同一时刻只有一个切换作业。
            await session.refresh(bot, with_for_update=True)
            running = await session.scalar(
                select(Task.id)
                .where(
                    Task.bot_id == bot.id, Task.kind == "relay_switch", Task.status.in_(tasks.OPEN)
                )
                .limit(1)
            )
            if running is not None or (
                bot.workspace_state in {"migrating", "initializing", "busy"}
            ):
                return Applied(move.bot_id, "skipped", "已有切换或工作目录操作在进行")
            if bot.relay_server_id != move.from_relay_id:
                return Applied(move.bot_id, "skipped", "员工已不在原来的运行时上，请重新计算")
            task = await tasks.enqueue(
                session,
                tasks.NewTask(
                    bot_id=bot.id,
                    kind="relay_switch",
                    lane="normal",
                    priority=5,
                    user_id=actor.id,
                    payload={
                        "origin": "admin",
                        "user_id": str(actor.id),
                        "target_relay_server_id": str(target.id),
                        "model": model,
                        "workspace_mode": "copy",
                        "target_directory": None,
                        "allow_stored_memory": False,
                        "ip": ip,
                        "rebalance": True,
                    },
                ),
            )
            await session.commit()
            return Applied(move.bot_id, "queued", None, task.id if task is not None else None)
    except SwitchError as exc:
        return Applied(move.bot_id, "denied", exc.message)
    except Exception:
        log.warning("rebalance_queue_failed", bot_id=str(move.bot_id), exc_info=True)
        return Applied(move.bot_id, "failed", "数据库繁忙，稍后再试")
