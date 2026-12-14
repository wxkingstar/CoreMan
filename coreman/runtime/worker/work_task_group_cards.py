"""任务群解散确认卡的点击：提出人或这件事的代表人点「确认解散」才解散。

调用方（`card_actions`）已核对卡片确实是我们发到这个群的。点了不算的（不是能确认的人、
卡已处理过或过期）都在卡片上原地写明，不能让点的人以为没反应。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.db.models import Bot, InboundEvent, InteractionState, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import group_manage
from coreman.core.work_tasks.service import WorkTaskError, name_of
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker

_VERBS = {"confirm": "确认解散", "cancel": "先不解散"}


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
        state_id = uuid.UUID(raw_id)
    except ValueError:
        return "ignored"
    if (
        ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    state = await session.scalar(
        select(InteractionState)
        .where(
            InteractionState.id == state_id,
            InteractionState.kind == group_manage.DISSOLVE_KIND,
            InteractionState.bot_id == bot.id,
        )
        .with_for_update()
    )
    if state is None or state.state.get("chat_id") != inbound.chat_id:
        return "ignored"
    row = await session.get(WorkTask, int(state.state.get("work_task_id") or 0))
    if row is None:
        return "ignored"
    if state.status != "open":
        done = {"submitted": "群已确认解散", "cancelled": "已选择先不解散"}.get(
            state.status, "这张确认卡已失效"
        )
        await _update(session, bot, inbound, f"{done}，这张卡不用再点了。")
        return "expired"
    user = await clicker(session, inbound)
    if user is None or user.id not in (row.requester_user_id, row.principal_user_id):
        who = await group_manage.deciders(session, row)
        name = name_of(user) if user is not None else "你"
        note = f"{name}点了「{_VERBS[verb]}」，没有生效：只有{who}能确认。"
        await _show(
            session,
            bot,
            inbound,
            group_manage.dissolve_card(
                row, state.id, str(state.state.get("reason") or ""), who, note
            ),
        )
        return "work_task_group_dissolve_denied"
    if state.expires_at is not None and state.expires_at <= utcnow():
        state.status = "expired"
        await _update(session, bot, inbound, "这张确认卡已过期，群没有解散。")
        return "expired"
    if verb == "cancel" or row.chat_id != inbound.chat_id:
        state.status = "cancelled"
        await _update(session, bot, inbound, "先不解散，群保留。")
        return "work_task_group_dissolve_cancelled"
    try:
        async with session.begin_nested():
            await group_manage.dissolve(session, row, bot, ctx.cipher, user)
    except WorkTaskError as exc:
        state.status = "cancelled"
        await _update(session, bot, inbound, exc.message)
        return "work_task_group_dissolve_failed"
    state.status = "submitted"
    return "work_task_group_dissolved"


async def _update(session: AsyncSession, bot: Bot, inbound: InboundEvent, text: str) -> None:
    await _show(
        session,
        bot,
        inbound,
        {
            "schema": "2.0",
            "header": {"template": "grey", "title": {"tag": "plain_text", "content": "解散群"}},
            "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]},
        },
    )


async def _show(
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
