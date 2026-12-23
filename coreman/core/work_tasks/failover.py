"""运行节点断了，给有任务在等它的员工换一台接着做。

员工所在的节点连不上时，他手上的事停在等节点（见 wakeups.waiting_node）。节点连续断开满
`OFFLINE_AFTER`，就在这里给这位员工排一个切换作业：与额度用完时自动切换是同一种作业、同一套校验，
记录里的 `trigger` 是 `node_offline`。换好之后 wakeups 照常把那件事接着叫起来。

- 只看员工自己的自动切换设置允许换实例的（个人助理不换），全平台档位是 on 时才做。
- 只换到同一种 AI、提供他当前模型的实例。
- 原节点连不上，文件复制不过来：只换到有他现成工作目录的地方（见 bots/workspace_restore.py），先选
  共享盘上的同一份，再选整份的旧目录，最后是瘦过身的。哪儿都没有的照旧等节点恢复。没推送的改动、
  没交付的文件留在原节点上，这边没有。
- 记忆用平台存的那份：从没存过的不换；有记忆却断开前一天都没收上来过的，只换到共享盘上的同一份。
- 员工在成员自己电脑上（私有运行时）的不换：电脑合上盖子是常事。
- 不能两边同时做：节点断开约 40 秒后会自己停掉手上的对话，等满 `OFFLINE_AFTER` 时早就停了；
  Claude 的后台阶段不停，要跑到时限才自己关，他在那台上有没到时限的就先不换。
- 节点先恢复了，作业开始时会认出来、不换（`auto_switch_act.recheck`）。换走之后节点再恢复也不自动
  换回去。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bots import auto_switch, auto_switch_act, workspace_restore
from coreman.core.bots.auto_switch import Candidate
from coreman.core.chat import background_runs
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, Memory, RelayServer, RuntimeNode, WorkTask
from coreman.core.logging import failure_fields, get_logger
from coreman.core.runtime_nodes.transport import online
from coreman.core.settings_store import SettingsStore
from coreman.core.work_tasks import wakeups

log = get_logger(__name__)

# 节点重启、升级通常一两分钟就回来：断开满这么久才换。
OFFLINE_AFTER = timedelta(minutes=10)
# 隔了这么久没看过（看护重启、数据库断过）：说不清中间节点在不在，从头数。
LOOK_GAP = timedelta(minutes=5)
# 节点每小时收一次记忆：断开前这么久都没收上来过，说明一直收不上来。
MEMORY_STALE = timedelta(days=1)


@dataclass
class Watch:
    """各节点断开了多久。只在看护进程的内存里：重启、换主之后从头数，宁可晚一点换。"""

    # （节点，它最后一次心跳）→ 第一次看到它断着的时间：中间只要又连上过就从头数。
    since: dict[tuple[uuid.UUID, datetime | None], datetime] = field(default_factory=dict)
    looked_at: datetime | None = None

    def gone(self, nodes: Sequence[RuntimeNode], now: datetime) -> set[uuid.UUID]:
        """断开满 `OFFLINE_AFTER` 的节点。一台都不在线多半是平台自己的问题，不算它们断了。"""
        gap = self.looked_at is not None and now - self.looked_at > LOOK_GAP
        self.looked_at = now
        if gap or not any(online(node) for node in nodes):
            self.since = {}
            return set()
        self.since = {
            (node.id, node.heartbeat_at): self.since.get((node.id, node.heartbeat_at), now)
            for node in nodes
            if not online(node)
        }
        return {node for (node, _), at in self.since.items() if now - at >= OFFLINE_AFTER}


async def _waiting(session: AsyncSession, gone: set[uuid.UUID]) -> list[uuid.UUID]:
    """在这些节点上、有任务停下来等节点的员工。"""
    return list(
        await session.scalars(
            select(Bot.id)
            .join(RelayServer, RelayServer.id == Bot.relay_server_id)
            .where(
                RelayServer.runtime_node_id.in_(gone),
                RelayServer.visibility != "private",
                select(WorkTask.id)
                .where(
                    WorkTask.assignee_bot_id == Bot.id,
                    WorkTask.status == "waiting",
                    WorkTask.waiting_on["kind"].astext == wakeups.RETRY,
                    WorkTask.waiting_on["reason"].astext == wakeups.OFFLINE,
                )
                .exists(),
            )
            .order_by(Bot.name, Bot.id)
        )
    )


async def _remembered(session: AsyncSession, bot: Bot, node: RuntimeNode) -> bool:
    """平台存的记忆能不能当他现在的记忆用：节点断开前一天内收过，或者他本来就没有记忆。"""
    if (
        node.heartbeat_at is not None
        and bot.memory_snapshot_at is not None
        and node.heartbeat_at - bot.memory_snapshot_at <= MEMORY_STALE
    ):
        return True
    has = exists().where(Memory.bot_id == bot.id, Memory.deleted_at.is_(None))
    return not await session.scalar(select(has))


async def _plan(
    session: AsyncSession, bot: Bot, node: RuntimeNode, now: datetime
) -> list[Candidate]:
    """可以换去的实例：都有他现成的工作目录，按目录好坏排，同样好的按自动切换的顺序。
    `node` 是他现在所在的（断了的）节点。"""
    remembered = await _remembered(session, bot, node)
    tried = await auto_switch_act.tried_targets(session, bot.id, now)
    plan = [
        c
        for c in await auto_switch.plan_switch(
            session, bot, now, setting="same_model", same_account=True, copying=False
        )
        if (c.kind, c.relay_id, c.seat_id) not in tried
    ]
    ranked: list[tuple[int, Candidate]] = []
    for candidate in auto_switch.spread(plan, await auto_switch_act._incoming(session, now)):
        target = await session.get(RelayServer, candidate.relay_id)
        place = await workspace_restore.find(session, bot, target) if target else None
        if place is not None and (place.live or remembered):
            ranked.append((0 if place.live else 1 if place.full else 2, candidate))
    return [c for _, c in sorted(ranked, key=lambda item: item[0])]


async def _move(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    bot_id: uuid.UUID,
    now: datetime,
) -> bool:
    """给这位员工排一个切换作业，返回排上了没有。换不成的记在自动切换记录里，过半小时再试它。"""
    async with factory() as session:
        bot = await session.get(Bot, bot_id)
        relay = await session.get(RelayServer, bot.relay_server_id) if bot else None
        if (
            bot is None
            or relay is None
            or auto_switch.setting_of(bot) not in ("on", "same_model")
            or bot.memory_snapshot_at is None
            or await auto_switch_act._switch_in_flight(session, bot)
        ):
            return False
        node = await session.get(RuntimeNode, relay.runtime_node_id)
        if node is None or await background_runs.may_outlive(session, bot.id, node, now):
            return False
        origin = await auto_switch.origin_of(session, relay, None)
        plan = await _plan(session, bot, node, now)
    for candidate in plan:
        result = await auto_switch_act._try_relay(
            factory,
            store,
            cipher,
            bot_id=bot_id,
            trigger=auto_switch.NODE_OFFLINE_TRIGGER,
            origin=origin,
            candidate=candidate,
            plan=plan,
            hit=False,
            now=now,
            # 不是额度的事：余量不知道的也去，不先读一次。
            probed=True,
            workspace_mode="existing",
        )
        if result != "failed":
            return result == "queued"
    return False


async def tick(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    cipher: Cipher | None,
    watch: Watch,
    now: datetime,
) -> int:
    """看一遍断着的节点，返回这次给几位员工排了切换作业。"""
    if await auto_switch.mode(store) != "on":
        return 0
    async with factory() as session:
        # 停用的、正在下线的是管理员自己在处理，不算断了。
        nodes = await session.scalars(
            select(RuntimeNode).where(
                RuntimeNode.is_active.is_(True), RuntimeNode.draining.is_(False)
            )
        )
        gone = watch.gone(nodes.all(), now)
        bot_ids = await _waiting(session, gone) if gone else []
    moved = 0
    for bot_id in bot_ids:
        try:
            moved += await _move(factory, store, cipher, bot_id, now)
        except Exception as exc:  # noqa: BLE001 一位员工出错不影响别人
            log.warning("work_task_failover_failed", bot_id=str(bot_id), **failure_fields(exc))
    return moved
