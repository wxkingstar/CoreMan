"""派给人的事没有回音：不用模型，工作日白天（北京时间）才看，免得半夜发消息。

- 派给他一个工作日，没点「收到」、也没有别的响应（点过别的、在任务页上说过话）：私聊告诉提出人
  一次。AI 员工拆给人的子任务不算，那由上级员工管。
- 他说「不用做」，提出人 `service.CLOSE_AFTER_WORKDAYS` 个工作日没回应：自动关闭，双方的卡都写上
  结果。整件事暂停着、平台还在替人合并发布、提出人没收到那张卡的，先不关。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import DateTime, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import cards, flow, progress, reach, service
from coreman.core.work_tasks.service import (
    ACCEPT,
    CLOSE_AFTER_WORKDAYS,
    CLOSE_AT,
    UNNEEDED,
    ZONE,
    add_event,
    after_workdays,
    ask_to,
    clip,
    name_of,
)

HOURS = range(10, 19)
BATCH = 100
# 告诉过提出人「一直没回应」的，记在问题的这个键里。
TOLD = "unanswered"


async def _paused(session: AsyncSession, row: WorkTask) -> bool:
    root = await session.get(WorkTask, row.root_id) if row.root_id else None
    return progress.is_paused(row) or (root is not None and progress.is_paused(root))


async def _remind(session: AsyncSession, now: datetime, base_url: str) -> int:
    asked_at = cast(WorkTask.ask["created_at"].astext, DateTime(timezone=True))
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.status == "todo",
            WorkTask.ask["kind"].astext == ACCEPT,
            WorkTask.ask.has_key("receipt"),
            ~WorkTask.ask.has_key("received_at"),
            ~WorkTask.ask.has_key("noted"),
            ~WorkTask.ask.has_key("unanswered"),
            or_(WorkTask.requester_bot_id.is_(None), WorkTask.parent_id.is_(None)),
            asked_at <= now - timedelta(days=1),
        )
        .order_by(WorkTask.id)
        .limit(BATCH)
        .with_for_update(skip_locked=True)
    )
    told = 0
    for row in rows:
        ask = row.ask or {}
        since = datetime.fromisoformat(ask["created_at"])
        if after_workdays(since, 1) > now or await _paused(session, row):
            continue
        to = ask_to(row)
        spoke = await session.scalar(
            select(WorkTaskEvent.id)
            .where(
                WorkTaskEvent.work_task_id == row.id,
                WorkTaskEvent.actor_id == str(to),
                WorkTaskEvent.created_at > since,
            )
            .limit(1)
        )
        row.ask = {**ask, "unanswered": True}
        owner = await service.owner_of(session, row)
        if spoke is not None or owner is None or owner.id == to:
            continue
        who = name_of(await session.get(User, to))
        line = f"{who}一个工作日还没有回应这件事：可以直接找他，或在任务页上改派、取消"
        await cards.tell_owner(session, row, None, base_url, step="unanswered", line=line)
        add_event(
            session,
            row,
            kind="unanswered",
            actor_type="system",
            actor_id=None,
            human_text=f"{who}一个工作日没有回应，告诉了{name_of(owner)}",
        )
        told += 1
    return told


async def _unreached(session: AsyncSession, row: WorkTask) -> bool:
    """问提出人的那张卡没送到他手上。"""
    ask = row.ask or {}
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == reach.EVENT,
            WorkTaskEvent.agent_detail["user_id"].astext == ask["to_user_id"],
        )
        .limit(1)
    )
    return found is not None


async def _close(session: AsyncSession, now: datetime, base_url: str) -> int:
    rows = await session.scalars(
        select(WorkTask)
        .where(
            WorkTask.status == "waiting",
            WorkTask.ask["kind"].astext == "returned",
            WorkTask.ask.has_key(UNNEEDED),
            cast(WorkTask.ask[CLOSE_AT].astext, DateTime(timezone=True)) <= now,
        )
        .order_by(WorkTask.id)
        .limit(BATCH)
        .with_for_update(skip_locked=True)
    )
    closed = 0
    for row in rows:
        if (
            await _paused(session, row)
            or await service.shipping_below(session, row)
            or await _unreached(session, row)
        ):
            continue
        before_ask, before_status = row.ask or {}, row.status
        row.status, row.closed_at = "cancelled", now
        row.ask, row.waiting_on = None, None
        add_event(
            session,
            row,
            kind="auto_closed",
            actor_type="system",
            actor_id=None,
            human_text=clip(
                f"{CLOSE_AFTER_WORKDAYS} 个工作日没人回应「不用做」，自动关闭"
                "（要做可以在任务页重开）。"
                f"{before_ask.get('said') or ''}",
                200,
            ),
        )
        await session.flush()
        await flow.settle(
            session,
            row,
            before_ask=before_ask,
            before_status=before_status,
            actor_id=None,
            base_url=base_url,
        )
        closed += 1
    return closed


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    local = now.astimezone(ZONE)
    if local.weekday() >= 5 or local.hour not in HOURS:
        return 0
    return await _remind(session, now, base_url) + await _close(session, now, base_url)
