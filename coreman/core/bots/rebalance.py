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
- 一个账号计划用到 `TARGET_PCT`（7 天）为止；5 小时用量到了预警线的账号不再接新员工。
- 按 AI 的先后（`PRIORITY`：Claude → Gemini → GPT → OpenCode）往里装，同一种 AI 里装到预计用量
  最低的账号。尽量不动：员工现在的位置装得下、又没有更优先的 AI 装得下，就留在原处；最近 7 天
  没用过的员工只在现在的位置不能用时才挪。固定了模型的员工先排，只在提供它当前模型的同一种 AI
  里挑（`auto_switch.broad`）。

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
from coreman.core.bus import tasks
from coreman.core.chat.rate_limit import _UNHEALTHY, WARN_5H_PCT, allowed_providers
from coreman.core.db.models import Bot, BotMember, ChatLog, RelayServer, RuntimeNode, Task, User
from coreman.core.logging import get_logger
from coreman.core.relay import accounts
from coreman.core.relay.capacity import UNMETERED, of_account
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.work_tasks.runtime_switch import _restore_model

log = get_logger(__name__)

# 往里装的先后：Claude、Gemini（Antigravity）、GPT（Codex）、MiniMax、OpenCode。
PRIORITY = ("claude", "antigravity", "codex", "minimax", "opencode")
# 一个账号的 7 天窗口计划用到这里为止（留出余量，低于聊天里 95% 的预警线）。
TARGET_PCT = 90.0
# 7 天用量低于这个百分比时不拿它估容量：分母太小，估出来的数不可信。
MIN_CALIBRATION_PCT = 5.0
WEEK = timedelta(days=7)

Reason = Literal[
    # 挪了的
    "priority",  # 更优先的 AI 有余量
    "over",  # 现在的账号按预计用量撑不到重置
    "exhausted",  # 现在的账号已经用完
    "unavailable",  # 现在的实例不能用（不健康、节点下线、暂停了席位……）
    "hot_5h",  # 现在的账号 5 小时用量到了预警线
    # 留下的
    "fits",  # 现在的位置装得下，也没有更优先的
    "idle",  # 最近 7 天没用过
    "no_better",  # 别处也装不下，留在原处
    "nowhere",  # 现在的位置不能用，但也没有能去的地方
    # 不参与的
    "not_ready",
    "in_flight",
    "no_permission",
]


def _rank(provider: str) -> int:
    return PRIORITY.index(provider) if provider in PRIORITY else len(PRIORITY)


def _tokens() -> Any:
    """一条对话记录的 Token 合计（四类相加，没上报的按 0）。"""
    return (
        func.coalesce(ChatLog.input_tokens, 0)
        + func.coalesce(ChatLog.output_tokens, 0)
        + func.coalesce(ChatLog.cache_read_tokens, 0)
        + func.coalesce(ChatLog.cache_creation_tokens, 0)
    )


