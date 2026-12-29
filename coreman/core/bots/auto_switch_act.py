"""额度用完时自动换运行时：动手的那一半。全平台档位（`auto_switch_mode`）为 on 时才会走到。

入口是 `ensure_capacity`：看这位员工当前席位的账号是不是用完了，用完就按 `plan_switch` 排好的
候选依次试——换席位当场完成；换到别的实例是排一个后台切换作业（与管理台的切换同一个）；
都不行就算出额度最早什么时候恢复，让调用方把这一轮放回队列等。每试一个候选记一条
`auto_switch_events`。调用方（开轮前、轮中撞限、定时任务）只看返回的 `Act` 决定这一轮怎么办，
并且一律经 `ensure_within` 调用：出错或超时都按「没开」处理，这一轮照旧收尾。

防来回切换靠一条前提：只有「当前席位的账号确实用完了」才换。刚换上的新账号只要没用完，
不论过了多久都不会被换走。动手之前的每一步都重新看一眼库里此刻的状态，不拿排方案时的旧数。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.audit import record_audit
from coreman.core.bots import auto_switch, rebind, switch_weight
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, rebind_bound, validate_switch
from coreman.core.bots.workspace_transfer import WorkspaceMode
from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.chat.rate_limit import _UNHEALTHY
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AutoSwitchEvent,
    Bot,
    BotMember,
    RelayServer,
    RuntimeAccount,
    RuntimeNode,
    Task,
    User,
)
from coreman.core.errors import ApiError
from coreman.core.logging import failure_fields, get_logger
from coreman.core.relay import accounts, seat_probe, seat_switch
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.relay.capacity import Capacity, of_account
from coreman.core.relay.custom_providers import is_ext_model
from coreman.core.relay.labels import load_nodes
from coreman.core.settings_store import SettingsStore
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

# 换实例的作业在排队或进行中：等它的那一轮隔这么久再看一眼（员工进入迁移后任务本来就不会被认领）。
RELAY_WAIT_SECONDS = 15.0
# 哪儿都没余量、又不知道什么时候恢复：过这么久再试；同一次事件里逐次加倍，最长 6 小时。
WAIT_FALLBACK = timedelta(minutes=30)
WAIT_FALLBACK_MAX = timedelta(hours=6)
# 最长等这么久，与业务系统任务等额度一致。
WAIT_MAX = timedelta(days=7)
# 一条消息最多引发这么多次切换，之后只等不换。
MAX_SWITCHES = 3
# 刚失败过（或读不到额度被跳过）的候选，这么久之内不再试。
RETRY_AFTER = timedelta(minutes=30)
# 上一次等待预计恢复之后这么久之内又没余量：算同一次事件，不再重复告诉会话。
SAME_INCIDENT = timedelta(minutes=15)
# 自动换席位记审计时的操作人。
AUDIT_LOGIN = "auto-switch"
# 同一台节点上别人正在换席位时：最多等这么久，每隔这么久看一次；等不到就把这一轮放回队列。
SEAT_WAIT_SECONDS = 20.0
SEAT_POLL_SECONDS = 2.0
# 一轮对话（或一次定时执行）最多等自动切换这么久；超过就照旧收尾，换到一半的在后台做完。
TURN_BUDGET_SECONDS = 60.0
# 席位刚被自动换过、这么久之内又来一次说不清是哪个席位撞的限：先不当作新席位用完的依据。
FLAP_WINDOW = timedelta(minutes=10)
# 同一次事件里别的员工刚被换去、或正要换去的实例往后排：看这么久之内的。
HERD_WINDOW = timedelta(minutes=10)
# 暂停席位时没被换走的员工，记录里的原因。
NOWHERE = "没有可换去的运行时"
NOT_MOVED = "候选都没有换成"
STAYS = "，先留在暂停的席位上照常工作"
# 平台替员工挑目标的切换作业：额度用完时自动排的、管理员迁出节点时排的，和调度员替人排的。
PLACED_ORIGINS = ("auto", auto_switch.EVACUATE_ORIGIN, auto_switch.DISPATCHER_ORIGIN)


@dataclass(frozen=True)
class Act:
    """这一轮该怎么办。

    - `off`：自动切换没开（全平台不是 on，或这位员工设为不换），或自动切换自己出了错：照旧处理。
    - `healthy`：当前席位的账号还有余量（没用完，或别人刚换好）：这一轮照常跑。
    - `seat`：刚换了席位，实例没变：这一轮照常跑。
    - `rebound`：刚把员工改绑到看得见同一份工作目录的另一个实例（只改绑定，见
      core/bots/rebind.py）：没有排作业、没有隔离，这一轮照常跑，开轮时落在新实例上。
    - `relay`：换实例的作业在排队或进行中：这一轮放回队列等它（`started` 表示是这次新排的）。
    - `wait`：哪儿都没有余量：放回队列等到 `resume_at`；`first` 表示这个会话在这次事件里
      第一次等，可以告诉使用者一声。
    """

    kind: Literal["off", "healthy", "seat", "rebound", "relay", "wait"]
    resume_at: datetime | None = None
    first: bool = False
    started: bool = False


class _Skip(Exception):
    """这个候选现在不能用（读不到额度、读出来已用完、动手前复查没过）：跳过，不算切换失败。"""


async def _current(
    session: AsyncSession, relay_id: uuid.UUID, now: datetime
) -> tuple[RelayServer | None, Origin | None, Capacity]:
    """员工所在实例此刻的当前席位、它的账号，以及这个账号的余量。"""
    relay = await session.get(RelayServer, relay_id, populate_existing=True)
    if relay is None or relay.runtime_node_id is None:
        return None, None, Capacity("unknown")
    origin = await auto_switch.origin_of(session, relay, None)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    key = accounts.seat_ref(node, relay.model_provider, None).account
    row = (
        await session.get(RuntimeAccount, (relay.model_provider, key), populate_existing=True)
        if key
        else None
    )
    return relay, origin, of_account(row, relay.model_provider, now, relay=relay)


async def account_spent(session: AsyncSession, relay_id: uuid.UUID, now: datetime) -> bool:
    """实例当前席位的账号真的用完了（不把刚撞限当依据）。"""
    _, _, room = await _current(session, relay_id, now)
    return room.state == "exhausted"


async def _paused(session: AsyncSession, relay: RelayServer | None) -> bool:
    """这个实例的当前席位被管理员暂停了服务。"""
    if relay is None or relay.runtime_node_id is None:
        return False
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    return accounts.seat_paused(relay, node)


async def _switch_in_flight(session: AsyncSession, bot: Bot) -> bool:
    """这位员工已经有一个切换作业（或别的工作目录操作）在排队或进行中。"""
    # 状态卡住且期限已过的不算：与管理台发起切换时同一条规则。
    if bot.workspace_state in {"migrating", "initializing", "busy"} and (
        bot.workspace_deadline is None or bot.workspace_deadline > utcnow()
    ):
        return True
    found = await session.scalar(
        select(Task.id)
        .where(Task.bot_id == bot.id, Task.kind == "relay_switch", Task.status.in_(tasks.OPEN))
        .limit(1)
    )
    return found is not None


async def _seat_just_switched(session: AsyncSession, relay_id: uuid.UUID, now: datetime) -> bool:
    """这个实例所在节点的席位在 `FLAP_WINDOW` 之内被自动换过。"""
    found = await session.scalar(
        select(AutoSwitchEvent.id)
        .where(
            AutoSwitchEvent.outcome == "switched",
            AutoSwitchEvent.kind == "seat",
            AutoSwitchEvent.target_relay_id == relay_id,
            AutoSwitchEvent.created_at > now - FLAP_WINDOW,
        )
        .limit(1)
    )
    return found is not None


async def _incoming(session: AsyncSession, now: datetime) -> Counter[uuid.UUID]:
    """各实例上「平台正要换来」和「刚换来」的员工数：排队或进行中的、由平台挑目标的切换作业
    （自动切换与迁出节点），加上 `HERD_WINDOW` 之内换成的。绑定数要等作业做完才变，一个账号
    用完、或一台节点迁出时，上面的员工会同时来挑。"""
    counts: Counter[uuid.UUID] = Counter()
    target = Task.payload["target_relay_server_id"].astext
    queued = await session.execute(
        select(target, func.count())
        .where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload["origin"].astext.in_(PLACED_ORIGINS),
        )
        .group_by(target)
    )
    for value, count in queued:
        try:
            counts[uuid.UUID(str(value))] += count
        except ValueError:
            continue
    landed = await session.execute(
        select(AutoSwitchEvent.target_relay_id, func.count())
        .where(
            AutoSwitchEvent.outcome == "switched",
            AutoSwitchEvent.kind == "relay",
            AutoSwitchEvent.target_relay_id.is_not(None),
            AutoSwitchEvent.created_at > now - HERD_WINDOW,
        )
        .group_by(AutoSwitchEvent.target_relay_id)
    )
    for relay_id, count in landed:
        counts[relay_id] += count
    return counts


def _points(value: object) -> float:
    """作业或记录上记的预留量；没记的（旧作业、迁出节点和调度员代换排的）按默认值。"""
    try:
        points = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return switch_weight.DEFAULT_WEIGHT
    return points if points > 0 else switch_weight.DEFAULT_WEIGHT


async def _reserved(
    session: AsyncSession, plan: list[Candidate], now: datetime
) -> dict[uuid.UUID, float]:
    """方案里各实例所在的账号上，已经预留给别的员工的额度（百分点）。

    算的是与 `_incoming` 同一批员工（平台正要换来的、`HERD_WINDOW` 之内刚换来的），但按各自
    换走时记下的用量加起来，而不是数人数；并且按账号合计：同一个账号的几个实例共用一份额度，
    别人换去其中一个，另一个的余量也少了。
    """
    by_relay: defaultdict[uuid.UUID, float] = defaultdict(float)
    queued = await session.execute(
        select(
            Task.payload["target_relay_server_id"].astext, Task.payload[("auto", "weight")].astext
        ).where(
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload["origin"].astext.in_(PLACED_ORIGINS),
        )
    )
    for value, points in queued:
        try:
            by_relay[uuid.UUID(str(value))] += _points(points)
        except ValueError:
            continue
    landed = await session.execute(
        select(AutoSwitchEvent.target_relay_id, AutoSwitchEvent.detail["weight"].astext).where(
            AutoSwitchEvent.outcome == "switched",
            AutoSwitchEvent.kind == "relay",
            AutoSwitchEvent.target_relay_id.is_not(None),
            AutoSwitchEvent.created_at > now - HERD_WINDOW,
        )
    )
    for relay_id, points in landed:
        by_relay[relay_id] += _points(points)
    if not by_relay:
        return {}
    wanted = {c.relay_id for c in plan if c.kind == "relay"}
    relays = list(
        await session.scalars(select(RelayServer).where(RelayServer.id.in_(wanted | set(by_relay))))
    )
    nodes = await load_nodes(session, relays)
    account = {
        r.id: (
            r.model_provider,
            accounts.seat_ref(nodes.get(r.runtime_node_id), r.model_provider, None).account
            or f"relay:{r.id}",
        )
        for r in relays
    }
    by_account: defaultdict[tuple[str, str], float] = defaultdict(float)
    for relay_id, points in by_relay.items():
        if relay_id in account:
            by_account[account[relay_id]] += points
    return {
        relay_id: by_account[account[relay_id]]
        for relay_id in wanted
        if relay_id in account and account[relay_id] in by_account
    }


async def _weight(
    session: AsyncSession, bot_id: uuid.UUID, relay_id: uuid.UUID, now: datetime
) -> float | None:
    """这位员工在原账号上占了多少额度（百分点），记在切换上给别的员工挑去处时用。算不出来、
    出了错都为 None（按默认值预留），不影响切换本身。"""
    try:
        async with session.begin_nested():
            relay = await session.get(RelayServer, relay_id)
            if relay is None:
                return None
            return await switch_weight.weight(session, bot_id, relay, now)
    except Exception:  # noqa: BLE001 只是排序用的参考数，出任何错都不该拦住切换
        log.warning("auto_switch_weight_failed", bot_id=str(bot_id), exc_info=True)
        return None


def _target(kind: str | None, relay_id: uuid.UUID | None, seat_id: str | None) -> tuple[Any, ...]:
    return (kind, relay_id, seat_id)


async def tried_targets(
    session: AsyncSession, bot_id: uuid.UUID, now: datetime
) -> set[tuple[Any, ...]]:
    """这位员工在 `RETRY_AFTER` 之内失败过或被跳过的候选，每个是（kind，实例，席位）。"""
    rows = await session.execute(
        select(
            AutoSwitchEvent.kind, AutoSwitchEvent.target_relay_id, AutoSwitchEvent.target_seat_id
        ).where(
            AutoSwitchEvent.bot_id == bot_id,
            AutoSwitchEvent.outcome.in_(("failed", "skipped")),
            AutoSwitchEvent.kind.is_not(None),
            AutoSwitchEvent.created_at > now - RETRY_AFTER,
        )
    )
    return {_target(*row) for row in rows}


async def _fresh_plan(session: AsyncSession, bot: Bot, now: datetime) -> list[Candidate]:
    """此刻的方案：去掉刚失败过或刚被跳过的候选（不在同一个坏目标上打转），再按「账号已用 +
    同一次事件里已经预留给别的员工的」重排（不让一个账号上的员工都挤到同一个账号上，也不把人
    分到快用完的账号上）。"""
    tried = await tried_targets(session, bot.id, now)
    plan = [
        c
        for c in await auto_switch.plan_switch(session, bot, now)
        if _target(c.kind, c.relay_id, c.seat_id) not in tried
    ]
    return auto_switch.spread_by_load(plan, await _reserved(session, plan, now))


async def _probe(
    session: AsyncSession,
    relay: RelayServer,
    seat_id: str,
    cipher: Cipher | None,
    now: datetime,
    *,
    active: bool,
) -> None:
    """余量不知道的候选：先用它的席位读一次额度；读不到或读出来已用完就跳过。

    `active` 表示读的是 `relay` 的当前席位（换实例的目标）：节点没报账号时读数只记在实例上。
    """
    try:
        observed = await seat_probe.probe_seat_quota(session, relay, seat_id, cipher)
    except (seat_probe.SeatProbeUnsupported, AgentError, TimeoutError) as exc:
        raise _Skip(f"读不到额度：{exc}") from exc
    await session.commit()
    if not observed:
        raise _Skip("读不到额度")
    node = await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
    key = accounts.seat_ref(node, relay.model_provider, seat_id).account
    row = (
        await session.get(RuntimeAccount, (relay.model_provider, key), populate_existing=True)
        if key
        else None
    )
    fresh = await session.get(RelayServer, relay.id, populate_existing=True) if active else None
    room = of_account(row, relay.model_provider, now, relay=fresh)
    if room.state in ("unknown", "exhausted"):
        raise _Skip("读不到额度" if room.state == "unknown" else "读出来额度已用完")


async def _attempt_failed(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin | None,
    candidate: Candidate,
    plan: list[Candidate],
    error: str,
    skipped: bool,
    started: float,
    now: datetime,
) -> None:
    async with factory() as session:
        await auto_switch.record(
            session,
            bot_id=bot_id,
            trigger=trigger,
            mode="on",
            origin=origin,
            outcome="skipped" if skipped else "failed",
            now=now,
            chosen=candidate,
            plan=plan,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=error,
        )
        await session.commit()
    log.info(
        "auto_switch_candidate_failed",
        bot_id=str(bot_id),
        kind=candidate.kind,
        tier=candidate.tier,
        skipped=skipped,
    )


async def _try_seat(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    now: datetime,
) -> Literal["seat", "failed", "moved"]:
    """换到这个席位；成功返回 `seat`。失败（`failed`）时绑定和当前席位都没变，记一条原因。员工
    已经被别的轮次换走（只有这一条不成立）时返回 `moved`，什么都不记，与 `_try_relay` 同义。
    调用方持有席位锁，`candidate` 出自拿到锁之后重新排的方案（席位的登录状态来自心跳，最多旧
    一分钟：节点说这个席位不能用时按失败记，接着试下一个）。"""
    started = time.monotonic()
    assert candidate.seat_id is not None
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id, populate_existing=True)
            if bot is not None and _moved(bot, origin):
                return "moved"
            if (
                bot is None
                or not auto_switch.plannable(bot)
                or bot.relay_server_id != candidate.relay_id
            ):
                raise _Skip("员工已不在这台运行时上，或现在不能切换")
            relay = await session.get(RelayServer, candidate.relay_id)
            if relay is None or relay.runtime_node_id is None:
                raise _Skip("实例已不存在")
            if candidate.needs_probe:
                await _probe(session, relay, candidate.seat_id, cipher, now, active=False)

            async def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
                return await call_agent(relay, cipher, operation, payload)

            previous = await seat_switch.activate(
                session,
                relay.runtime_node_id,
                relay,
                relay.model_provider,
                candidate.seat_id,
                call,
            )
            await record_audit(
                session,
                action="runtime.seat_activate",
                actor_id=None,
                actor_login=AUDIT_LOGIN,
                target_type="runtime_node",
                target_id=str(relay.runtime_node_id),
                diff={"seat": [previous, candidate.seat_id], "bot": [None, str(bot_id)]},
            )
            try:
                async with session.begin_nested():
                    await auto_switch.record(
                        session,
                        bot_id=bot_id,
                        trigger=trigger,
                        mode="on",
                        origin=origin,
                        outcome="switched",
                        now=now,
                        chosen=candidate,
                        plan=plan,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
            except Exception:  # noqa: BLE001 节点已经换了席位：记录出错不能让席位和额度回滚
                log.warning("auto_switch_seat_not_recorded", bot_id=str(bot_id), exc_info=True)
            await session.commit()
    except (_Skip, AgentError, ApiError, TimeoutError) as exc:
        await _attempt_failed(
            factory,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            error=str(exc) or type(exc).__name__,
            skipped=isinstance(exc, _Skip),
            started=started,
            now=now,
        )
        return "failed"
    log.info("auto_switch_seat", bot_id=str(bot_id), seat=candidate.seat_id)
    return "seat"


def _moved(bot: Bot, origin: Origin) -> bool:
    """员工还能切换，只是已经不在排方案时的那个实例上了：同一位员工的另一轮刚把它换走。"""
    return bot.relay_server_id != origin.relay_id and auto_switch.plannable(bot)


async def _try_relay(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    hit: bool,
    now: datetime,
    probed: bool = False,
    workspace_mode: WorkspaceMode = "copy",
) -> Literal["queued", "in_flight", "failed", "off", "moved"]:
    """排一个换到这个实例的后台切换作业（与管理台的切换同一个处理器，载荷 origin=auto）。

    加锁顺序与管理台发起切换一致：先按员工创建人的身份过切换的全部校验（无人值守：创建人按
    普通成员算；其中会取目标节点的锁），再锁住员工，并在锁下把校验之后可能变了的再看一遍
    （档位还是 on、没有切换在进行、还在原来的实例上、还能切换、创建人账号还在用）。反过来
    先锁员工再取节点锁，会与管理台同时切换同一位员工时互相等死。数据库报错（死锁、锁超时）
    当作这个候选失败。已有切换在进行时不再排。员工已经被别的轮次换走（只有这一条不成立）时返回
    `moved`，什么都不记：调用方按员工此刻的状态重新看。`probed`：调用方刚为这个候选读过额度
    （只改绑定的现场确认没成立），不再读第二次。`hit` 记进载荷：
    这次决定凭的是撞限本身（账号没被记成用完），作业开始时据此复查。`workspace_mode`：原节点
    断了时用目标上现成的目录（`existing`），其余都是复制。作业的结论由处理器记进
    `auto_switch_events`。
    """
    started = time.monotonic()
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            if target is None:
                raise _Skip("目标实例已不存在")
            if candidate.needs_probe and not probed:
                node = await session.get(RuntimeNode, target.runtime_node_id)
                seat = accounts.active_seat(node, target.model_provider)
                await _probe(session, target, seat, cipher, now, active=True)
            bot = await session.get(Bot, bot_id, populate_existing=True)
            if bot is None:
                raise _Skip("员工已不存在")
            if _moved(bot, origin):
                return "moved"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            # 在取任何锁之前算：只是几条只读查询。
            weight = await _weight(session, bot_id, origin.relay_id, now)
            creator = await session.get(User, bot.created_by, populate_existing=True)
            if creator is None or creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            await validate_switch(
                session,
                bot=bot,
                target=target,
                model=None,
                actor=creator,
                member_ids=member_ids,
                workspace_mode=workspace_mode,
                unattended=True,
            )
            # 与管理台发起切换同一把锁、同一组判断：同一位员工同一时刻只有一个切换作业。
            # 档位在加锁之前读：读设置可能另占一条连接，不在持有员工行锁和节点锁时做。
            if await auto_switch.mode(store) != "on":
                return "off"
            await session.refresh(bot, with_for_update=True)
            if await _switch_in_flight(session, bot):
                return "in_flight"
            if _moved(bot, origin):
                return "moved"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            await session.refresh(creator)
            if creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            await tasks.enqueue(
                session,
                tasks.NewTask(
                    bot_id=bot.id,
                    kind="relay_switch",
                    # 切换要等员工手上这一轮结束，可能很久，不占快车道的槽位。
                    lane="normal",
                    priority=5,
                    user_id=creator.id,
                    payload={
                        "origin": "auto",
                        "user_id": str(creator.id),
                        "target_relay_server_id": str(target.id),
                        "workspace_mode": workspace_mode,
                        "auto": {
                            "trigger": trigger,
                            "origin": {
                                "relay_id": str(origin.relay_id),
                                "seat_id": origin.seat_id,
                                "account": origin.account,
                            },
                            "hit": hit,
                            # 它在原账号上占的额度（百分点）：别的员工挑去处时算作目标上的预留。
                            "weight": weight,
                            "candidate": candidate.as_json(),
                            "candidates": len(plan),
                            "at": now.isoformat(),
                        },
                    },
                ),
            )
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError, DBAPIError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
        if isinstance(exc, DBAPIError):
            message = "数据库繁忙，稍后再试"
            log.warning("auto_switch_relay_db_error", bot_id=str(bot_id), exc_info=True)
        await _attempt_failed(
            factory,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            error=message or type(exc).__name__,
            skipped=isinstance(exc, _Skip),
            started=started,
            now=now,
        )
        return "failed"
    log.info("auto_switch_relay_queued", bot_id=str(bot_id), target=str(candidate.relay_id))
    return "queued"


async def _try_rebind(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    candidate: Candidate,
    plan: list[Candidate],
    now: datetime,
) -> Literal["rebound", "unavailable", "in_flight", "failed", "off", "moved"]:
    """方案里标了「只改绑定」的候选：现场确认条件还成立，就当场把员工改绑过去，不排切换作业。

    - `rebound`：改好了，记了一条 `switched`（`detail.rebind` 为真）。
    - `unavailable`：条件不成立（开关关了、节点没了能力、探测出来不是同一份目录、探测超时、
      现场确认出了意料之外的错……），什么都没改也不记：调用方照原来的方式给这个候选排切换作业，
      由那边记结论。
    - `in_flight` / `off` / `failed` / `moved`：与 `_try_relay` 同义（`failed` 已记一条原因）。

    加锁顺序、锁下的那一组复查都与 `_try_relay` 相同：余量不知道的先读一次额度（便宜，读不出
    余量就不必再去探测目录），再确认条件（要连节点，这时不持有任何锁；探测与问镜像各有时限），
    再过切换的全部校验（取节点锁），再看档位，再锁员工并把之后可能变了的再看一遍，最后在同一个
    事务里改绑定并记录。
    """
    started = time.monotonic()
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            if target is None:
                raise _Skip("目标实例已不存在")
            if candidate.needs_probe:
                node = await session.get(RuntimeNode, target.runtime_node_id)
                seat = accounts.active_seat(node, target.model_provider)
                await _probe(session, target, seat, cipher, now, active=True)
            bot = await session.get(Bot, bot_id, populate_existing=True)
            if bot is None:
                raise _Skip("员工已不存在")
            if _moved(bot, origin):
                return "moved"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            weight = await _weight(session, bot_id, origin.relay_id, now)
            try:
                ready = await rebind.ready(
                    session, bot=bot, target=target, requested=None, cipher=cipher
                )
            except Exception as exc:  # noqa: BLE001 现场确认出任何错都按条件不成立：照旧排作业
                log.warning(
                    "auto_switch_rebind_check_failed", bot_id=str(bot_id), **failure_fields(exc)
                )
                return "unavailable"
            # 探测的结论（两台节点是不是同一份目录）先落库，下次排方案用得上。
            await session.commit()
            if ready is None:
                return "unavailable"
            creator = await session.get(User, bot.created_by, populate_existing=True)
            if creator is None or creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            old_model = bot.model
            new_model = await validate_switch(
                session,
                bot=bot,
                target=target,
                model=None,
                actor=creator,
                member_ids=member_ids,
                unattended=True,
            )
            # 档位在锁员工之前读：读设置可能另占一条连接，不在持有员工行锁和节点锁时做。
            if await auto_switch.mode(store) != "on":
                return "off"
            await session.refresh(bot, with_for_update=True)
            if await _switch_in_flight(session, bot):
                return "in_flight"
            if _moved(bot, origin):
                return "moved"
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                raise _Skip("员工已不在原来的运行时上，或现在不能切换")
            await session.refresh(creator)
            if creator.status != "active":
                raise _Skip("员工的创建人账号已停用或不存在")
            result = await rebind_bound(
                session,
                bot=bot,
                target=target,
                ready=ready,
                new_model=new_model,
                actor=creator,
                ip=None,
                automatic=True,
            )
            if result is None:
                await session.rollback()
                return "unavailable"
            try:
                async with session.begin_nested():
                    await auto_switch.record(
                        session,
                        bot_id=bot_id,
                        trigger=trigger,
                        mode="on",
                        origin=origin,
                        outcome="switched",
                        now=now,
                        chosen=candidate,
                        plan=plan,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        detail={
                            "rebind": True,
                            "model": [old_model, new_model],
                            "weight": weight,
                        },
                    )
                    if new_model != old_model:
                        await sessions.mark_switch_notice(session, bot.id, new_model)
            except Exception:  # noqa: BLE001 记录出错不能让已经做完的改绑回滚
                log.warning("auto_switch_result_not_recorded", bot_id=str(bot_id), exc_info=True)
            # 换好了：这位员工等额度而排着的别的消息、停着的任务不用等到原定时间了。
            from coreman.core.work_tasks import wakeups

            await tasks.wake_quota_waiters(session, bot_id=bot_id)
            await wakeups.quota_restored(session, now, bot_id=bot_id)
            await session.commit()
    except (_Skip, SwitchError, AgentError, ApiError, TimeoutError, DBAPIError) as exc:
        message = exc.message if isinstance(exc, SwitchError) else str(exc)
        if isinstance(exc, DBAPIError):
            message = "数据库繁忙，稍后再试"
            log.warning("auto_switch_rebind_db_error", bot_id=str(bot_id), exc_info=True)
        await _attempt_failed(
            factory,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            error=message or type(exc).__name__,
            skipped=isinstance(exc, _Skip),
            started=started,
            now=now,
        )
        return "failed"
    log.info("auto_switch_rebound", bot_id=str(bot_id), target=str(candidate.relay_id))
    return "rebound"


class Superseded(SwitchError):
    """自动排的切换作业开始执行时情况已经变了，不用换了：记成跳过，不算失败。"""

    def __init__(self, reason: str) -> None:
        super().__init__(409, reason)


async def recheck(
    session: AsyncSession,
    store: SettingsStore,
    bot: Bot,
    payload: dict[str, Any],
    now: datetime,
) -> None:
    """自动排的切换作业开始执行时再看一眼：排队和等上一个作业的工夫情况可能变了。不该再换时抛
    `Superseded`（原因给人看）。目标的可见性、团队、登录状态、助理池由 `switch_relay` 带锁再判。

    - 全平台档位已经不是 on，或这位员工不再允许换实例；
    - 员工已经不在排作业时的那个实例上（有人手动换过）；
    - 当前席位的账号已经有余量（额度恢复了，或席位被换过）——除非当前席位暂停了服务，或当初
      凭的是撞限本身、席位也没变；因为节点断了排的不看余量，看节点恢复了没有；
    - 目标实例所在节点离线、在下线，或目标实例状态异常（与排方案时同一条规则）；
    - 目标实例当前席位的账号此刻已经用完。
    """
    info: dict[str, Any] = payload.get("auto") or {}
    source: dict[str, Any] = info.get("origin") or {}
    if await auto_switch.mode(store) != "on" or auto_switch.setting_of(bot) not in (
        "on",
        "same_model",
    ):
        raise Superseded("自动换运行时已关闭")
    if bot.relay_server_id is None or str(bot.relay_server_id) != str(source.get("relay_id")):
        raise Superseded("员工已不在原来的运行时上")
    relay, current, room = await _current(session, bot.relay_server_id, now)
    if relay is None or current is None:
        raise Superseded("员工已不在原来的运行时上")
    if info.get("trigger") == auto_switch.NODE_OFFLINE_TRIGGER:
        node = await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
        if auto_switch.usable(node):
            raise Superseded("运行节点恢复了，不用换了")
    elif (
        room.state != "exhausted"
        and not await _paused(session, relay)
        and not (info.get("hit") and current.seat_id == source.get("seat_id"))
    ):
        raise Superseded("当前账号已有余量，不用换了")
    await recheck_target(session, payload, now)


async def recheck_target(session: AsyncSession, payload: dict[str, Any], now: datetime) -> None:
    """切换作业开始执行时看目标还能不能去：目标实例所在节点离线、在下线，目标实例状态异常，
    它的当前席位暂停了服务，或当前席位的账号此刻已经用完，都抛 `Superseded`。自动切换与迁出
    节点的作业共用。"""
    try:
        target_id = uuid.UUID(str(payload.get("target_relay_server_id")))
    except ValueError:
        return
    target, _, there = await _current(session, target_id, now)
    if target is None:
        return
    # 与排方案时同一条规则：离线、在下线、不健康的目标不去，否则员工要隔离到准备超时。
    node = await session.get(RuntimeNode, target.runtime_node_id, populate_existing=True)
    if not auto_switch.usable(node):
        raise Superseded("目标运行时已离线或正在下线")
    if target.health_status in _UNHEALTHY:
        raise Superseded("目标运行时状态异常")
    if accounts.seat_paused(target, node):
        raise Superseded("目标运行时的当前席位已暂停服务")
    if there.state == "exhausted":
        raise Superseded("目标账号的额度已用完")


async def relay_done(
    session: AsyncSession,
    bot: Bot,
    payload: dict[str, Any],
    *,
    old_model: str | None,
    new_model: str | None,
    error: str | None,
    now: datetime,
    skipped: bool = False,
    rebind: bool = False,
    started_at: datetime | None = None,
) -> None:
    """自动排的切换作业有了结论：记一条 `switched`、`failed` 或 `skipped`。换完之后员工用的模型
    变了（换了底座，或目标实例不提供原来的模型）的，给它的每个会话记下「下一条回复末尾说一句
    换成了哪个模型」。提交由调用方（切换作业的处理器）做；这里出错只记日志，不影响切换本身。

    耗时从排作业的时候算起；给了 `started_at`（迁出节点的作业：可能排了几个小时）就从作业真正
    开始做的时候算起。"""
    info: dict[str, Any] = payload.get("auto") or {}
    try:
        candidate = Candidate.from_json(info["candidate"])
        source = info["origin"]
        origin = Origin(uuid.UUID(str(source["relay_id"])), source["seat_id"], source["account"])
        queued_at = datetime.fromisoformat(info["at"])
    except (KeyError, TypeError, ValueError):
        log.warning("auto_switch_payload_unreadable", bot_id=str(bot.id))
        return
    outcome = "switched" if error is None else ("skipped" if skipped else "failed")
    try:
        async with session.begin_nested():
            await auto_switch.record(
                session,
                bot_id=bot.id,
                trigger=str(info.get("trigger") or "limit_hit"),
                mode="on",
                origin=origin,
                outcome=outcome,
                now=now,
                chosen=candidate,
                duration_ms=int((now - (started_at or queued_at)).total_seconds() * 1000),
                error=error,
                detail={
                    "candidates_at_decision": info.get("candidates"),
                    "model": [old_model, new_model],
                    # 换成之后 `HERD_WINDOW` 之内还算作目标账号上的预留（见 `_reserved`）。
                    "weight": info.get("weight"),
                    # 作业里只改了绑定（两台节点第一次互相切换时还会排作业）。
                    **({"rebind": True} if rebind else {}),
                },
            )
            # 迁出节点、调度员代切换、暂停席位、节点断了换走的不记这句：那句话说的是「额度原因」，
            # 这几种都不是。
            if (
                error is None
                and new_model
                and new_model != old_model
                and info.get("trigger")
                not in (
                    auto_switch.EVACUATE_TRIGGER,
                    auto_switch.DISPATCHER_TRIGGER,
                    auto_switch.SEAT_PAUSED_TRIGGER,
                    auto_switch.NODE_OFFLINE_TRIGGER,
                )
            ):
                await sessions.mark_switch_notice(session, bot.id, new_model)
    except Exception:  # noqa: BLE001 记录出错不能让已经做完的切换回滚
        log.warning("auto_switch_result_not_recorded", bot_id=str(bot.id), exc_info=True)
    if payload.get("origin") == auto_switch.DISPATCHER_ORIGIN:
        from coreman.core.work_tasks import runtime_switch

        try:
            async with session.begin_nested():
                await runtime_switch.job_done(
                    session, bot, payload, outcome=outcome, error=error, new_model=new_model
                )
        except Exception:  # noqa: BLE001 回写确认卡出错不能让已经做完的切换回滚
            log.warning("dispatcher_switch_card_not_updated", bot_id=str(bot.id), exc_info=True)


async def _wait(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    trigger: str,
    origin: Origin,
    room: Capacity,
    session_key: str | None,
    all_failed: bool,
    now: datetime,
) -> Act:
    """哪儿都没有余量（或候选全都失败）：算出最早什么时候恢复，记下这次等待。

    恢复时间取当前账号与各候选账号里最早的那个，有没用完的候选（刚失败过、被跳过）时也算上
    `RETRY_AFTER` 之后再试它；都不知道就过一阵再试（从半小时起逐次加倍，
    最长 `WAIT_FALLBACK_MAX`）。同一个会话在同一次事件里只算第一次（`first`），之后的等待只
    更新那条记录。
    """
    async with factory() as session:
        previous = await session.scalar(
            select(AutoSwitchEvent)
            .where(
                AutoSwitchEvent.bot_id == bot_id,
                AutoSwitchEvent.resume_at.is_not(None),
                AutoSwitchEvent.detail["session_key"].astext == (session_key or ""),
            )
            .order_by(AutoSwitchEvent.id.desc())
            .limit(1)
            .with_for_update()
        )
        first = (
            previous is None
            or previous.resume_at is None
            or previous.resume_at + SAME_INCIDENT < now
        )
        waits = 0 if first or previous is None else int(previous.detail.get("waits") or 1)
        bot = await session.get(Bot, bot_id)
        untils = [room.until] if room.until is not None else []
        plan = await auto_switch.plan_switch(session, bot, now, exhausted=True) if bot else []
        untils += [c.until for c in plan if c.capacity == "exhausted" and c.until is not None]
        if any(c.capacity != "exhausted" for c in plan):
            # 有没用完、只是刚失败过或被跳过的候选：过了 `RETRY_AFTER` 就会再试它。
            untils.append(now + RETRY_AFTER)
        fallback = now + min(WAIT_FALLBACK * 2 ** min(waits, 8), WAIT_FALLBACK_MAX)
        resume_at = max(min(untils, default=fallback), now + timedelta(minutes=1))
        if previous is not None and not first:
            previous.resume_at = resume_at
            previous.detail = {**previous.detail, "waits": waits + 1}
        else:
            await auto_switch.record(
                session,
                bot_id=bot_id,
                trigger=trigger,
                mode="on",
                origin=origin,
                # 有候选但全都没换成：按失败记（告警也分开报）；本来就没有候选：等额度恢复。
                outcome="failed" if all_failed else "waiting",
                now=now,
                resume_at=resume_at,
                error="所有候选都没有换成" if all_failed else None,
                detail={"session_key": session_key or "", "waits": 1},
            )
        await session.commit()
    log.info("auto_switch_waiting", bot_id=str(bot_id), until=resume_at.isoformat(), first=first)
    return Act("wait", resume_at=resume_at, first=first)


async def ensure_capacity(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    bot_id: uuid.UUID,
    trigger: str,
    now: datetime,
    session_key: str | None = None,
    switches: int = 0,
    hit: bool = False,
    hit_seat: str | None = None,
    hit_relay_id: uuid.UUID | None = None,
    again: bool = False,
) -> Act:
    """这位员工当前席位的账号用完了就换运行时；返回这一轮该怎么办（见 `Act`）。

    `switches` 是这条消息已经引发过几次切换，到 `MAX_SWITCHES` 就只等不换。`hit=True` 表示这一轮
    刚撞了限，`hit_relay_id`、`hit_seat` 是跑它的实例和席位。撞限的就是当前席位时，即使账号没被
    记成用完（节点没报账号）也按用完处理——撞限本身就是依据。撞限不算依据的三种情况（这时
    只看账号是不是记成了用完）：

    - 员工已经不在撞限的那个实例上；
    - 撞限的是已经换走的旧席位；
    - 旧驱动不报席位（`hit_seat` 为空），而这台节点的席位刚被自动换过：说不清是哪个席位撞的，
      这条消息第一次撞限时先当作旧席位的，让它在新席位上再试一次。

    当前席位被管理员暂停了服务时也按用完处理；但账号其实还能用，换不走时不等，返回 `healthy`
    留在原席位照常跑。

    试候选的工夫员工被同一位员工的另一轮换走了（几轮同时撞上同一个用完的账号）：不再试剩下的
    候选，按员工此刻所在的实例从头再看一次（`again`，撞限不再算依据）——那边有余量就是
    `healthy`，也用完了就按用完照常处理；只再看这一次，又被换走就等。
    """
    if await auto_switch.mode(store) != "on":
        return Act("off")

    def spent(room: Capacity, origin: Origin, start_seat: str, doubtful: bool, held: bool) -> bool:
        if room.state == "exhausted" or held:
            return True
        if not hit or (hit_relay_id is not None and hit_relay_id != origin.relay_id):
            return False
        if hit_seat is not None:
            return hit_seat == origin.seat_id
        return origin.seat_id == start_seat and not doubtful

    async with factory() as session:
        bot = await session.get(Bot, bot_id)
        if bot is None or bot.relay_server_id is None or auto_switch.setting_of(bot) == "off":
            return Act("off")
        if is_ext_model(bot.model):
            # 外部供应商的额度与节点上的订阅账号无关：不等、不换。
            return Act("off")
        relay, origin, room = await _current(session, bot.relay_server_id, now)
        if relay is None or origin is None or relay.runtime_node_id is None:
            return Act("off")
        start_seat = origin.seat_id
        held = await _paused(session, relay)
        doubtful = (
            hit
            and hit_seat is None
            and switches == 0
            and await _seat_just_switched(session, relay.id, now)
        )
        if not spent(room, origin, start_seat, doubtful, held):
            return Act("healthy")
        if await _switch_in_flight(session, bot):
            return Act("relay")
        if not auto_switch.plannable(bot):
            # 排不了计划（停用、工作目录不可用、没有运行时……）不是额度问题，等也等不好：照旧处理。
            return Act("off")
        plan = await _fresh_plan(session, bot, now) if switches < MAX_SWITCHES else []
        node_id, provider, relay_id = relay.runtime_node_id, relay.model_provider, relay.id
    attempted = 0
    moved = False
    if any(c.kind == "seat" for c in plan):
        try:
            async with seat_switch.guard(
                factory,
                node_id,
                provider,
                wait_seconds=SEAT_WAIT_SECONDS,
                poll_seconds=SEAT_POLL_SECONDS,
            ):
                # 等锁的工夫别人可能已经换好了：重新看一眼，再按此刻的方案动手。
                async with factory() as session:
                    latest_relay, latest, room = await _current(session, relay_id, now)
                    if latest is None:
                        return Act("off")
                    held = await _paused(session, latest_relay)
                    if not spent(room, latest, start_seat, doubtful, held):
                        return Act("healthy")
                    origin = latest
                    bot = await session.get(Bot, bot_id)
                    plan = await _fresh_plan(session, bot, now) if bot is not None else []
                for candidate in [c for c in plan if c.kind == "seat"]:
                    # 档位被调低（管理员关了自动切换）之后不再动手；等锁和读额度可能很久。
                    if await auto_switch.mode(store) != "on":
                        return Act("off")
                    attempted += 1
                    tried = await _try_seat(
                        factory,
                        cipher,
                        bot_id=bot_id,
                        trigger=trigger,
                        origin=origin,
                        candidate=candidate,
                        plan=plan,
                        now=now,
                    )
                    if tried == "seat":
                        return Act("seat")
                    if tried == "moved":
                        moved = True
                        break
        except seat_switch.SeatSwitchBusy:
            # 别人的换席位迟迟没做完：这一轮先放回去，稍后再看。
            return Act("relay")
    for candidate in [c for c in plan if c.kind == "relay" and not moved]:
        attempted += 1
        done = None
        if candidate.rebind:
            # 看得见同一份工作目录的实例：当场改绑定，这一轮不用等。条件不成立的照旧排作业。
            # 档位被调低之后不再动手（前一个候选可能刚花了不少时间）。
            if await auto_switch.mode(store) != "on":
                return Act("off")
            done = await _try_rebind(
                factory,
                store,
                cipher,
                bot_id=bot_id,
                trigger=trigger,
                origin=origin,
                candidate=candidate,
                plan=plan,
                now=now,
            )
            if done == "rebound":
                return Act("rebound")
            if done == "off":
                return Act("off")
            if done == "in_flight":
                return Act("relay")
            if done == "moved":
                moved = True
                break
            if done == "failed":
                continue
        result = await _try_relay(
            factory,
            store,
            cipher,
            bot_id=bot_id,
            trigger=trigger,
            origin=origin,
            candidate=candidate,
            plan=plan,
            # 因为暂停换走的不是撞限：作业开始时按席位还暂停着复查。
            hit=room.state != "exhausted" and not held,
            now=now,
            # 只改绑定的现场确认之前已经读过这个候选的额度（`unavailable` 都在读完之后）。
            probed=done == "unavailable",
        )
        if result == "off":
            return Act("off")
        if result == "moved":
            moved = True
            break
        if result != "failed":
            return Act("relay", started=result == "queued")
    if moved:
        attempted -= 1
        if not again:
            return await ensure_capacity(
                factory,
                store,
                cipher,
                bot_id=bot_id,
                trigger=trigger,
                now=now,
                session_key=session_key,
                switches=switches,
                again=True,
            )
    if held and room.state != "exhausted":
        # 当前席位暂停了服务、账号其实还能用，只是没地方可换（或都没换成）：先留在原席位照常
        # 干活，不让员工停摆；之后每一轮开始前还会再找一次。暂停时那一次留一条记录。
        if trigger == auto_switch.SEAT_PAUSED_TRIGGER:
            await _stay(
                factory,
                bot_id=bot_id,
                relay_id=origin.relay_id,
                outcome="failed" if attempted else "skipped",
                error=(NOT_MOVED if attempted else NOWHERE) + STAYS,
                plan=plan,
                now=now,
            )
        return Act("healthy")
    return await _wait(
        factory,
        bot_id=bot_id,
        trigger=trigger,
        origin=origin,
        room=room,
        session_key=session_key,
        all_failed=attempted > 0,
        now=now,
    )


async def _stay(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    relay_id: uuid.UUID,
    outcome: str,
    error: str,
    plan: list[Candidate] | None = None,
    now: datetime,
) -> None:
    """暂停席位时这位员工没被换走：记一条原因（`trigger=seat_paused`）。"""
    async with factory() as session:
        relay = await session.get(RelayServer, relay_id)
        origin = await auto_switch.origin_of(session, relay, None) if relay else None
        await auto_switch.record(
            session,
            bot_id=bot_id,
            trigger=auto_switch.SEAT_PAUSED_TRIGGER,
            mode="on",
            origin=origin,
            outcome=outcome,
            now=now,
            plan=plan or [],
            error=error,
        )
        await session.commit()


async def move_off_paused(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    relay_id: uuid.UUID,
) -> None:
    """管理员暂停了这个实例的当前席位：给上面的每位员工走一次自动切换（`trigger=seat_paused`）。

    与额度用完时同一套：本机另一个可用席位优先（整台节点一起换），其次按员工的自动切换范围换到
    别的实例；换实例是排切换作业，员工手上这一轮做完才搬。全平台档位不是 on 时什么都不做。
    没被换走的员工各记一条原因：设为不自动换、现在不能切换（停用、工作目录不是就绪状态）、
    哪儿都去不了的，都先留在原席位照常工作。一位员工出错不影响别人。
    """
    async with factory() as session:
        bot_ids = list(
            await session.scalars(
                select(Bot.id).where(Bot.relay_server_id == relay_id).order_by(Bot.name, Bot.id)
            )
        )
    for bot_id in bot_ids:
        if await auto_switch.mode(store) != "on":
            return
        now = utcnow()
        try:
            act = await ensure_capacity(
                factory,
                store,
                cipher,
                bot_id=bot_id,
                trigger=auto_switch.SEAT_PAUSED_TRIGGER,
                now=now,
            )
            if act.kind != "off":
                continue
            async with factory() as session:
                bot = await session.get(Bot, bot_id)
                if bot is None or bot.relay_server_id != relay_id:
                    continue
                reason = (
                    "这位员工设为不自动换运行时"
                    if auto_switch.setting_of(bot) == "off"
                    else "员工现在不能切换（已停用或工作目录不是就绪状态）"
                )
            await _stay(
                factory,
                bot_id=bot_id,
                relay_id=relay_id,
                outcome="skipped",
                error=reason + STAYS,
                now=now,
            )
        except Exception:  # noqa: BLE001 一位员工出错不影响别人
            log.warning("seat_paused_move_failed", bot_id=str(bot_id), exc_info=True)


# 暂停席位时在后台换走员工的任务：留着引用，不让它被回收。
_PAUSE_MOVES: set[asyncio.Task[None]] = set()


def start_move_off_paused(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    *,
    relay_id: uuid.UUID,
) -> None:
    """在后台做 `move_off_paused`，不让管理台的请求等着。"""
    task = asyncio.create_task(move_off_paused(factory, store, cipher, relay_id=relay_id))
    _PAUSE_MOVES.add(task)
    task.add_done_callback(_PAUSE_MOVES.discard)


# 进行中的调用：留着引用，超时或调用方被取消之后它还要在后台做完。
_RUNNING: set[asyncio.Future[Act]] = set()


def _done(task: asyncio.Future[Act]) -> None:
    _RUNNING.discard(task)
    if not task.cancelled():
        # 取走异常：没人等它的时候事件循环不必再报一次。
        task.exception()


def _late(task: asyncio.Future[Act]) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.warning("auto_switch_late_failure", exc_info=task.exception())


async def ensure_within(
    seconds: float,
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    **kwargs: Any,
) -> Act:
    """`ensure_capacity` 给对话与定时任务用的入口：出错、或超过 `seconds` 秒还没有结论，都返回
    `Act("off")`，调用方照旧收尾（额度表与切换卡、或直接开这一轮），不会因为自动切换丢掉回复。

    超时不取消：换到一半的席位让它在后台做完并记下来（取消会留下节点换了、平台没记的状态）。
    """
    task = asyncio.ensure_future(ensure_capacity(factory, store, cipher, **kwargs))
    _RUNNING.add(task)
    task.add_done_callback(_done)
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=seconds)
    except asyncio.CancelledError:
        # 调用方被取消：后台的继续做完，之后失败了也要留一条日志。
        task.add_done_callback(_late)
        raise
    except TimeoutError:
        task.add_done_callback(_late)
        log.warning("auto_switch_timed_out", bot_id=str(kwargs.get("bot_id")), seconds=seconds)
    except Exception:  # noqa: BLE001 自动切换出任何错都不能影响这一轮
        log.warning("auto_switch_failed", bot_id=str(kwargs.get("bot_id")), exc_info=True)
    return Act("off")
