"""私聊里建任务的确认卡点击：只有提议时私聊里的那个人点才算，点确认后按暂存的草稿建任务。

调用方（`card_actions`）已核对卡片确实是我们发到这个会话的。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.db.models import Bot, InboundEvent, InteractionState, Task
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, chat_create, flow
from coreman.core.work_tasks.service import WorkTaskError
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb, _, raw_id = str(action.get("level") or "").partition(":")
    if verb not in ("confirm", "cancel"):
        return "ignored"
    try:
        origin = await session.get(Task, int(str(action["task_id"]).split(":")[1]))
        state_id = uuid.UUID(raw_id)
    except (KeyError, ValueError, IndexError):
        return "ignored"
    if (
        origin is None
        or origin.bot_id != bot.id
        or ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    user = await clicker(session, inbound)
    state = await session.scalar(
        select(InteractionState)
        .where(
            InteractionState.id == state_id,
            InteractionState.kind == chat_create.KIND,
            InteractionState.bot_id == bot.id,
        )
        .with_for_update()
    )
    draft = state.state if state else {}
    if (
        state is None
        or user is None
        or draft.get("user_id") != str(user.id)
        or draft.get("chat_id") != inbound.chat_id
        or draft.get("origin_task_id") != origin.id
    ):
        return "ignored"
    if state.status != "open":
        return "expired"
    if state.expires_at is not None and state.expires_at <= utcnow():
        state.status = "expired"
        await _update(session, bot, inbound, _note_card("这张确认卡已过期，没有建任务。"))
        return "expired"
    if verb == "cancel":
        state.status = "cancelled"
        await _update(session, bot, inbound, _note_card("已取消，没有建任务。"))
        return "work_task_create_cancelled"
    try:
        async with session.begin_nested():
            row = await chat_create.create(session, state, user, bot)
    except WorkTaskError as exc:
        state.status = "cancelled"
        await _update(session, bot, inbound, _note_card(f"没有建成：{exc.message}"))
        return "work_task_create_failed"
    state.status = "submitted"
    await flow.settle(
        session,
        row,
        before_ask=None,
        before_status="",
        actor_id=user.id,
        base_url=ctx.public_base_url,
    )
    line = await chat_create.done_line(session, row)
    await _update(session, bot, inbound, cards.result_card(row, line, ctx.public_base_url))
    return "work_task_created"


def _note_card(text: str) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"template": "grey", "title": {"tag": "plain_text", "content": "建任务"}},
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]},
    }


async def _update(
    session: AsyncSession, bot: Bot, inbound: InboundEvent, card: dict[str, Any]
) -> None:
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={"card": card},
    )
