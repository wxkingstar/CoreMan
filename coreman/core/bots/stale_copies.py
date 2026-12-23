"""员工换到别的节点之后留在原节点上的旧副本：登记、到期瘦身、到期删除。

旧副本原样留着是为了换回来时当增量同步的基准，但没人清就一直占着盘、一个员工换几次就留几份。

- 登记：「复制当前文件」换走成功时（`switch_relay`），内容都已经到了新目录，旧目录记成一条
  `full`。「使用已有目录」换走的不登记——那时没有复制，旧目录里可能有别处没有的内容。员工再回到
  这份目录时登记作废（`arrived`）；还在换过来的路上时只锁着（`hold`），没换成登记还在。
- 原节点断着、换到别处接着做的（见 work_tasks/failover.py）也没有复制，没推送的改动可能只在原
  目录里：记成 `found`、原因 `LEFT_OFFLINE`，管理员确认之前不清理，也不许把文件复制回去盖掉它
  （`left_behind`）。
- 瘦身：离开 `SLIM_AFTER` 之后，节点只留 `.git`、被 Git 跟踪的文件、凭据文件和所有权标记
  （见 runtime_daemon/retire.py），记成 `slim`；换回来时照样能当基准。
- 删除：离开 `REMOVE_AFTER` 之后整个删掉，登记跟着删。
- 节点自己报上来的（`found`，平台没有它的换走记录，如功能上线之前留下的）只列出来，管理员确认
  之后才按上面的期限处理。几个节点挂同一块共享盘时，一台会把员工在另一台上正用着的目录报上来：
  员工现在在别的节点上的，先现场探测一次（同下面的随机名文件），是同一份的标成 `SHARED`、不列给
  管理员，每 `FOUND_RECHECK` 再探一次（员工可能又换走了）。

动手之前每次都现查：这份目录与同一节点上任何员工的目录（当前的、正在换过去的）都不重叠
（相同、一个在另一个里面都算）、员工不在迁移中、与员工当前目录不是同一份（在员工当前目录里放
一个随机名文件、到旧副本里找，共享盘或路径写法不同的同一个目录都认得出；探测不了就不动）。
节点那边再核对目录本身（见 runtime_daemon/workspace.py 的 Workspace.retire）：所有权标记、是不是
平台自己建的目录、登记之后有没有再被用过、里面有没有别的工作目录。节点答「来历不明」「之后又
用过」的改成 `found`，等管理员确认。

与换机并发：处理一条登记时一直锁着这一行；任何员工要用一份目录都先经 `reserve_workspace`，那里
要等这把行锁，换成的那一次把与它重叠的登记删掉（`void`）。所以要么清理先做完、换机看到的是清理
之后的目录，要么清理看到员工正在换（`_moving`）或登记已经没了，不再动它。
全平台开关 `workspace_copy_cleanup` 设为 `off` 时只登记、不动手。
"""

from __future__ import annotations

import asyncio
import posixpath
import time
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting, WorkspaceCopy
from coreman.core.errors import ApiError
from coreman.core.logging import failure_fields, get_logger
from coreman.core.relay import node_links
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.relay.labels import relay_label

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
# 节点答这些原因时不再自动处理，改成 `found` 等管理员确认。
HELD = frozenset({"unverified", "used_since"})
# 节点报上来的 `found` 探测出是员工正用着的那份（共享盘）：记在 error_code 里，不列给管理员。
SHARED = "shared_with_current"
# 换走时原节点断着，目录里的内容没带过去，没推送的改动可能只在那里：记在 error_code 里。
LEFT_OFFLINE = "left_offline"
FOUND_RECHECK = timedelta(days=1)
# 换机要用的目录上正有一条登记在清理：等这么久，等不到就让换机稍后再试。
VOID_WAIT = "15s"
LOCK_NOT_AVAILABLE = "55P03"


