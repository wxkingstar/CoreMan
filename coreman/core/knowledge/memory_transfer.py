"""换机快照与部署分离：调用方可在搬运文件之前持久化已回收记忆。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus.tasks import ACTIVE, OPEN
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    Memory,
    RelayServer,
    Task,
    User,
    UserIdentity,
)
from coreman.core.errors import ApiError
from coreman.core.knowledge.memory import MAX_BATCH_BYTES, MAX_FILES, MemoryInput, collect
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.timeutils import utcnow

_TASK_LABELS = {"chat": "对话", "cron_run": "定时任务", "skill_install": "技能安装"}


def _install_open(bot: Bot) -> ColumnElement[bool]:
    # 排队中的技能安装也要等它跑完再动工作目录。但工作目录未就绪时它根本不会被认领，
    # 从没认领过的就不拦，否则「初始化 / 重试」和这条安装会互相等；它之后照常执行，
    # 实例或目录已变的由安装任务自己按「目标已变化」失败收尾。
    install = (Task.kind == "skill_install") & Task.status.in_(OPEN)
    if bot.workspace_state != "ready":
        install &= ~((Task.status == "queued") & (Task.attempts == 0))
    return install


async def install_pending(session: AsyncSession, bot: Bot) -> bool:
    """这位员工有没有要等的技能安装（与 `ensure_idle` 同一条判断）。"""
    found = await session.scalar(
        select(Task.id).where(Task.bot_id == bot.id, _install_open(bot)).limit(1)
    )
    return found is not None


async def ensure_idle(session: AsyncSession, bot: Bot) -> None:
    install = _install_open(bot)
    rows = await session.execute(
        select(Task.kind, func.count())
        .where(
            Task.bot_id == bot.id,
            (Task.status.in_(ACTIVE) & Task.kind.not_in(["relay_switch"])) | install,
        )
        .group_by(Task.kind)
    )
    # 说清楚卡在哪：换机失败的回执里只有这一句原因，用户得知道等的是谁。
    counts = dict.fromkeys([*_TASK_LABELS.values(), "其他任务"], 0)
    for kind, n in rows:
        counts[_TASK_LABELS.get(kind, "其他任务")] += n
    if any(counts.values()):
        running = "、".join(f"{label} {n} 个" for label, n in counts.items() if n)
        raise ApiError(
            409,
            409,
            f"机器人还有任务在执行（{running}），请等它们结束或先停止，再迁移工作目录与记忆",
        )


DRAIN_POLL_SECONDS = 3.0


async def active_counts(session: AsyncSession, bot_id: Any) -> dict[str, int]:
    """员工手上已被认领、正在执行的任务数（按类别）；切换任务自己不算。"""
    rows = await session.execute(
        select(Task.kind, func.count())
        .where(Task.bot_id == bot_id, Task.status.in_(ACTIVE), Task.kind != "relay_switch")
        .group_by(Task.kind)
        .order_by(Task.kind)
    )
    counts: dict[str, int] = {}
    for kind, n in rows:
        label = _TASK_LABELS.get(kind, "其他任务")
        counts[label] = counts.get(label, 0) + n
    return counts


_CHAT_TYPES = {"single": "私聊", "group": "群聊"}


async def active_owners(session: AsyncSession, bot_id: Any) -> list[str]:
    """正在执行的任务是谁发起的，如「张三（私聊）」：切换等待时好去找人先停下。

    飞书消息触发的对话任务不带 user_id，按入站消息的发送者认人；认不出的不列。
    """
    task_user = User.__table__.alias("task_user")
    sender = User.__table__.alias("sender")
    rows = await session.execute(
        select(
            func.coalesce(task_user.c.display_name, sender.c.display_name),
            InboundEvent.chat_type,
        )
        .select_from(Task)
        .outerjoin(task_user, task_user.c.id == Task.user_id)
        .outerjoin(InboundEvent, InboundEvent.id == Task.inbound_event_id)
        .outerjoin(
            UserIdentity,
            (UserIdentity.platform == InboundEvent.platform)
            & (UserIdentity.platform_user_id == InboundEvent.sender_platform_user_id),
        )
        .outerjoin(sender, sender.c.id == UserIdentity.user_id)
        .where(Task.bot_id == bot_id, Task.status.in_(ACTIVE), Task.kind != "relay_switch")
        .order_by(Task.id)
    )
    owners: list[str] = []
    for name, chat_type in rows:
        if not name:
            continue
        where = _CHAT_TYPES.get(chat_type or "")
        label = f"{name}（{where}）" if where else name
        if label not in owners:
            owners.append(label)
    return owners


async def drain(
    session: AsyncSession,
    bot: Bot,
    *,
    cancelled: asyncio.Event | None = None,
    poll: float | None = None,
    extend: timedelta = timedelta(minutes=30),
) -> None:
    """切换用的 ensure_idle：员工已处于迁移隔离（不再认领新任务），等已在跑的这一轮结束。

    排队中的不等，切换完成后在新实例上执行。等多久由任务自身的超时决定（用户定：默认等它跑完），
    期间不断延长隔离期限，免得被当成过期的迁移；`cancelled` 置位时放弃切换。
    """
    poll = DRAIN_POLL_SECONDS if poll is None else poll
    while True:
        if cancelled is not None and cancelled.is_set():
            raise ApiError(409, 409, "切换已取消，原绑定已保留")
        counts = await active_counts(session, bot.id)
        if not counts:
            return
        running = "、".join(f"{label} {n} 个" for label, n in counts.items())
        owners = await active_owners(session, bot.id)
        if owners:
            running += f"；发起人：{'、'.join(owners)}"
        bot.workspace_phase = f"等待进行中的任务结束（{running}）"
        bot.workspace_deadline = utcnow() + extend
        await session.commit()
        if cancelled is None:
            await asyncio.sleep(poll)
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(cancelled.wait(), poll)


async def recover(
    session: AsyncSession,
    bot: Bot,
    cipher: Cipher | None,
    *,
    allow_stored: bool = False,
) -> str:
    """回收源快照；离线降级需要显式选择且必须有已回收记录。"""
    old = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if old is None or old.runtime_node_id is None:
        return "deployed_stored"
    try:
        capability = await call_agent(old, cipher, "ping")
        if capability.get("memory_read") is not True:
            raise ApiError(409, 409, "原运行时不支持记忆快照，请先升级")
        snapshot = await call_agent(
            old, cipher, "read-memory", {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
        )
    except (AgentError, TimeoutError) as exc:
        if allow_stored and bot.memory_snapshot_at is not None:
            return "deployed_stored"
        raise ApiError(
            502, 502, "无法回收最新记忆；请恢复原运行时，或明确选择使用上次记忆快照"
        ) from exc
    raw = snapshot.get("memories")
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise ApiError(502, 502, "原运行时记忆快照无效")
    try:
        entries = [MemoryInput.model_validate(row) for row in raw]
    except ValueError as exc:
        raise ApiError(502, 502, "原运行时记忆快照无效") from exc
    if any(entry.working_dir != bot.working_dir for entry in entries):
        raise ApiError(409, 409, "原运行时返回了其他员工的记忆")
    await collect(session, old, entries, utcnow(), allow_migrating=True)
    bot.memory_snapshot_at = utcnow()
    return "transferred"


async def require_shared_layout(
    session: AsyncSession, bot: Bot, target: RelayServer, capability: dict[str, Any]
) -> None:
    """旧版运行时只把记忆放在 Claude 的目录里，换到它上面的 Codex / OpenCode 读不到，员工会像失忆
    了一样：有记忆时不让换过去。Claude 目标照旧部署到原位置，不受影响。"""
    shared_only = {"codex", "opencode", "antigravity"}
    if target.model_provider not in shared_only or capability.get("memory_layout") == 2:
        return
    kept = await session.scalar(
        select(Memory.id).where(Memory.bot_id == bot.id, Memory.deleted_at.is_(None)).limit(1)
    )
    if kept is not None:
        raise ApiError(
            409, 409, "目标运行时版本较旧，Codex / OpenCode 读不到员工的记忆，请先升级目标运行时"
        )


async def deploy(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    cipher: Cipher | None,
    *,
    target_directory: str | None = None,
    overwrite: bool = False,
    keep_newer: bool = False,
) -> None:
    """`keep_newer`：目标上比平台存的还新的文件不动。接着用目标上现成的目录时用。"""
    memories = list(
        await session.scalars(
            select(Memory).where(Memory.bot_id == bot.id).order_by(Memory.file_name)
        )
    )
    try:
        capability = await call_agent(target, cipher, "ping")
        if capability.get("memory_protocol") != 2:
            raise ApiError(409, 409, "目标运行时不支持安全记忆部署，请先升级")
        if keep_newer:
            where = {"working_dir": target_directory or bot.working_dir, "bot_id": str(bot.id)}
            there = {
                item["file_name"]: item["file_mtime"]
                for item in (await call_agent(target, cipher, "read-memory", where))["memories"]
            }
            memories = [
                row
                for row in memories
                if row.file_mtime is None
                or there.get(row.file_name, 0) <= row.file_mtime.timestamp()
            ]
        payload = {
            "protocol_version": 2,
            "bot_id": str(bot.id),
            "overwrite": overwrite,
            "memories": [
                {
                    "working_dir": target_directory or bot.working_dir,
                    "file_name": row.file_name,
                    "content": row.content,
                    "content_hash": row.content_hash,
                    "file_mtime": row.file_mtime.timestamp() if row.file_mtime else None,
                    "deleted": row.deleted_at is not None,
                }
                for row in memories
            ],
        }
        if (
            len(memories) > MAX_FILES
            or len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_BATCH_BYTES - 1024
        ):
            raise ApiError(413, 413, "记忆总量超过目标运行时请求限制")
        if memories:
            result = await call_agent(target, cipher, "deploy-memory", payload)
            if result.get("protocol_version") != 2 or result.get("count") != len(memories):
                raise ApiError(502, 502, "目标运行时未确认完整的记忆部署")
    except (AgentError, TimeoutError, ValueError) as exc:
        raise ApiError(502, 502, "记忆部署未完成，仍保留原运行时绑定") from exc


async def transfer(
    session: AsyncSession,
    bot: Bot,
    target: RelayServer,
    cipher: Cipher | None,
    *,
    target_directory: str | None = None,
) -> str:
    """兼容独立记忆迁移调用；完整换机由 workspace_transfer 编排。"""
    await ensure_idle(session, bot)
    status = await recover(session, bot, cipher)
    await deploy(session, bot, target, cipher, target_directory=target_directory)
    return status
