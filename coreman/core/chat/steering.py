"""中途插话：AI 正在做这个人交代的事时，他又补一句，直接送进正在跑的那一轮。

新消息照旧入队（所以不会丢），只是标上 `steer`、不发「上一条还在处理」的选择卡。跑那一轮的
worker 把它送给驱动（见 `runtime/worker/chat/steering.py`），模型读到了才按并进那一轮结掉；
没读到就还在队列里，等那一轮结束后照常处理。只有声明了 `turn_steer_v1` 的节点能做。
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.assistants.approvals import batch as assistant_writes
from coreman.core.assistants.records import is_assistant
from coreman.core.bus.tasks import ACTIVE, OPEN
from coreman.core.cloud_proxy import confirm as cloud_confirm
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Task
from coreman.core.feishu_docs import resume
from coreman.core.systems_catalog import confirm as systems_confirm

CAPABILITY = "turn_steer_v1"
# 排队的消息上的标记：可以插进正在跑的那一轮。
STEER_KEY = "steer"
_NOT_PLAIN = (
    "origin",
    "collaboration_id",
    "collaboration_phase",
    "human_collaboration_id",
    "work_task_id",
    "api_task_id",
    # 授权、确认后的续接：标记要留到这一轮，不并入别的任务，也不收别的消息。
    resume.PAYLOAD_KEY,
    resume.CONFIRM_RESULT_KEY,
    systems_confirm.RESULT_KEY,
    "looply_file_result",
    cloud_confirm.RESULT_KEY,
    assistant_writes.RESULT_KEY,
)


def is_plain(task: Task) -> bool:
    """真人直接发来的一条消息，不是平台、协作或续接发起的一轮。"""
    return task.kind == "chat" and not any(task.payload.get(key) for key in _NOT_PLAIN)


def joinable(task: Task) -> bool:
    """排队的这条能不能插进正在跑的那一轮；等他确认还要不要做的不行。"""
    return bool(task.payload.get(STEER_KEY)) and not task.payload.get("stale_hold")


async def supported(session: AsyncSession, bot: Bot, relay: RelayServer | None) -> bool:
    """这位员工此刻的节点能不能中途插话。个人助理的一轮另起沙箱跑，不支持。

    Claude 只有能进后台阶段的一轮收得下（进程的输入一直开着），那只在飞书上有。
    """
    if relay is None or relay.runtime_node_id is None or is_assistant(bot):
        return False
    if relay.model_provider == "claude" and bot.platform != "feishu":
        return False
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capability = ((node.capabilities if node else None) or {}).get(relay.model_provider) or {}
    return isinstance(capability, dict) and capability.get(CAPABILITY) is True


async def can_join(session: AsyncSession, bot_id: uuid.UUID, session_key: str, sender: str) -> bool:
    """这个人新发的一句能不能插进会话里正在跑的那一轮。

    那一轮得是他自己交代的：它用的是他的身份和凭证。他前面还有不能插话的消息（图片、引用）在
    排队时也不插，先后顺序不能乱。
    """
    bot = await session.get(Bot, bot_id)
    if not sender or bot is None or bot.relay_server_id is None:
        return False
    if not await supported(session, bot, await session.get(RelayServer, bot.relay_server_id)):
        return False
    rows = list(
        await session.scalars(
            select(Task)
            .where(
                Task.bot_id == bot_id,
                Task.session_key == session_key,
                Task.kind == "chat",
                Task.status.in_(OPEN),
                Task.payload["platform_user_id"].astext == sender,
            )
            .order_by(Task.id)
            .execution_options(populate_existing=True)
        )
    )
    await sealed.open_rows(session, rows)
    rows = [task for task in rows if task.cancel_requested_at is None]
    running = [task for task in rows if task.status in ACTIVE]
    waiting = [task for task in rows if task.status not in ACTIVE]
    return any(is_plain(task) for task in running) and all(joinable(task) for task in waiting)