def overlaps(one: str, other: str) -> bool:
    """两个路径是同一个目录，或一个在另一个里面。不分大小写（节点的文件系统可能不区分），
    宁可多认。"""
    a, b = (posixpath.normpath(item).casefold().rstrip("/") for item in (one, other))
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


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
    held: str | None = None,
) -> None:
    """登记一份旧副本；同一节点同一路径只有一条，重新登记从头计时。`held` 是先不处理、等管理员
    确认的原因。调用方提交。"""
    left = left_at or now
    values: dict[str, Any] = {
        "bot_id": bot_id,
        "stage": "found" if held else "full",
        "source": source,
        "left_at": left,
        "attempts": 0,
        "next_attempt_at": None if held else max(now, left + SLIM_AFTER),
        "error_code": held,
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


async def hold(
    session: AsyncSession, relay_ids: list[uuid.UUID], working_dir: str
) -> list[uuid.UUID]:
    """有员工要用这份目录（或与它重叠的目录）：锁住这台节点上与它重叠的登记，直到事务结束。
    返回锁住的。

    正在清理的那一条锁着行：等它做完；等不到（`VOID_WAIT`）报 409，让调用方稍后再试。"""
    rows = await session.execute(
        select(WorkspaceCopy.id, WorkspaceCopy.working_dir).where(
            WorkspaceCopy.relay_server_id.in_(relay_ids)
        )
    )
    found = [row_id for row_id, path in rows if overlaps(path, working_dir)]
    if not found:
        return []
    try:
        async with session.begin_nested():
            await session.execute(text(f"SET LOCAL lock_timeout = '{VOID_WAIT}'"))
            await session.execute(
                select(WorkspaceCopy.id).where(WorkspaceCopy.id.in_(found)).with_for_update()
            )
            await session.execute(text("SET LOCAL lock_timeout TO DEFAULT"))
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != LOCK_NOT_AVAILABLE:
            raise
        raise ApiError(409, 409, "这个目录里的旧副本正在清理，请稍后再试") from exc
    return found


async def void(session: AsyncSession, relay_ids: list[uuid.UUID], working_dir: str) -> None:
    """有员工用上了这份目录（或与它重叠的目录）：这台节点上与它重叠的登记作废。调用方提交。"""
    found = await hold(session, relay_ids, working_dir)
    await session.execute(delete(WorkspaceCopy).where(WorkspaceCopy.id.in_(found)))


async def arrived(
    session: AsyncSession, *, bot_id: uuid.UUID, relay: RelayServer, working_dir: str
) -> None:
    """员工换到了这份目录：它不再是旧副本，登记作废。调用方提交。"""
    await void(session, await node_relays(session, relay), working_dir)
    # 断线时留在共用盘上的那一份，从另一台节点回到它也算回来了。
    if relay.runtime_node_id is not None:
        nodes = await node_links.shared_with(session, relay.runtime_node_id)
        left = await session.execute(
            select(WorkspaceCopy.id, WorkspaceCopy.working_dir)
            .join(RelayServer, RelayServer.id == WorkspaceCopy.relay_server_id)
            .where(
                WorkspaceCopy.bot_id == bot_id,
                WorkspaceCopy.error_code == LEFT_OFFLINE,
                RelayServer.runtime_node_id.in_(nodes),
            )
        )
        back = [row_id for row_id, path in left if overlaps(path, working_dir)]
        await session.execute(delete(WorkspaceCopy).where(WorkspaceCopy.id.in_(back)))
    # 节点报上来的那些是不是他正在用的同一份，之前探的不作数了，重新探。
    await session.execute(
        update(WorkspaceCopy)
        .where(
            WorkspaceCopy.bot_id == bot_id,
            WorkspaceCopy.stage == "found",
            WorkspaceCopy.source == "node",
        )
        .values(error_code=None, next_attempt_at=None)
    )


async def left_behind(session: AsyncSession, bot_id: uuid.UUID) -> set[uuid.UUID]:
    """不能把这位员工的文件复制过去的节点：断线换走时留在上面的那份还没人确认过，复制会盖掉它。
    和它们共用盘的节点也算。"""
    nodes = {
        node
        for node in await session.scalars(
            select(RelayServer.runtime_node_id)
            .join(WorkspaceCopy, WorkspaceCopy.relay_server_id == RelayServer.id)
            .where(WorkspaceCopy.bot_id == bot_id, WorkspaceCopy.error_code == LEFT_OFFLINE)
        )
        if node is not None
    }
    for node in list(nodes):
        nodes |= await node_links.shared_with(session, node)
    return nodes


async def occupied(session: AsyncSession, relay: RelayServer, working_dir: str) -> bool:
    """这份目录与同一节点上某个员工的目录重叠：当前的工作目录，或正在换过去的目标目录。"""
    peers = await node_relays(session, relay)
    rows = await session.execute(
        select(
            Bot.relay_server_id,
            Bot.working_dir,
            Bot.workspace_target_relay_id,
            Bot.workspace_target_dir,
        ).where(or_(Bot.relay_server_id.in_(peers), Bot.workspace_target_relay_id.in_(peers)))
    )
    for current, directory, target, target_dir in rows:
        if current in peers and directory and overlaps(directory, working_dir):
            return True
        if target in peers and target_dir and overlaps(target_dir, working_dir):
            return True
    return False


def _moving(bot: Bot) -> bool:
    """员工正在迁移或预同步：等它做完再说。"""
    from coreman.core.bots import workspace_delta

    return bot.workspace_state in MOVING or workspace_delta.presync_in_flight(bot)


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
    if _moving(bot):
        # 可能正要回到这份目录：没换成的话登记还要用。
        row.next_attempt_at = now + BUSY_DELAY
        return "waiting"
    if await occupied(session, relay, row.working_dir):
        await session.delete(row)
        return "dropped"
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
            result = await call_agent(
                relay,
                cipher,
                "workspace-retire",
                {
                    **where,
                    "stage": stage,
                    "left_at": row.left_at.timestamp(),
                    # 管理员确认过的：节点不再要求目录是平台自己建的。
                    "confirmed": row.source == "manual",
                },
            )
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
    if reason in HELD:
        # 不是平台自己建的目录（接管来的、升级前建的），或登记之后又被用过：留给管理员确认。
        log.info("workspace_copy_held", copy=str(row.id), reason=reason)
        row.stage, row.attempts, row.error_code = "found", 0, reason
        if reason == "used_since":
            # 登记的离开时间不作数了；确认时从确认那一刻算。
            row.left_at = None
        return "held"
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
        log.warning("workspace_copy_postpone_failed", **failure_fields(exc))


async def _check_found(
    session: AsyncSession, cipher: Cipher, row: WorkspaceCopy, now: datetime
) -> str:
    """节点报上来的 `found`：员工现在在别的节点上时，探测这份是不是共享盘上员工正用着的那份。"""
    relay = await session.get(RelayServer, row.relay_server_id)
    bot = await session.get(Bot, row.bot_id)
    current = (
        await session.get(RelayServer, bot.relay_server_id) if bot and bot.relay_server_id else None
    )
    row.next_attempt_at = now + FOUND_RECHECK
    if relay is None or bot is None or current is None or _moving(bot):
        # 没探成，不能当成「不是同一份」（workspace_restore.find 看 attempts）。
        row.attempts += 1
        row.next_attempt_at = now + _backoff(row.attempts)
        return "retry"
    if current.id in await node_relays(session, relay):
        # 同一节点上的重叠由 report_found 的 occupied 管，这里不用探。
        row.error_code = None
        return "checked"
    try:
        async with asyncio.timeout(NODE_SECONDS):
            same = await _same_directory(bot, current, relay, row.working_dir, cipher)
    except (AgentError, ApiError, TimeoutError):
        row.attempts += 1
        row.next_attempt_at = now + _backoff(row.attempts)
        return "retry"
    row.attempts, row.error_code = 0, SHARED if same else None
    return "checked"


async def tick(
    factory: async_sessionmaker[AsyncSession], cipher: Cipher, now: datetime
) -> dict[str, int]:
    """处理到期的几条、探测几条节点报上来的 `found`；每条一个事务、互不影响；一轮的总时长以
    `TICK_SECONDS` 为限。"""
    counts = {"slimmed": 0, "removed": 0, "retry": 0, "checked": 0}
    started = _clock()
    due_now = (WorkspaceCopy.stage != "found", WorkspaceCopy.next_attempt_at <= now)
    check_now = (
        WorkspaceCopy.stage == "found",
        WorkspaceCopy.source == "node",
        or_(WorkspaceCopy.next_attempt_at.is_(None), WorkspaceCopy.next_attempt_at <= now),
    )
    async with factory() as session:
        if not await enabled(session):
            return counts
        due = [
            (row_id, False)
            for row_id in await session.scalars(
                select(WorkspaceCopy.id)
                .where(*due_now)
                .order_by(WorkspaceCopy.next_attempt_at)
                .limit(BATCH)
            )
        ] + [
            (row_id, True)
            for row_id in await session.scalars(
                select(WorkspaceCopy.id)
                .where(*check_now)
                .order_by(WorkspaceCopy.next_attempt_at.nulls_first())
                .limit(BATCH)
            )
        ]
    for row_id, found in due:
        if _clock() - started >= TICK_SECONDS:
            break
        try:
            async with factory() as session:
                row = await session.scalar(
                    select(WorkspaceCopy)
                    .where(WorkspaceCopy.id == row_id, *(check_now if found else due_now))
                    .with_for_update(skip_locked=True)
                )
                if row is None:
                    continue
                if found:
                    outcome = await _check_found(session, cipher, row, now)
                else:
                    outcome = await _one(session, cipher, row, now)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 一条出错不挡后面的
            log.warning("workspace_copy_failed", **failure_fields(exc))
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
    不在了的 `found` 删掉（目录没了，或又有员工用上了）。员工正在迁移的不删：可能正要回到这份
    目录，没换成还要用；断线时留下的（`LEFT_OFFLINE`）也不因为节点没报就删：节点刚恢复时还
    当它是员工在用的。调用方提交。

    同一节点的几个实例各报各的，报的是同一批目录：按节点排队，后来的看得到先来的登记；排队之前
    已经重复登记的 `found` 在这里并成一条。
    """
    peers = await node_relays(session, relay)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"workspace-copies:{relay.runtime_node_id or relay.id}"},
    )
    rows: dict[str, WorkspaceCopy] = {}
    for entry in await session.scalars(
        select(WorkspaceCopy)
        .where(WorkspaceCopy.relay_server_id.in_(peers))
        .order_by(WorkspaceCopy.created_at, WorkspaceCopy.id)
    ):
        kept = rows.get(entry.working_dir)
        if kept is None:
            rows[entry.working_dir] = entry
        elif entry.stage == "found":
            await session.delete(entry)
        elif kept.stage == "found":
            await session.delete(kept)
            rows[entry.working_dir] = entry
    moving = {
        bot.id
        for bot in await session.scalars(
            select(Bot).where(Bot.id.in_({row.bot_id for row in rows.values()}))
        )
        if _moving(bot)
    }
    seen: set[str] = set()
    for item in items:
        directory, size = item["working_dir"], item.get("bytes")
        seen.add(directory)
        row = rows.get(directory)
        in_use = await occupied(session, relay, directory)
        if row is not None:
            if in_use and row.stage == "found" and row.bot_id not in moving:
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
        if (
            row.stage == "found"
            and row.relay_server_id == relay.id
            and directory not in seen
            and row.error_code != LEFT_OFFLINE
            and row.bot_id not in moving
        ):
            await session.delete(row)


async def listing(session: AsyncSession, bot_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """登记着的旧副本（给管理接口）；`bot_id` 给了就只列这位员工的。"""
    stmt = (
        select(WorkspaceCopy, Bot.bot_key, Bot.name, RelayServer, RuntimeNode)
        .join(Bot, Bot.id == WorkspaceCopy.bot_id)
        .join(RelayServer, RelayServer.id == WorkspaceCopy.relay_server_id)
        .outerjoin(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .order_by(WorkspaceCopy.size_bytes.desc().nulls_last(), WorkspaceCopy.created_at)
    )
    if bot_id is not None:
        stmt = stmt.where(WorkspaceCopy.bot_id == bot_id)
    # 探测出就是员工正用着的那份（共享盘）的不列。
    stmt = stmt.where(
        or_(WorkspaceCopy.stage != "found", WorkspaceCopy.error_code.is_distinct_from(SHARED))
    )
    return [
        {
            "id": str(row.id),
            "bot_id": str(row.bot_id),
            "bot_key": key,
            "bot_name": name,
            "relay_server_id": str(row.relay_server_id),
            "relay_name": relay_label(relay, node),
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
        for row, key, name, relay, node in await session.execute(stmt)
    ]


def confirm(row: WorkspaceCopy, *, left_at: datetime, now: datetime) -> None:
    """管理员确认一条 `found`（或改已登记的离开时间）：从 `left_at` 起按期限处理。调用方提交。

    确认过的记成 `manual`：节点不再要求目录是平台自己建的（见 Workspace.retire）。"""
    row.stage = "full" if row.stage == "found" else row.stage
    row.source = "manual"
    row.left_at = left_at
    row.attempts, row.error_code = 0, None
    after = REMOVE_AFTER if row.stage == "slim" else SLIM_AFTER
    row.next_attempt_at = max(now, left_at + after)
