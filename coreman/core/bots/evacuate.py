"""迁出一台节点上的全部员工：管理员在节点上发起，平台给上面每位员工各挑一个别的节点上的实例，
排一个切换作业（与管理台的切换同一个处理器）。维护机器、下线节点之前用。

这是人发起的操作：不看全平台自动切换的档位，也不看员工自己的「额度用完时自动换运行时」设置
（设成不换、只换席位的照样迁）。个人助理不迁：它换机不带目录内容，而且只有所有者本人能给它换
运行时，这里只报个数。

挑目标用自动切换的那套排法（`plan_switch`），差别有五处：

- 可见性与团队策略按发起迁出的管理员的身份过，和他在管理台手动切换时一样；
- 只要别的节点上的实例：换席位、本机的另一种 AI 都不算迁出；
- 与员工当前账号相同的实例也可以去（迁出不是因为账号用完；账号真用完了的照旧不选）；
- 另一种 AI 上的实例默认不去（换过去模型会变）；发起时明确允许了才去；
- 同一批里前面的员工已经选了的实例往后排（`spread`），不让大家都挤到同一台。

余量不知道的候选不先读额度（读一次要等节点，预览不该有副作用）：排在同一层有余量的后面，
轮到了就用。这位员工最近失败过或被跳过的目标先不选（与自动切换同一个时限）。

每位员工：先过切换的全部校验（其中取目标节点的锁），再锁员工行并复查，然后排作业——加锁顺序
与管理台发起切换、自动切换一致。作业的载荷 origin=evacuate；处理器执行前用 `recheck` 复查，
不发聊天回执，结论记进 `auto_switch_events`（trigger=manual_evacuate，mode 一律记 on：这是
动了手的）。

同一台节点迁出的作业一个一个做（`ahead`）：节点上的目录操作本来就是串行的，一起开始只会让
后面的员工隔离着干等前面的搬完。排在后面的作业不占槽位，每隔 `QUEUE_POLL_SECONDS` 看一次；
这期间它的员工照常在原节点上工作。排在最前面的那个做了超过 `QUEUE_MAX` 还没结束（卡住了）时，
后面的不做了，记成跳过（`expired`）；队伍一直在动时，排在后面的等多久都照样做。

迁出的作业从不「只改绑定」（见 core/bots/rebind.py）：那条路把手上的轮次、后台任务和还没接
过来的会话留在原节点上，而迁出就是为了让原节点可以停。它照原来的流程隔离、等手上这一轮、
把会话搬过去。
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AutoSwitchEvent,
    BackgroundRun,
    Bot,
    BotMember,
    ChatSession,
    RelayServer,
    RuntimeNode,
    Task,
    User,
)
from coreman.core.logging import get_logger
from coreman.core.relay.labels import relay_label

log = get_logger(__name__)

ORIGIN = auto_switch.EVACUATE_ORIGIN
TRIGGER = auto_switch.EVACUATE_TRIGGER
Status = Literal["planned", "queued", "no_candidate", "skipped", "denied", "failed"]

IN_FLIGHT = "已有切换或工作目录操作在进行"
MOVED = "员工已不在原来的运行时上，或现在不能切换"
NO_CANDIDATE = "别的节点上没有这位员工能用、且有余量的运行时"
CROSS_ONLY = "别的节点上只有另一种 AI 的运行时可去（换过去模型会变），这次没有允许"
QUEUE_EXPIRED = "排在前面的迁出作业太久没有做完，这位员工没有迁"
DB_BUSY = "数据库繁忙，稍后再试"
# 迁出的作业没走到切换就结束了时记录里写的原因：每个作业都有一条结论，一次迁出的记录条数等于
# 排上的作业数。
CANCELLED_WHILE_QUEUED = "排队时被取消，这位员工没有迁"
REAPED = "作业中断（处理进程没了），这位员工没有迁，原绑定已保留"
# 作业载荷里记着从哪台节点迁出：同一台节点的作业按这个键排队，一个一个做。
NODE_KEY = "evacuate_node"
# 前面还有同一台节点的作业没做完时，隔这么久再看一次。排在最前面的那个开始做了这么久还没结束，
# 算卡住了，后面的不再等。
QUEUE_POLL_SECONDS = 30.0
QUEUE_MAX = timedelta(hours=6)
# 一个作业最多看这么多次（约一周）：任务的认领次数是 16 位整数，每看一次加一，等待必须有上限。
POLL_MAX = 20_000


@dataclass(frozen=True)
class Item:
    """一位员工的结论。`planned` 只在预览里出现（会换到 `candidate`），`queued` 是已经排了作业；
    `no_candidate` 没有可去的地方；`skipped` 这位员工现在不能迁（`reason`）；`denied` 候选都被
    切换的规则挡下；`failed` 数据库繁忙等，稍后重试。"""

    bot_id: uuid.UUID
    bot_key: str
    bot_name: str
    from_runtime: str
    status: Status
    reason: str | None = None
    candidate: Candidate | None = None
    target_runtime: str | None = None
    task_id: int | None = None

    def as_json(self) -> dict[str, Any]:
        chosen = self.candidate
        return {
            "bot_id": str(self.bot_id),
            "bot_key": self.bot_key,
            "bot_name": self.bot_name,
            "from_runtime": self.from_runtime,
            "status": self.status,
            "reason": self.reason,
            "target": {
                "relay_id": str(chosen.relay_id),
                "runtime": self.target_runtime,
                "provider": chosen.provider,
                "account": chosen.account,
                "tier": chosen.tier,
                "lossy": chosen.lossy,
                "capacity": chosen.capacity,
            }
            if chosen is not None
            else None,
            "task_id": self.task_id,
        }


@dataclass(frozen=True)
class Report:
    items: list[Item] = field(default_factory=list)
    # 这台节点上不随迁出移动的个人助理个数（只报个数：助理只对所有者可见）。
    assistants: int = 0
    # 已经换到别处的员工留在这台节点上的东西（只改绑定换走时留下的，见 core/bots/rebind.py）：
    # 原生记录还在这台节点上、没接过去的会话数，和还在这台节点上跑的后台任务数。节点停掉之后，
    # 前者各自的下一轮退回带对话原文续接，后者中断。都是上限：记号作废了的也数在内。
    sessions_left: int = 0
    background_left: int = 0

    def counts(self) -> dict[str, int]:
        return dict(Counter(item.status for item in self.items))

    def cross_only(self) -> int:
        """只因为没允许换到另一种 AI 而没有可去之处的员工数。"""
        return sum(1 for item in self.items if item.reason == CROSS_ONLY)


async def _targets(
    session: AsyncSession,
    bot: Bot,
    node_id: uuid.UUID,
    actor: User,
    incoming: Counter[uuid.UUID],
    cross_backend: bool,
    now: datetime,
) -> tuple[list[Candidate], bool]:
    """这位员工可以迁去的地方，按先后排好：别的节点上的实例，去掉刚失败过的；没允许换到另一种
    AI 时也去掉那些。第二项：是不是只因为没允许换到另一种 AI 才没有可去的地方。"""
    tried = await auto_switch_act.tried_targets(session, bot.id, now)
    plan = [
        c
        for c in await auto_switch.plan_switch(
            session, bot, now, setting=auto_switch.broad(bot), actor=actor, same_account=True
        )
        if c.kind == "relay"
        and c.node_id != node_id
        and (c.kind, c.relay_id, c.seat_id) not in tried
    ]
    allowed = [c for c in plan if cross_backend or not c.lossy]
    return auto_switch.spread(allowed, incoming), bool(plan) and not allowed


async def _attempt(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    actor_id: uuid.UUID,
    origin: Origin,
    candidate: Candidate,
    candidates: int,
    node_id: uuid.UUID,
    dry_run: bool,
    ip: str | None,
    now: datetime,
) -> tuple[Status, str | None, int | None]:
    """把这位员工排去 `candidate`。返回（结论，原因，作业号）。

    与自动切换排作业（`auto_switch_act._try_relay`）同一个顺序：校验（取目标节点的锁）→ 锁员工
    → 锁下复查 → 排作业。预览只做到校验为止，什么都不写。
    """
    try:
        async with factory() as session:
            target = await session.get(RelayServer, candidate.relay_id)
            bot = await session.get(Bot, bot_id, populate_existing=True)
            actor = await session.get(User, actor_id)
            if target is None or actor is None:
                return "denied", "目标运行时未注册或不可用", None
            if (
                bot is None
                or not auto_switch.plannable(bot)
                or bot.relay_server_id != origin.relay_id
            ):
                return "skipped", MOVED, None
            member_ids = set(
                await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
            )
            await validate_switch(
                session, bot=bot, target=target, model=None, actor=actor, member_ids=member_ids
            )
            if dry_run:
                return "planned", None, None
            # 与管理台发起切换同一把锁、同一组判断：同一位员工同一时刻只有一个切换作业。
            await session.refresh(bot, with_for_update=True)
            if await auto_switch_act._switch_in_flight(session, bot):
                return "skipped", IN_FLIGHT, None
            if not auto_switch.plannable(bot) or bot.relay_server_id != origin.relay_id:
                return "skipped", MOVED, None
            task = await tasks.enqueue(
                session,
                tasks.NewTask(
                    bot_id=bot.id,
                    kind="relay_switch",
                    # 切换要等员工手上这一轮结束，可能很久，不占快车道的槽位。
                    lane="normal",
                    priority=5,
                    # 任务行上不记 user_id（执行人在载荷里）：还没升级的看护进程不认识这个来源，
                    # 作业断了会把它当成一轮对话收尾；行上带着人时那条路会卡住看护进程。
                    payload={
                        "origin": ORIGIN,
                        NODE_KEY: str(node_id),
                        "user_id": str(actor.id),
                        "target_relay_server_id": str(target.id),
                        "workspace_mode": "copy",
                        "ip": ip,
                        # 与自动切换的作业同一个形状：处理器据此复查并记下结论。
                        "auto": {
                            "trigger": TRIGGER,
                            "origin": {
                                "relay_id": str(origin.relay_id),
                                "seat_id": origin.seat_id,
                                "account": origin.account,
                            },
                            "hit": False,
                            "candidate": candidate.as_json(),
                            "candidates": candidates,
                            "at": now.isoformat(),
                        },
                    },
                ),
            )
            await session.commit()
            return "queued", None, task.id if task is not None else None
    except SwitchError as exc:
        return "denied", exc.message, None
    except DBAPIError:
        log.warning("evacuate_db_error", bot_id=str(bot_id), exc_info=True)
        return "failed", DB_BUSY, None


async def _one(
    factory: async_sessionmaker[AsyncSession],
    *,
    bot_id: uuid.UUID,
    bot_key: str,
    bot_name: str,
    node_id: uuid.UUID,
    actor_id: uuid.UUID,
    incoming: Counter[uuid.UUID],
    cross_backend: bool,
    dry_run: bool,
    ip: str | None,
    now: datetime,
) -> Item | None:
    """一位员工：排出候选，按顺序试到第一个过了校验的。`bot_key` / `bot_name` 是列出员工时读到
    的，排候选时数据库出错也能报出是谁。"""
    item = partial(Item, bot_id=bot_id, bot_key=bot_key, bot_name=bot_name, from_runtime="")
    try:
        async with factory() as session:
            bot = await session.get(Bot, bot_id)
            actor = await session.get(User, actor_id)
            relay = (
                await session.get(RelayServer, bot.relay_server_id)
                if bot is not None and bot.relay_server_id
                else None
            )
            if bot is None or actor is None or relay is None or relay.runtime_node_id != node_id:
                # 列出来之后被删了，或者已经不在这台节点上：不用迁。
                return None
            node = await session.get(RuntimeNode, node_id)
            item = partial(
                Item,
                bot_id=bot.id,
                bot_key=bot.bot_key,
                bot_name=bot.name,
                from_runtime=relay_label(relay, node),
            )
            if not bot.enabled:
                return item(status="skipped", reason="员工已停用，要迁请手动切换")
            if await auto_switch_act._switch_in_flight(session, bot):
                return item(status="skipped", reason=IN_FLIGHT)
            if not auto_switch.plannable(bot):
                return item(status="skipped", reason="工作目录不是就绪状态")
            plan, cross_only = await _targets(
                session, bot, node_id, actor, incoming, cross_backend, now
            )
            origin = await auto_switch.origin_of(session, relay, None)
    except DBAPIError:
        # 与排作业时一样：这一位记成失败，接着处理下一位。
        log.warning("evacuate_db_error", bot_id=str(bot_id), exc_info=True)
        return item(status="failed", reason=DB_BUSY)
    if not plan:
        return item(status="no_candidate", reason=CROSS_ONLY if cross_only else NO_CANDIDATE)
    refused: str | None = None
    for candidate in plan:
        status, reason, task_id = await _attempt(
            factory,
            bot_id=bot_id,
            actor_id=actor_id,
            origin=origin,
            candidate=candidate,
            candidates=len(plan),
            node_id=node_id,
            dry_run=dry_run,
            ip=ip,
            now=now,
        )
        if status == "denied":
            # 这个去不了：记下原因，试下一个。
            refused = refused or reason
            continue
        if status in ("planned", "queued"):
            incoming[candidate.relay_id] += 1
            return item(
                status=status,
                candidate=candidate,
                target_runtime=f"{candidate.node_name} / {candidate.provider}",
                task_id=task_id,
            )
        return item(status=status, reason=reason)
    return item(status="denied", reason=refused)


async def evacuate(
    factory: async_sessionmaker[AsyncSession],
    *,
    node_id: uuid.UUID,
    provider: str | None,
    actor_id: uuid.UUID,
    dry_run: bool,
    cross_backend: bool = False,
    ip: str | None,
    now: datetime,
) -> Report:
    """给 `node_id` 上（`provider` 给了就只看这种 AI）的每位员工排一个换到别的节点的切换作业。

    `dry_run=True` 只算不排：返回每位员工会换到哪，什么都不写。逐个员工处理，各用各的短事务：
    一位员工出错不影响别人，也不会同时占着好几位员工的行锁。`cross_backend=True` 才会把员工换到
    另一种 AI 上（模型会变）。排上的作业由处理器一个一个做（见 `ahead`）。
    """
    async with factory() as session:
        here = select(RelayServer.id).where(RelayServer.runtime_node_id == node_id)
        relays = here
        if provider is not None:
            relays = relays.where(RelayServer.model_provider == provider)
        rows = (
            await session.execute(
                select(Bot.id, Bot.kind, Bot.bot_key, Bot.name)
                .where(Bot.relay_server_id.in_(relays))
                .order_by(Bot.name, Bot.id)
            )
        ).all()
        incoming = await auto_switch_act._incoming(session, now)
        sessions_left, background_left = await _left_behind(session, here)
    items: list[Item] = []
    for bot_id, kind, bot_key, bot_name in rows:
        if kind != "standard":
            continue
        item = await _one(
            factory,
            bot_id=bot_id,
            bot_key=bot_key,
            bot_name=bot_name,
            node_id=node_id,
            actor_id=actor_id,
            incoming=incoming,
            cross_backend=cross_backend,
            dry_run=dry_run,
            ip=ip,
            now=now,
        )
        if item is not None:
            items.append(item)
    report = Report(
        items,
        assistants=sum(1 for _, kind, _, _ in rows if kind != "standard"),
        sessions_left=sessions_left,
        background_left=background_left,
    )
    log.info("node_evacuate", node_id=str(node_id), dry_run=dry_run, counts=report.counts())
    return report


async def _left_behind(session: AsyncSession, here: Any) -> tuple[int, int]:
    """已经换到别处的员工留在这台节点（`here` 是它上面的实例）上的会话数与后台任务数。

    数的是这台节点上所有实例留下的，不论这次迁出给没给 `provider`：节点停掉时它们都受影响。"""
    names = [str(relay_id) for relay_id in await session.scalars(here)]
    if not names:
        return 0, 0
    sessions_left = await session.scalar(
        select(func.count())
        .select_from(ChatSession)
        .where(ChatSession.rebound_from["relay"].astext.in_(names))
    )
    background_left = await session.scalar(
        select(func.count())
        .select_from(BackgroundRun)
        .where(
            BackgroundRun.state == "running",
            BackgroundRun.relay_server_id.in_(here),
            BackgroundRun.bot_id.not_in(select(Bot.id).where(Bot.relay_server_id.in_(here))),
        )
    )
    return int(sessions_left or 0), int(background_left or 0)


async def queued_for(session: AsyncSession, bot_id: uuid.UUID) -> bool:
    """这位员工有没有迁出排的、还没结束的切换作业。"""
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == bot_id,
            Task.kind == "relay_switch",
            Task.status.in_(tasks.OPEN),
            Task.payload.has_key(NODE_KEY),
        )
        .limit(1)
    )
    return found is not None


def recorded(payload: dict[str, Any]) -> bool:
    """看护收走这个切换作业时要不要补记一条结论：迁出节点排的，和调度员替人排的（它们的结论
    只靠自动切换记录交代，调度员的还要回写确认卡）；节点断了排的也要，不记的话看护马上又给他
    排一个一样的。"""
    return (
        bool(payload.get(NODE_KEY))
        or payload.get("origin") == auto_switch.DISPATCHER_ORIGIN
        or (payload.get("auto") or {}).get("trigger") == auto_switch.NODE_OFFLINE_TRIGGER
    )


async def closed_early(
    session: AsyncSession,
    bot: Bot,
    payload: dict[str, Any],
    *,
    error: str,
    skipped: bool,
    now: datetime,
    started_at: datetime | None = None,
) -> None:
    """迁出的作业没走到切换就结束了（排着时被取消、被看护收走）：照样记一条结论（`skipped`
    记成跳过，否则记成失败）。耗时从作业开始做的时候（`started_at`，还没开始做的为现在）算起。
    调度员替人排的、节点断了排的作业被看护收走时同样记一条。别的切换作业不记。提交由调用方
    做。"""
    if not recorded(payload):
        return
    await auto_switch_act.relay_done(
        session,
        bot,
        payload,
        old_model=None,
        new_model=None,
        error=error,
        now=now,
        skipped=skipped,
        started_at=started_at or now,
    )


async def drop_reaped(session: AsyncSession, bot_id: uuid.UUID, payload: dict[str, Any]) -> None:
    """看护收走这个迁出作业时记的那条「作业中断」（`closed_early` 写的）：作业事后其实做完了，
    由调用方改记实际结果，这一条删掉，一次迁出的记录条数仍等于排上的作业数。看护不为它记的
    切换作业（见 `recorded`）什么都不做。提交由调用方做。"""
    if not recorded(payload):
        return
    try:
        queued_at = datetime.fromisoformat(str((payload.get("auto") or {})["at"]))
    except (KeyError, TypeError, ValueError):
        return
    newest = await session.scalar(
        select(AutoSwitchEvent.id)
        .where(
            AutoSwitchEvent.bot_id == bot_id,
            AutoSwitchEvent.outcome == "failed",
            AutoSwitchEvent.error == REAPED,
            AutoSwitchEvent.created_at >= queued_at,
        )
        .order_by(AutoSwitchEvent.id.desc())
        .limit(1)
    )
    if newest is not None:
        await session.execute(delete(AutoSwitchEvent).where(AutoSwitchEvent.id == newest))


async def ahead(session: AsyncSession, task_id: int, payload: dict[str, Any]) -> bool:
    """同一台节点迁出的作业里，有没有排在这个作业前面、还没结束的。有就先不做（一个一个做）。

    只看任务号更小的：号最小的那个永远不用等，所以不会互相等死。前面的作业结束（做完、失败、
    被取消、进程没了被看护收走）后就不再挡着。载荷里没有节点（别的版本排的）时不等。
    """
    return await _front(session, task_id, payload) is not None


async def _front(
    session: AsyncSession, task_id: int, payload: dict[str, Any]
) -> tuple[str, datetime | None] | None:
    """同一台节点迁出的作业里排在这个作业前面、还没结束的、号最小的那个（队伍的最前面）：它的
    状态和开始做的时间（还没开始的为空）。没有、或载荷里没记节点时为 None。"""
    node = payload.get(NODE_KEY)
    if not node:
        return None
    row = (
        await session.execute(
            select(Task.status, func.coalesce(Task.started_at, Task.claimed_at))
            .where(
                Task.kind == "relay_switch",
                Task.status.in_(tasks.OPEN),
                Task.id < task_id,
                Task.payload[NODE_KEY].astext == str(node),
            )
            .order_by(Task.id)
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row is not None else None


async def expired(
    session: AsyncSession,
    task_id: int,
    payload: dict[str, Any],
    now: datetime,
    *,
    attempts: int = 0,
) -> bool:
    """这个作业不再等前面的了：排在最前面的那个开始做了超过 `QUEUE_MAX` 还没结束（卡住了），
    或者这个作业已经看了 `POLL_MAX` 次。

    从最前面那个开始做的时候算起，不从这个作业排上的时候算起：队伍一直在动（前面的一个个
    做完）时，排在后面的等多久都不算过期。最前面的还没开始做（在等空闲的槽位）不算卡住。
    """
    if attempts >= POLL_MAX:
        return True
    front = await _front(session, task_id, payload)
    if front is None:
        return False
    status, started = front
    return status in tasks.ACTIVE and started is not None and now - started > QUEUE_MAX


async def recheck(
    session: AsyncSession, bot: Bot, payload: dict[str, Any], now: datetime, *, task_id: int
) -> bool:
    """迁出作业开始执行时再看一眼：排队和等上一轮的工夫情况可能变了。不该再换时抛
    `auto_switch_act.Superseded`（记成跳过）。

    与自动切换的复查不同：不看全平台档位、不看员工自己的设置，原来的账号有没有余量也不拦——
    迁出不是因为额度。员工已经停用或工作目录不是就绪状态、已经不在排作业时的那个实例上（有人
    手动换过），或目标已经不能用（离线、在下线、状态异常、账号额度用完），才不换。前面还有同一
    台节点的作业没做完（处理器只在 `expired` 时才会带着这种情况走到这里）也不换。

    返回员工此刻的账号还能不能用（余量不知道的算能用）。能用时处理器先预同步：那期间员工照常
    工作；已经用完的本来就干不了活，一开始就隔离，和额度引发的切换一样。
    """
    if await ahead(session, task_id, payload):
        raise auto_switch_act.Superseded(QUEUE_EXPIRED)
    # 排着的这段时间员工被停用了（或工作目录被别的操作占着）：不搬。
    if not auto_switch.plannable(bot):
        raise auto_switch_act.Superseded(MOVED)
    source: dict[str, Any] = (payload.get("auto") or {}).get("origin") or {}
    if bot.relay_server_id is None or str(bot.relay_server_id) != str(source.get("relay_id")):
        raise auto_switch_act.Superseded("员工已不在原来的运行时上")
    await auto_switch_act.recheck_target(session, payload, now)
    _, _, room = await auto_switch_act._current(session, bot.relay_server_id, now)
    return room.state != "exhausted"
