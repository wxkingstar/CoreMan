"""换运行时期间给等着的人的反馈：正在换、换到哪一步、点的按钮什么时候处理。

隔离期间员工不认领任务（见 `bus/tasks.py` 的认领语句），消息和卡片点击都排着等换好。

- 新来的消息由网关当场回一句（`tell`）；切换开始前就排着的、自己触发了自动切换的消息没有经过
  那里，由切换作业定时补上（`tell_waiting`，见 worker/switch_watch.py）。两边共用同一个幂等键，
  一个会话不会收到两句开头的提示。
- 换得久时在 `UPDATE_MINUTES` 这几个时刻各说一次进展。
- 「停止」只改库里的状态，不用等换好：入队时标上 `tasks.DURING_SWITCH`，隔离期间照常认领。
"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bus import outbox, tasks
from coreman.core.chat import background_runs, busy_choice, quiet_notice, stream_stop
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.core.timeutils import aware_utc, utcnow

# 同一个会话里隔这么久又发来消息，再回一句；更密的不重复。
REPEAT_SECONDS = 60
# 从第一句提示算起，过了这么多分钟还没换好就说一次进展。
UPDATE_MINUTES = (3, 10, 20)
# 隔离期间照常处理的卡片：停下、等着，都只动库里的状态。
_LIVE_CARDS = (
    stream_stop.CARD_PREFIX,
    background_runs.CARD_PREFIX,
    quiet_notice.CARD_PREFIX,
    busy_choice.CARD_PREFIX,
)
# 排着不是因为换运行时：另有卡片或提示在等他选、等额度。
_OTHER_WAITS = ("topic_hold", "stale_hold", "background_hold", "quota_wait_told")
# 已经用别的话告诉过他在换了（撞限续跑、等迁出节点）：不说开头那句，只说进展。
_ALREADY_TOLD = ("continue_after_limit", "evacuate_wait_told")
# 工作目录面板上的进度（可能带着发起人的名字）只认开头，换成给使用者看的说法。
_STAGES = (
    ("等待进行中的任务结束", "switch_stage_drain"),
    ("准备目标工作文件", "switch_stage_files"),
    ("同步改动的文件", "switch_stage_files"),
    ("文件已同步", "switch_stage_files"),
    ("迁移会话记录", "switch_stage_sessions"),
)


def works_during_switch(
    *, command: str | None = None, card_action: dict[str, Any] | None = None
) -> bool:
    """这条命令、这次点击在换运行时期间要不要照常处理。"""
    if command is not None:
        return command == "stop"
    return str((card_action or {}).get("task_id") or "").startswith(_LIVE_CARDS)


def stage(phase: str | None, locale: str = "zh") -> str | None:
    """换到哪一步了；还没有进度时返回 None。"""
    if not phase:
        return None
    key = next((k for prefix, k in _STAGES if phase.startswith(prefix)), "switch_stage_check")
    return msg(key, locale)


async def migration(session: AsyncSession, bot_id: uuid.UUID) -> uuid.UUID | None:
    """员工正在换运行时：返回这次迁移的操作号（提示按它去重），不在迁移中返回 None。"""
    row = (
        await session.execute(
            select(Bot.workspace_state, Bot.workspace_operation_id).where(Bot.id == bot_id)
        )
    ).one_or_none()
    if row is None or row.workspace_state != "migrating":
        return None
    return row.workspace_operation_id or uuid.UUID(int=0)


async def seconds_left(session: AsyncSession, bot_id: uuid.UUID) -> int | None:
    """这次换运行时估计还要多少秒（按 5 秒向上取整）；没有估计、或估的时间已经到了返回 None。"""
    eta = await session.scalar(
        select(Bot.workspace_eta).where(Bot.id == bot_id, Bot.workspace_state == "migrating")
    )
    if eta is None:
        return None
    left = (eta - utcnow()).total_seconds()
    return None if left <= 0 else max(5, math.ceil(left / 5) * 5)


async def _opening(session: AsyncSession, bot_id: uuid.UUID, locale: str) -> str:
    """开头那一句：估得出还要多久就说大约多久（是估计，不是保证），否则说换到哪一步了。"""
    seconds = await seconds_left(session, bot_id)
    if seconds is not None:
        return msg("switch_in_progress_eta", locale, seconds=seconds)
    now_at = stage(
        await session.scalar(select(Bot.workspace_phase).where(Bot.id == bot_id)), locale
    )
    if now_at is not None:
        return msg("switch_in_progress_stage", locale, stage=now_at)
    return msg("switch_in_progress", locale)


def _key(bot_id: uuid.UUID, operation: uuid.UUID, session_key: str | None) -> str:
    return f"migrating:{bot_id}:{operation}:{session_key}"


async def _told_at(session: AsyncSession, key: str) -> datetime | None:
    told = await session.scalar(select(OutboxItem.created_at).where(OutboxItem.dedupe_key == key))
    return aware_utc(told) if told is not None else None


async def _send(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    platform: str,
    chat_id: str,
    message_id: str | None,
    dedupe_key: str,
    text: str,
) -> None:
    target: dict[str, Any] = {"chat_id": chat_id}
    payload: dict[str, Any] = {"markdown": text}
    if platform == "feishu" and message_id:
        # 飞书引用回复读的是 text，不读 markdown。
        target["message_id"] = message_id
        payload = {"text": text, "_reply": True}
    await outbox.add(
        session,
        bot_id=bot_id,
        platform=platform,
        kind="send",
        dedupe_key=dedupe_key,
        target=target,
        payload=payload,
    )


async def tell(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    platform: str,
    chat_id: str,
    message_id: str | None,
    session_key: str | None,
    operation: uuid.UUID,
    locale: str = "zh",
) -> None:
    """换运行时期间来的消息：告诉他换好后自动处理。同一会话 `REPEAT_SECONDS` 内只说一次。"""
    key = _key(bot_id, operation, session_key)
    told = await _told_at(session, key)
    if told is not None:
        passed = (utcnow() - told).total_seconds()
        if passed < REPEAT_SECONDS:
            return
        key = f"{key}:again:{int(passed // REPEAT_SECONDS)}"
    await _send(
        session,
        bot_id=bot_id,
        platform=platform,
        chat_id=chat_id,
        message_id=message_id,
        dedupe_key=key,
        text=await _opening(session, bot_id, locale),
    )


def _expects_notice(task: Task, event: InboundEvent) -> bool:
    """是真人直接发来、正等着回复的一条，而且等的就是换运行时。"""
    payload = task.payload
    sender = (event.payload or {}).get("sender") or {}
    return (
        quiet_notice.applies_to(task)
        and not payload.get("api_client")
        and not any(payload.get(key) for key in _OTHER_WAITS)
        and sender.get("sender_type") != "bot"
    )


async def tell_waiting(
    session: AsyncSession, bot_id: uuid.UUID, *, since: datetime, locale: str = "zh"
) -> None:
    """给每个排着消息的会话补上开头的提示，等得久的说一次进展。`since`：这次隔离何时开始。

    调用方提交。员工不在迁移中（还没隔离、已经换好）时什么都不做。
    """
    operation = await migration(session, bot_id)
    if operation is None:
        return
    now = utcnow()
    sealed.tolerate_undecryptable(session)
    rows = await session.execute(
        select(Task, InboundEvent)
        .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
        .where(
            Task.bot_id == bot_id,
            Task.kind == "chat",
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            InboundEvent.kind == "message",
        )
        .order_by(Task.id)
    )
    seen: set[str | None] = set()
    for task, event in rows.all():
        if task.session_key in seen:
            continue
        await sealed.open_rows(session, (task, event))
        if not _expects_notice(task, event):
            continue
        seen.add(task.session_key)
        key = _key(bot_id, operation, task.session_key)
        where: dict[str, Any] = {
            "bot_id": bot_id,
            "platform": event.platform,
            "chat_id": event.chat_id,
            "message_id": (event.reply_context or {}).get("message_id"),
        }
        told = await _told_at(session, key)
        if told is None and not any(task.payload.get(k) for k in _ALREADY_TOLD):
            await _send(
                session, **where, dedupe_key=key, text=await _opening(session, bot_id, locale)
            )
            continue
        waited = now - (told or since)
        due = [m for m in UPDATE_MINUTES if waited >= timedelta(minutes=m)]
        if not due:
            continue
        phase = await session.scalar(select(Bot.workspace_phase).where(Bot.id == bot_id))
        await _send(
            session,
            **where,
            dedupe_key=f"{key}:still:{due[-1]}",
            text=msg(
                "switch_still",
                locale,
                m=max(1, int((now - since).total_seconds() // 60)),
                stage=stage(phase, locale) or msg("switch_stage_check", locale),
            ),
        )


async def holds(session: AsyncSession, task: Task) -> bool:
    """这条任务此刻是不是要等换好运行时才处理。"""
    return (
        not task.payload.get(tasks.DURING_SWITCH)
        and await migration(session, task.bot_id) is not None
    )
