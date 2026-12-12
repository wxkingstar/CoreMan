"""员工换到别的节点之后留在原节点上的旧副本：登记、到期瘦身、到期删除。

旧副本原样留着是为了换回来时当增量同步的基准，但没人清就一直占着盘、一个员工换几次就留几份。

- 登记：「复制当前文件」换走成功时（`switch_relay`），内容都已经到了新目录，旧目录记成一条
  `full`。「使用已有目录」换走的不登记——那时没有复制，旧目录里可能有别处没有的内容。员工再回到
  这份目录时登记作废（`arrived`）。
- 瘦身：离开 `SLIM_AFTER` 之后，节点只留 `.git`、被 Git 跟踪的文件、凭据文件和所有权标记
  （见 runtime_daemon/retire.py），记成 `slim`；换回来时照样能当基准。
- 删除：离开 `REMOVE_AFTER` 之后整个删掉，登记跟着删。
- 节点自己报上来的（`found`，平台没有它的换走记录，如功能上线之前留下的）只列出来，管理员确认
  之后才按上面的期限处理。

动手之前每次都现查：这份目录现在没有员工在用（同一节点同一路径）、员工不在迁移中、与员工当前
目录不是同一份（在员工当前目录里放一个随机名文件、到旧副本里找，共享盘或路径写法不同的同一个
目录都认得出；探测不了就不动）。节点那边再核对目录里的所有权标记。
全平台开关 `workspace_copy_cleanup` 设为 `off` 时只登记、不动手。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, Setting, WorkspaceCopy
from coreman.core.errors import ApiError
from coreman.core.logging import get_logger
from coreman.core.relay.agent_client import AgentError, call_agent

log = get_logger(__name__)
SETTING_KEY = "workspace_copy_cleanup"
SLIM_AFTER = timedelta(days=7)
REMOVE_AFTER = timedelta(days=30)
# 节点 ping 里的能力位：报了才发 workspace-retire。
PING_CAPABILITY = "workspace_retire"
BATCH = 5
# 一条最多等节点这么久：瘦身要先列出要留的内容，大目录可能要一两分钟。
NODE_SECONDS = 600
TICK_SECONDS = 900
_clock = time.monotonic
BUSY_DELAY = timedelta(hours=1)
BACKOFF_MAX = timedelta(hours=24)
MOVING = frozenset({"migrating", "initializing", "busy"})


async def enabled(session: AsyncSession) -> bool:
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is None or row.value != "off"


async def node_relays(session: AsyncSession, relay: RelayServer) -> list[uuid.UUID]:
    """与这个实例在同一台节点上的全部实例（同一个文件系统，路径相同就是同一份目录）。"""
    if relay.runtime_node_id is None:
        return [relay.id]
    return list(
        await session.scalars(
            select(RelayServer.id).where(RelayServer.runtime_node_id == relay.runtime_node_id)
        )
    )


async def register(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    relay: RelayServer,
    working_dir: str,
    now: datetime,
    source: str = "switch",
    left_at: datetime | None = None,
) -> None:
    """登记一份旧副本；同一节点同一路径只有一条，重新登记从头计时。调用方提交。"""
    left = left_at or now
    values: dict[str, Any] = {
        "bot_id": bot_id,
        "stage": "full",
        "source": source,
        "left_at": left,
        "attempts": 0,
        "next_attempt_at": max(now, left + SLIM_AFTER),
        "error_code": None,
    }
    peers = [item for item in await node_relays(session, relay) if item != relay.id]
    if peers:
        await session.execute(
            delete(WorkspaceCopy).where(
                WorkspaceCopy.relay_server_id.in_(peers), WorkspaceCopy.working_dir == working_dir
            )
        )
    await session.execute(
        insert(WorkspaceCopy)
        .values(id=uuid.uuid4(), relay_server_id=relay.id, working_dir=working_dir, **values)
        .on_conflict_do_update(constraint="uq_workspace_copies_path", set_=values)
    )


async def arrived(session: AsyncSession, *, relay: RelayServer, working_dir: str) -> None:
    """员工换到了这份目录：它不再是旧副本，登记作废。调用方提交。"""
    await session.execute(
        delete(WorkspaceCopy).where(
            WorkspaceCopy.relay_server_id.in_(await node_relays(session, relay)),
            WorkspaceCopy.working_dir == working_dir,
        )
    )


async def occupied(session: AsyncSession, relay: RelayServer, working_dir: str) -> bool:
    """这份目录现在是某个员工的工作目录（同一节点同一路径）。"""
    found = await session.scalar(
        select(Bot.id)
        .where(
            Bot.working_dir == working_dir,
            Bot.relay_server_id.in_(await node_relays(session, relay)),
        )
        .limit(1)
    )
    return found is not None


async def _moving(session: AsyncSession, bot: Bot, relay: RelayServer, working_dir: str) -> bool:
    """员工正在迁移或预同步，或者有员工正往这份目录里换：等它做完再说。"""
    from coreman.core.bots import workspace_delta

    if bot.workspace_state in MOVING or workspace_delta.presync_in_flight(bot):
        return True
    found = await session.scalar(
        select(Bot.id)
        .where(
            Bot.workspace_target_dir == working_dir,
            Bot.workspace_target_relay_id.in_(await node_relays(session, relay)),
        )
        .limit(1)
    )
    return found is not None


def _backoff(attempts: int) -> timedelta:
    return min(BACKOFF_MAX, timedelta(minutes=30 * 2 ** min(attempts, 8)))


def _retry(row: WorkspaceCopy, code: str, now: datetime) -> str:
    row.attempts += 1
    row.error_code = code
    row.next_attempt_at = now + _backoff(row.attempts)
    return "retry"


async def _same_directory(
    bot: Bot, current: RelayServer, relay: RelayServer, working_dir: str, cipher: Cipher
) -> bool:
    """旧副本与员工当前目录是不是共享盘上的同一份（现场探测，见 shared_directory）。"""
    from coreman.core.bots.workspace_transfer import shared_directory

    return await shared_directory(bot, current, relay, working_dir, cipher)


async def _one(session: AsyncSession, cipher: Cipher, row: WorkspaceCopy, now: datetime) -> str:
    relay = await session.get(RelayServer, row.relay_server_id)
    bot = await session.get(Bot, row.bot_id)
    if relay is None or bot is None or row.left_at is None:
        await session.delete(row)
        return "dropped"
    if await occupied(session, relay, row.working_dir):
        await session.delete(row)
        return "dropped"
    if await _moving(session, bot, relay, row.working_dir):
        row.next_attempt_at = now + BUSY_DELAY
        return "waiting"
    stage = "remove" if row.left_at + REMOVE_AFTER <= now else "slim"
    if stage == "slim" and row.stage == "slim":
        row.next_attempt_at = row.left_at + REMOVE_AFTER
        return "waiting"
    current = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if current is None:
        # 员工现在没绑在任何实例上：说不清它的内容在哪一份里，不动。
        return _retry(row, "bot_unbound", now)
    try:
        async with asyncio.timeout(NODE_SECONDS):
            if (await call_agent(relay, cipher, "ping")).get(PING_CAPABILITY) != 1:
                return _retry(row, "node_outdated", now)
            where = {"working_dir": row.working_dir, "bot_id": str(row.bot_id)}
            info = await call_agent(relay, cipher, "workspace-info", where)
            if info.get("exists") is True and info.get("owned") is not True:
                # 目录里的标记不是这位员工的（或没有标记）：不归我们动，登记作废。
                log.warning("workspace_copy_not_owned", copy=str(row.id))
                await session.delete(row)
                return "dropped"
            if info.get("exists") is True and await _same_directory(
                bot, current, relay, row.working_dir, cipher
            ):
                # 就是员工正用着的那份：共享盘上的同一份目录，或同一台节点上路径写法不同
                # （链接、大小写）的同一个目录。
                await session.delete(row)
                return "dropped"
            result = await call_agent(relay, cipher, "workspace-retire", {**where, "stage": stage})
    except (AgentError, ApiError, TimeoutError) as exc:
        return _retry(row, getattr(exc, "code", None) or type(exc).__name__, now)
    if not isinstance(result, dict) or not isinstance(result.get("done"), bool):
        return _retry(row, "bad_node_answer", now)
    if result["done"]:
        if stage == "remove" or result.get("existed") is False:
            log.info("workspace_copy_removed", copy=str(row.id), bot=str(row.bot_id))
            await session.delete(row)
            return "removed"
        log.info("workspace_copy_slimmed", copy=str(row.id), bot=str(row.bot_id))
        row.stage, row.attempts, row.error_code = "slim", 0, None
        row.next_attempt_at = row.left_at + REMOVE_AFTER
        return "slimmed"
    reason = result.get("reason")
    if reason == "not_owned":
        log.warning("workspace_copy_not_owned", copy=str(row.id))
        await session.delete(row)
        return "dropped"
    return _retry(row, reason if isinstance(reason, str) and reason else "bad_node_answer", now)


async def _postpone(
    factory: async_sessionmaker[AsyncSession], row_id: uuid.UUID, now: datetime
) -> None:
    try:
        async with factory() as session:
            await session.execute(
                update(WorkspaceCopy)
                .where(WorkspaceCopy.id == row_id)
                .values(
                    attempts=WorkspaceCopy.attempts + 1,
                    next_attempt_at=now + BACKOFF_MAX,
                    error_code="unexpected",
                )
            )
            await session.commit()
    except Exception as exc:  # noqa: BLE001 推迟不了就下一轮再说
        log.warning("workspace_copy_postpone_failed", error=type(exc).__name__)


async def tick(
    factory: async_sessionmaker[AsyncSession], cipher: Cipher, now: datetime
) -> dict[str, int]:
    """处理到期的几条；每条一个事务、互不影响；一轮的总时长以 `TICK_SECONDS` 为限。"""
    counts = {"slimmed": 0, "removed": 0, "retry": 0}
    started = _clock()
    async with factory() as session:
        if not await enabled(session):
            return counts
        due = list(
            await session.scalars(
                select(WorkspaceCopy.id)
                .where(WorkspaceCopy.stage != "found", WorkspaceCopy.next_attempt_at <= now)
                .order_by(WorkspaceCopy.next_attempt_at)
                .limit(BATCH)
            )
        )
    for row_id in due:
        if _clock() - started >= TICK_SECONDS:
            break
        try:
            async with factory() as session:
                row = await session.scalar(
                    select(WorkspaceCopy)
                    .where(
                        WorkspaceCopy.id == row_id,
                        WorkspaceCopy.stage != "found",
                        WorkspaceCopy.next_attempt_at <= now,
                    )
                    .with_for_update(skip_locked=True)
                )
                if row is None:
                    continue
                outcome = await _one(session, cipher, row, now)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 一条出错不挡后面的
            log.warning("workspace_copy_failed", error=type(exc).__name__)
            await _postpone(factory, row_id, now)
            continue
        if outcome in counts:
            counts[outcome] += 1
    return counts


async def report_found(
    session: AsyncSession, relay: RelayServer, items: list[dict[str, Any]]
) -> None:
    """节点报上来的、带员工标记却不在本实例分配里的目录。

    已经登记的更新占用；没登记、现在也没有员工在用的记成 `found` 等管理员确认。上次报过、这次
    不在了的 `found` 删掉（目录没了，或又有员工用上了）。调用方提交。
    """
    peers = await node_relays(session, relay)
    rows = {
        row.working_dir: row
        for row in await session.scalars(
            select(WorkspaceCopy).where(WorkspaceCopy.relay_server_id.in_(peers))
        )
    }
    seen: set[str] = set()
    for item in items:
        directory, size = item["working_dir"], item.get("bytes")
        seen.add(directory)
        row = rows.get(directory)
        in_use = await occupied(session, relay, directory)
        if row is not None:
            if in_use and row.stage == "found":
                await session.delete(row)
            elif size is not None:
                row.size_bytes = size
            continue
        bot_id = item.get("bot_id")
        if bot_id is None or in_use:
            continue
        if await session.scalar(select(Bot.id).where(Bot.id == bot_id)) is None:
            continue
        session.add(
            WorkspaceCopy(
                bot_id=bot_id,
                relay_server_id=relay.id,
                working_dir=directory,
                stage="found",
                source="node",
                size_bytes=size,
            )
        )
    for directory, row in rows.items():
        if row.stage == "found" and row.relay_server_id == relay.id and directory not in seen:
            await session.delete(row)


async def listing(session: AsyncSession, bot_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """登记着的旧副本（给管理接口）；`bot_id` 给了就只列这位员工的。"""
    stmt = (
        select(WorkspaceCopy, Bot.bot_key, Bot.name, RelayServer.name)
        .join(Bot, Bot.id == WorkspaceCopy.bot_id)
        .join(RelayServer, RelayServer.id == WorkspaceCopy.relay_server_id)
        .order_by(WorkspaceCopy.size_bytes.desc().nulls_last(), WorkspaceCopy.created_at)
    )
    if bot_id is not None:
        stmt = stmt.where(WorkspaceCopy.bot_id == bot_id)
    return [
        {
            "id": str(row.id),
            "bot_id": str(row.bot_id),
            "bot_key": key,
            "bot_name": name,
            "relay_server_id": str(row.relay_server_id),
            "relay_name": relay_name,
            "working_dir": row.working_dir,
            "stage": row.stage,
            "source": row.source,
            "left_at": row.left_at,
            "size_bytes": row.size_bytes,
            # 下一步是什么、最早什么时候做；found 的要先确认。
            "next_step": None
            if row.stage == "found"
            else ("remove" if row.stage == "slim" else "slim"),
            "next_at": row.next_attempt_at,
            "error_code": row.error_code,
        }
        for row, key, name, relay_name in await session.execute(stmt)
    ]


def confirm(row: WorkspaceCopy, *, left_at: datetime, now: datetime) -> None:
    """管理员确认一条 `found`（或改已登记的离开时间）：从 `left_at` 起按期限处理。调用方提交。"""
    row.stage = "full" if row.stage == "found" else row.stage
    row.left_at = left_at
    row.attempts, row.error_code = 0, None
    after = REMOVE_AFTER if row.stage == "slim" else SLIM_AFTER
    row.next_attempt_at = max(now, left_at + after)
