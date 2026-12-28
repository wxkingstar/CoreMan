"""中途插话：AI 正在做这个人交代的事时，他又补一句，可以送进正在跑的那一轮。

新消息照旧排队（所以不会丢），能插话的标上 `steerable`，「上一条还在处理」的选择卡上多一个
「现在就告诉它」；他点了才标上 `steer`，不点就等上一条做完。跑那一轮的 worker 把标了的
送给驱动（见 `runtime/worker/chat/steering.py`），模型读到了才按并进那一轮结掉；
没读到就还在队列里，等那一轮结束后照常处理。只有声明了 `turn_steer_v1` 的节点能做。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import own_turn, sealed
from coreman.core.assistants.approvals import batch as assistant_writes
from coreman.core.assistants.records import is_assistant
from coreman.core.bus.tasks import ACTIVE, OPEN
from coreman.core.cloud_proxy import confirm as cloud_confirm
from coreman.core.db.models import (
    Bot,
    FeishuDelivery,
    InboundEvent,
    RelayServer,
    RuntimeNode,
    Task,
)
from coreman.core.feishu_docs import resume
from coreman.core.systems_catalog import confirm as systems_confirm

CAPABILITY = "turn_steer_v1"
# 插话能带图片、文件（驱动的 `POST /steer` 认 `content`）；引用也要它，被引用的可能是图片。
MEDIA_CAPABILITY = "turn_steer_media_v1"
_MEDIA = frozenset({"text", "image", "file", "quote"})
# 排队的消息上的标记：要插进正在跑的那一轮。
STEER_KEY = "steer"
# 能插话，等他在选择卡上点「现在就告诉它」。
STEERABLE_KEY = "steerable"
# 他点过「等它做完，再做这条」。
WAIT_KEY = "busy_wait"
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


def offered(task: Task) -> bool:
    """能插话、他还没点「现在就告诉它」的。"""
    payload = task.payload
    return bool(payload.get(STEERABLE_KEY)) and not (
        payload.get(STEER_KEY) or payload.get("stale_hold")
    )


def set_aside(task: Task) -> bool:
    """他选了等上一条做完的：后面补的话可以越过它先送。"""
    return bool(task.payload.get(WAIT_KEY)) and not joinable(task)


def needs(parts: list[dict[str, Any]], context: dict[str, Any]) -> str | None:
    """这条消息要中途插话得有哪个能力；语音、合并转发、卡片这些要各自处理的返回 None。"""
    kinds = {str(part.get("type") or "") for part in parts}
    text = "\n".join(str(p.get("text") or "") for p in parts if p.get("type") == "text")
    if not kinds or not kinds <= _MEDIA or context.get("self_render"):
        return None
    if text.lstrip().startswith("/") or (kinds == {"text"} and not text.strip()):
        return None
    return CAPABILITY if kinds == {"text"} and not context.get("parent_id") else MEDIA_CAPABILITY


async def quotes_this_talk(
    session: AsyncSession, bot_id: uuid.UUID, chat_id: str, session_key: str, parent_id: str
) -> bool:
    """被引用的是不是这个会话里说的话：人发的消息，或它在这个会话里的回复。

    它发出的别的消息（通知、求助、任务和业务系统任务的结果）引用回复时有各自的去处，不能当成
    给正在跑的这一轮的补充。
    """
    key = await session.scalar(
        select(Task.session_key)
        .join(FeishuDelivery, FeishuDelivery.task_id == Task.id)
        .where(FeishuDelivery.message_id == parent_id, Task.bot_id == bot_id)
        .limit(1)
    )
    if key is not None:
        return bool(key == session_key)
    heard = await session.scalar(
        select(InboundEvent.id)
        .where(
            InboundEvent.bot_id == bot_id,
            InboundEvent.platform_msg_id == parent_id,
            InboundEvent.chat_id == chat_id,
        )
        .limit(1)
    )
    return heard is not None


async def supported(
    session: AsyncSession, relay: RelayServer | None, capability: str = CAPABILITY
) -> bool:
    """这位员工此刻的节点能不能中途插话。"""
    if relay is None or relay.runtime_node_id is None:
        return False
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    declared = ((node.capabilities if node else None) or {}).get(relay.model_provider) or {}
    return isinstance(declared, dict) and declared.get(capability) is True


async def can_join(
    session: AsyncSession,
    bot_id: uuid.UUID,
    session_key: str,
    sender: str,
    text: str,
    capability: str = CAPABILITY,
) -> bool:
    """这个人新发的一句能不能插进会话里正在跑的那一轮。

    那一轮得是他自己交代的：它用的是他的身份和凭证。他前面还有不能插话的消息在排队时也不插，
    先后顺序不能乱；他明确选了等的那些除外。个人助理的命令留给它们自己那一轮。
    """
    bot = await session.get(Bot, bot_id)
    if not sender or bot is None or bot.relay_server_id is None:
        return False
    if is_assistant(bot) and own_turn.keeps_own_turn(text):
        return False
    relay = await session.get(RelayServer, bot.relay_server_id)
    if not await supported(session, relay, capability):
        return False
    running, waiting = await _his(session, bot_id, session_key, sender)
    return any(is_plain(task) for task in running) and all(
        joinable(task) or offered(task) or set_aside(task) for task in waiting
    )


async def working_for(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, sender: str
) -> bool:
    """这个会话里正在做这个人直接交代的事。"""
    if not sender:
        return False
    running, _waiting = await _his(session, bot_id, session_key, sender)
    return any(is_plain(task) for task in running)


async def can_offer(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, sender: str
) -> bool:
    """这个人排着的消息里有没有能插话的：选择卡上要不要「现在就告诉它」。"""
    _running, waiting = await _his(session, bot_id, session_key, sender)
    return any(offered(task) for task in waiting)


async def queued_from(session: AsyncSession, target: Task, sender: str) -> list[Task]:
    """选择卡管着的消息：发卡的那条，和这个人之后又发的、还在排队的。锁住，按先后返回。"""
    rows = list(
        await session.scalars(
            select(Task)
            .where(
                Task.bot_id == target.bot_id,
                Task.session_key == target.session_key,
                Task.kind == "chat",
                Task.status == "queued",
                Task.cancel_requested_at.is_(None),
                Task.id >= target.id,
                Task.payload["platform_user_id"].astext == sender,
            )
            .order_by(Task.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    await sealed.open_rows(session, rows)
    return rows


async def _his(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, sender: str
) -> tuple[list[Task], list[Task]]:
    """这个人在会话里没做完的：正在跑的、排着的。"""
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
    return running, [task for task in rows if task.status not in ACTIVE]
