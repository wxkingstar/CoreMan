"""「等你处理」汇总卡上的「已完成」「先放着」（见 core.work_tasks.waiting_digest）。

调用方（`card_actions`）已核对卡片是我们发给点击人私聊的；能不能点按点击人现在的权限和这件事现在的
状态再核对。
点完把卡片重画成现在还在等他的事。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import Bot, InboundEvent, User, WorkTask
from coreman.core.work_tasks import execute, flow, progress, review_pass, service, waiting_digest
from coreman.core.work_tasks.service import human_event, name_of
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker
from coreman.runtime.worker.work_task_control_cards import pause


async def _items(session: AsyncSession, user: User, now: datetime) -> list[waiting_digest.Item]:
    """现在停在他手上的事：每人只有一组。处理掉几件之后换了由谁发，早上那张卡照样能点。"""
    found = await waiting_digest.collect(session, now)
    return next((items for (_, user_id), items in found.items() if user_id == user.id), [])


async def _finish(session: AsyncSession, ctx: TaskContext, row: WorkTask, user: User) -> str:
    """点了「已完成」：和在那件事自己的卡上、任务页上点一样。"""
    option = waiting_digest.finishable(row)
    if option is None:
        return "not_allowed"
    before_ask, before_status = row.ask, row.status
    try:
        if before_ask is None:
            await service.complete(session, row, user, "")
        else:
            await execute.answer(
                session,
                row,
                user,
                ask_id=before_ask["id"],
                option=option,
                text="",
                channel="feishu",
            )
    except service.WorkTaskError:
        return "expired"
    await session.flush()
    await flow.settle(
        session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=user.id,
        base_url=ctx.public_base_url,
    )
    return "answered"


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb, _, raw = str(action.get("level") or "").partition(":")
    user = await clicker(session, inbound)
    if verb not in ("park", "done") or not raw.isdigit() or user is None:
        return "ignored"
    # 先锁这一件（和它自己的卡上一样）、再锁整件事，然后看它是不是还在等他：点击可能和别人的回答、
    # 暂停同时到。
    row = await session.get(WorkTask, int(raw), with_for_update=True, populate_existing=True)
    if row is None:
        return "ignored"
    await session.get(WorkTask, row.root_id or row.id, with_for_update=True, populate_existing=True)
    now = datetime.now(UTC)
    item = next((i for i in await _items(session, user, now) if i.row.id == row.id), None)
    result = "expired"
    if item is not None and verb == "done":
        result = await _finish(session, ctx, item.row, user)
    elif item is not None and not waiting_digest.parkable(item, user):
        result = "not_allowed"
    elif item is not None and item.root.status == "review":
        item.row.ask = {**(item.row.ask or {}), "parked": True}
        said = f"{name_of(user)}先放着：不再提醒验收，也不自动通过"
        human_event(session, item.row, user, "comment", said)
        await review_pass.redraw(session, item.row, ctx.public_base_url)
        result = "work_task_parked"
    elif item is not None:
        await pause(session, item.root, user, reason="有人在汇总卡上点了先放着")
        await progress.refresh(session, item.root, base_url=ctx.public_base_url)
        result = "work_task_paused"
    await session.flush()
    left = await _items(session, user, now)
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
