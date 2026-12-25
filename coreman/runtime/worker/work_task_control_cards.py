"""进展卡上的「暂停 / 继续推进」：能管这件事的人点了才算。

暂停：停掉执行员工正在跑的那一轮，任务停在「已暂停」，巡检、子任务交回和 GitHub 事件都不再
叫醒它；
继续推进：排一轮让执行员工接着做，暂停期间 GitHub 上的动静一起交给它；暂停前在等的 CI、
没答的卡都还有效。
调用方（`card_actions`）已核对卡片确实是我们发到这个群的。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, InboundEvent, User, WorkTask, WorkTaskMessage
from coreman.core.work_tasks import (
    control,
    flow,
    github_hooks,
    handover,
    progress,
    service,
    sources,
    stop,
    turns,
    waits,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, name_of
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker

RECALL_VERBS = (sources.CHOICE_KEEP, sources.CHOICE_DROP)


async def _after_recall(
    session: AsyncSession, ctx: TaskContext, row: WorkTask, user: User, verb: str
) -> str:
    """原消息撤回后没重发，问发起人还做不做：继续就交回员工，不做了就取消。"""
    waiting = row.waiting_on or {}
    if not progress.is_paused(row) or waiting.get("by") != sources.RECALL_KIND:
        return "expired"
    mark = await session.scalar(
        select(WorkTaskMessage)
        .where(WorkTaskMessage.work_task_id == row.id, WorkTaskMessage.state == "asked")
        .order_by(WorkTaskMessage.id.desc())
        .limit(1)
    )
    if verb == sources.CHOICE_DROP:
        before_ask, before_status = row.ask, row.status
        reason = "依据的消息已撤回，发起人选了不做了"
        try:
            await service.cancel(session, row, user, reason, ctx.public_base_url)
        except WorkTaskError as exc:
            # 没取消成：问他的那张卡照旧能点，进展卡上写明原因。
            row.waiting_on = {**waiting, "human_text": service.clip(f"没能取消：{exc.message}", 60)}
            return "work_task_drop_failed"
        # 和在任务页点取消一样收尾：在等复测、等 GitHub 合上的合并、发布一起放下。
        await flow.settle(
            session,
            row,
            before_ask=before_ask,
            before_status=before_status,
            actor_id=user.id,
            base_url=ctx.public_base_url,
        )
        if mark is not None:
            mark.state = "settled"
        return "work_task_dropped_after_recall"
    if mark is not None:
        mark.state = "settled"
    event_id = row.origin_event_id or (mark.event_id if mark is not None else None)
    if event_id is None:
        return "expired"
    add_event(
        session,
        row,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=f"{name_of(user)}确认原消息撤回后这件事继续做",
        detail={"paused": False},
    )
    note = (
        f"{name_of(user)}撤回了原来那条消息"
        + (f"「{mark.content}」" if mark is not None and mark.content else "")
        + "，但确认这件事继续做：按已有的要求接着推进，撤回的那条内容不再作数。"
    )
    await sources.hand_back(session, row, event_id, note, kept=github_hooks.take_wakes(row))
    return "work_task_resumed"


async def pause(session: AsyncSession, row: WorkTask, user: User, *, reason: str) -> None:
    """停掉执行员工正在跑的那一轮，任务停在「已暂停」；没做完的说明留到继续那一轮。

    调用方已核对权限和状态。
    """
    assert row.assignee_bot_id is not None
    await turns.keep_open(session, row, turns.parked(row))
    await stop.stop_turns(session, row, reason)
    row.waiting_on = waits.keep(row, {"kind": "paused", "human_text": f"{name_of(user)}暂停了"})
    row.status = "waiting"
    add_event(
        session,
        row,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=f"{name_of(user)}暂停了这件事",
        detail={"paused": True},
    )


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb = str(action.get("level") or "")
    kind, _, raw = str(action.get("task_id") or "").partition(":")
    if verb not in ("pause", "resume", *RECALL_VERBS) or kind != "personal" or not raw.isdigit():
        return "ignored"
    if ctx.task.kind != "card_action" or inbound.kind != "card_action" or inbound.bot_id != bot.id:
        return "ignored"
    if verb in ("pause", sources.CHOICE_DROP):
        code = await session.scalar(select(WorkTask.code).where(WorkTask.id == int(raw)))
        await stop.lock_turns(session, code or "")
        await handover.lock_below(session, code or "")
    row = await session.get(WorkTask, int(raw), with_for_update=True, populate_existing=True)
    user = await clicker(session, inbound)
    if row is None or user is None or row.chat_id != inbound.chat_id:
        return "ignored"
    held = row.assignee_bot_id is None
    if not service.can_manage(row, user) or (
        held and not (verb == "resume" and progress.is_paused(row))
    ):
        return "not_allowed"
    if row.status not in ("todo", "in_progress", "waiting"):
        return "expired"
    if verb in RECALL_VERBS:
        result = await _after_recall(session, ctx, row, user, verb)
        await progress.refresh(session, row, base_url=ctx.public_base_url)
        return result
    if verb == "pause":
        if progress.is_paused(row):
            return "expired"
        await pause(session, row, user, reason="有人在进展卡上点了暂停")
        result = "work_task_paused"
    else:
        if not progress.is_paused(row):
            return "expired"
        worker = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
        if worker is None and not held:
            return "ignored"
        try:
            if worker is None:
                control.resume_held(session, row, user)
            else:
                await control.resume(session, row, user, worker, where="进展卡")
        except WorkTaskError as exc:
            said = service.clip(f"没能继续：{exc.message}", 60)
            row.waiting_on = waits.keep(row, {"kind": "paused", "human_text": said})
            return "work_task_resume_failed"
        result = "work_task_resumed"
    await progress.refresh(session, row, base_url=ctx.public_base_url)
    return result