@dataclass
class Pool:
    """一个账号（同一种 AI、当前席位是同一个账号的实例共用一份额度）。

    `used_7d` / `used_5h` 是此刻的用量百分比（重置时间已过的窗口按 0），`left` 是离 7 天重置还剩
    的时间占一周的比例（不知道重置时间时按 1）。`capacity` 是估出来的 7 天容量（Token），None 表示
    不限量或估不出；`capacity_source` 说明它是怎么来的。`load` 是此刻排在这里的员工到重置前还要
    用的 Token。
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
    bots_before: int = 0
    bots_after: int = 0

    def projected(self, load: float | None = None) -> float | None:
        """按 `load`（不给就是现在的）算到 7 天重置时会用到百分之多少；容量未知为 None。"""
        if self.capacity is None or self.capacity <= 0:
            return None
        return (self.used_7d or 0.0) + (self.load if load is None else load) / self.capacity * 100

    def fits(self, need: float) -> bool:
        projected = self.projected(self.load + need)
        return projected is None or projected <= TARGET_PCT

    @property
    def hot_5h(self) -> bool:
        return self.used_5h is not None and self.used_5h >= WARN_5H_PCT

    def as_json(self, names: Mapping[uuid.UUID, str]) -> dict[str, Any]:
        before = self.projected(self.load_before)
        after = self.projected()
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
            "bots_before": self.bots_before,
            "bots_after": self.bots_after,
        }


@dataclass(frozen=True)
class Option:
    relay: RelayServer
    pool: Pool
    node_name: str
    current: bool
    tier: int
    bound: int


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


def usable_relay(relay: RelayServer, node: RuntimeNode | None) -> bool:
    """这个实例现在能接员工：节点可用、AI 装好登录好、席位没暂停、最近没失败。"""
    return (
        auto_switch.usable(node)
        and backend_unavailable_reason(relay, node) is None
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


def _least_bad(options: Sequence[Option], tokens: int) -> Option | None:
    """都装不下时：没用完的里面，预计用量最低的（AI 先后其次）。"""
    left = [o for o in options if o.pool.state != "exhausted"]

    def key(o: Option) -> tuple[Any, ...]:
        projected = o.pool.projected(o.pool.load + tokens * o.pool.left)
        return (projected if projected is not None else 0.0, _rank(o.relay.model_provider), o.tier)

    return min(left, key=key, default=None)


async def _weekly(
    session: AsyncSession, bot_ids: Sequence[uuid.UUID], now: datetime
) -> dict[uuid.UUID, tuple[int, int]]:
    """每位员工最近 7 天的 Token 合计与对话数（不论在哪个实例上）。"""
    if not bot_ids:
        return {}
    result = await session.execute(
        select(ChatLog.bot_id, func.coalesce(func.sum(_tokens()), 0), func.count())
        .where(ChatLog.bot_id.in_(bot_ids), ChatLog.request_at >= now - WEEK)
        .group_by(ChatLog.bot_id)
    )
    return {bot_id: (int(tokens), int(count)) for bot_id, tokens, count in result}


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
    bots = list(
        await session.scalars(
            select(Bot)
            .where(Bot.relay_server_id.in_(by_id), Bot.enabled.is_(True))
            .order_by(Bot.name, Bot.id)
        )
    )
    weekly = await _weekly(session, [b.id for b in bots], now)
    bound: dict[uuid.UUID, int] = {}
    for bot in bots:
        assert bot.relay_server_id is not None
        bound[bot.relay_server_id] = bound.get(bot.relay_server_id, 0) + 1
        pool = of_relay[bot.relay_server_id]
        need = weekly.get(bot.id, (0, 0))[0] * pool.left
        pool.load += need
        pool.bots_before += 1
    for pool in pools.values():
        pool.load_before = pool.load
    out = Plan(names=names, computed_at=now)
    catalog = await load_catalog(session)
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
    # 固定了模型的先排（去处少），然后用量大的先排。
    movable.sort(key=lambda b: (not b.model_pinned, -weekly.get(b.id, (0, 0))[0], b.name))
    for bot in movable:
        assert bot.relay_server_id is not None
        current = by_id[bot.relay_server_id]
        here = of_relay[current.id]
        tokens, messages = weekly.get(bot.id, (0, 0))

        def row(
            reason: Reason,
            *,
            to: Option | None = None,
            ok: bool = True,
            bot: Bot = bot,
            current: RelayServer = current,
            here: Pool = here,
            tokens: int = tokens,
            messages: int = messages,
        ) -> Row:
            return Row(
                bot=bot,
                weekly_tokens=tokens,
                messages=messages,
                from_relay=current,
                from_pool=here,
                to_relay=to.relay if to else current,
                to_pool=to.pool if to else here,
                reason=reason,
                movable=ok,
                tier=to.tier if to else None,
            )

        if not can_switch_relay(actor, bot, members.get(bot.id, set())):
            out.rows.append(row("no_permission", ok=False))
            continue
        if not auto_switch.plannable(bot):
            out.rows.append(row("not_ready", ok=False))
            continue
        if await auto_switch_act._switch_in_flight(session, bot):
            out.rows.append(row("in_flight", ok=False))
            continue
        here_node = nodes.get(current.runtime_node_id) if current.runtime_node_id else None
        current_ok = usable_relay(current, here_node)
        options: list[Option] = []
        if current_ok:
            options.append(
                Option(
                    current, here, here_node.name if here_node else "", True, 0, bound[current.id]
                )
            )
        for c in await auto_switch.plan_switch(
            session, bot, now, setting=auto_switch.broad(bot), actor=actor, same_account=True
        ):
            relay = by_id.get(c.relay_id)
            if c.kind != "relay" or relay is None or relay.id == current.id:
                continue
            options.append(
                Option(
                    relay, of_relay[relay.id], c.node_name, False, c.tier, bound.get(relay.id, 0)
                )
            )
        # 先把它自己从现在的账号上拿下来，再看放哪。
        here.load -= tokens * here.left
        best = _choose(options, tokens)
        stay = options[0] if current_ok else None
        stay_fits = (
            stay is not None
            and here.state != "exhausted"
            and here.fits(tokens * here.left)
            and not (here.hot_5h and best is not None and not best.current)
        )
        chosen: Option | None
        reason: Reason
        if (
            stay is not None
            and stay_fits
            and (
                tokens == 0
                or best is None
                or _rank(best.relay.model_provider) >= _rank(current.model_provider)
            )
        ):
            chosen, reason = stay, ("idle" if tokens == 0 else "fits")
        elif best is not None and not best.current:
            chosen = best
            if not current_ok:
                reason = "unavailable"
            elif here.state == "exhausted":
                reason = "exhausted"
            elif stay_fits:
                reason = "priority"
            elif here.hot_5h and here.fits(tokens * here.left):
                reason = "hot_5h"
            else:
                reason = "over"
        elif stay is not None and here.state != "exhausted":
            chosen, reason = stay, "no_better"
        else:
            fallback = _least_bad([o for o in options if not o.current], tokens)
            if fallback is None:
                chosen, reason = stay, "nowhere"
            else:
                chosen = fallback
                reason = "unavailable" if not current_ok else "exhausted"
        target = chosen.pool if chosen else here
        target.load += tokens * target.left
        result = row(reason, to=chosen if chosen and not chosen.current else None)
        if result.changed:
            restored = await _restore_model(session, bot, result.to_relay, catalog)
            models = effective_models(result.to_relay, catalog)
            result.model_to = restored or (
                bot.model
                if bot.model in models
                else default_model(result.to_relay.model_provider, catalog)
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
            if p.bots_before or p.bots_after or _has_room(p, of_relay, by_id, nodes)
        ),
        key=lambda p: (_rank(p.provider), p.account),
    )
    out.rows.sort(key=lambda r: (not r.changed, -r.weekly_tokens, r.bot.name))
    return out


def _choose(options: Sequence[Option], tokens: int) -> Option | None:
    """装得下的最好去处。需求按各去处账号离 7 天重置还剩的时间折算。AI 越优先越好；同一种 AI
    里优先留在原处，再挑容量知道的、预计用量最低的、离得近的（同一份目录）、人少的。5 小时用量
    到了预警线的账号不接新员工。"""
    fitting = [
        o
        for o in options
        if o.pool.state != "exhausted"
        and (o.current or not o.pool.hot_5h)
        and o.pool.fits(tokens * o.pool.left)
    ]

    def key(o: Option) -> tuple[Any, ...]:
        projected = o.pool.projected(o.pool.load + tokens * o.pool.left)
        return (
            _rank(o.relay.model_provider),
            not o.current,
            o.pool.capacity is None,
            projected if projected is not None else 0.0,
            o.tier,
            o.bound,
            o.node_name,
        )

    return min(fitting, key=key, default=None)


def _has_room(
    pool: Pool,
    of_relay: Mapping[uuid.UUID, Pool],
    by_id: Mapping[uuid.UUID, RelayServer],
    nodes: Mapping[uuid.UUID | None, RuntimeNode],
) -> bool:
    """没有员工的账号也列出来，只要它有能用的实例（可以往里放人）。"""
    for relay_id in pool.relays:
        relay = by_id[relay_id]
        node = nodes.get(relay.runtime_node_id) if relay.runtime_node_id else None
        if usable_relay(relay, node):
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
                if model not in effective_models(target, catalog):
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
