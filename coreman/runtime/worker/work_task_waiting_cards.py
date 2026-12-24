"""「等你处理」汇总卡上的「先放着」（见 core.work_tasks.waiting_digest）。

调用方（`card_actions`）已核对卡片是我们发给点击人私聊的；能不能放着按点击人现在的权限再核对。
点完把卡片重画成现在还在等他的事。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import Bot, InboundEvent, User, WorkTask
from coreman.core.work_tasks import progress, waiting_digest
from coreman.core.work_tasks.service import human_event, name_of
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker
from coreman.runtime.worker.work_task_control_cards import pause


async def _items(
    session: AsyncSession, row: WorkTask, user: User, now: datetime
) -> list[waiting_digest.Item]:
    """这张卡上还剩哪些：一张卡是一位调度员牵头的事，发卡的可能是代发的别的员工（见 reach）。"""
    root = await session.get(WorkTask, row.root_id) if row.root_id else row
    lead = root.dispatcher_bot_id if root is not None else None
    found = await waiting_digest.collect(session, now)
    return found.get((lead, user.id), []) if lead is not None else []


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb, _, raw = str(action.get("level") or "").partition(":")
    user = await clicker(session, inbound)
    if verb != "park" or not raw.isdigit() or user is None:
        return "ignored"
    # 先锁整件事再看它是不是还在等他：点击可能和别人的回答、暂停同时到。
    row = await session.get(WorkTask, int(raw))
    if row is None:
        return "ignored"
    await session.get(WorkTask, row.root_id or row.id, with_for_update=True, populate_existing=True)
    await session.refresh(row)
    now = datetime.now(UTC)
    item = next((i for i in await _items(session, row, user, now) if i.row.id == row.id), None)
    result = "expired"
    if item is not None and not waiting_digest.parkable(item, user):
        result = "not_allowed"
    elif item is not None and item.root.status == "review":
        item.row.ask = {**(item.row.ask or {}), "parked": True}
        human_event(session, item.row, user, "comment", f"{name_of(user)}先放着，不再每天提醒验收")
        result = "work_task_parked"
    elif item is not None:
        await pause(session, item.root, user, reason="有人在汇总卡上点了先放着")
        await progress.refresh(session, item.root, base_url=ctx.public_base_url)
        result = "work_task_paused"
    await session.flush()
    left = await _items(session, row, user, now)
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={"card": waiting_digest.card(left, user, ctx.public_base_url, now)},
    )
    return result
