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

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Bot, InboundEvent, Task, User, WorkTask, WorkTaskMessage
from coreman.core.work_tasks import (
    execute,
    github_hooks,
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
    if mark is not None:
        mark.state = "settled"
    if verb == sources.CHOICE_DROP:
        try:
            await service.cancel(session, row, user, "依据的消息已撤回，发起人选了不做了")
        except WorkTaskError:
            return "expired"
        return "work_task_dropped_after_recall"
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


async def _lock_turns(session: AsyncSession, work_task_id: int) -> None:
    """先锁它没做完的几轮、再锁任务：和一轮收尾同一个顺序，同时发生时不会互相等。"""
    row = await session.get(WorkTask, work_task_id)
    if row is None or row.assignee_bot_id is None:
        return
    await session.execute(
        select(Task.id)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.OPEN),
        )
        .order_by(Task.id)
        .with_for_update(key_share=True)
    )


async def pause(session: AsyncSession, row: WorkTask, user: User, *, reason: str) -> None:
    """停掉执行员工正在跑的那一轮，任务停在「已暂停」；没做完的说明留到继续那一轮。

    调用方已核对权限和状态。
    """
    assert row.assignee_bot_id is not None
    await turns.keep_open(session, row, turns.parked(row))
    live = await session.scalars(
        select(Task.id).where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.OPEN),
        )
    )
    for turn_id in live:
        await tasks.request_cancel(session, turn_id, reason)
    from coreman.core.chat import background_runs

    # 说完一句、后台任务还在跑的那一轮：后台阶段一并关掉。
    await background_runs.close_for_session(
        session, row.assignee_bot_id, work_session_key(row.code), "user"
    )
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
    if verb == "pause":
        await _lock_turns(session, int(raw))
    elif verb == sources.CHOICE_DROP:
        code = await session.scalar(select(WorkTask.code).where(WorkTask.id == int(raw)))
        await stop.lock_turns(session, code or "")
    row = await session.get(WorkTask, int(raw), with_for_update=True, populate_existing=True)
    user = await clicker(session, inbound)
    if row is None or user is None or row.chat_id != inbound.chat_id:
        return "ignored"
    if not service.can_manage(row, user) or row.assignee_bot_id is None:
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
        worker = await session.get(Bot, row.assignee_bot_id)
        if worker is None:
            return "ignored"
        add_event(
            session,
            row,
            kind="comment",
            actor_type="human",
            actor_id=str(user.id),
            human_text=f"{name_of(user)}让这件事继续推进",
            detail={"paused": False},
        )
        if service.holds(row):
            # 暂停前在等人批准：那张卡仍有效，接着等他，点了才交回员工，暂停期间 GitHub 上的
            # 动静也到那时一起交。
            service.wait_on_ask(row)
            github_hooks.keep_wakes(row)
            await progress.refresh(session, row, base_url=ctx.public_base_url)
            return "work_task_resumed"
        if row.assignee_bot_id != row.dispatcher_bot_id and row.origin_event_id is not None:
            # 交给员工直接办的事：交回它接着做，回复照常挂在群里原来那条消息下面。
            note = f"{name_of(user)}在进展卡上点了「继续推进」：接着把这件事做完。"
            kept = github_hooks.take_wakes(row)
            await sources.hand_back(session, row, row.origin_event_id, note, kept=kept)
            await progress.refresh(session, row, base_url=ctx.public_base_url)
            return "work_task_resumed"
        before = row.delivery
        failed = waits.keep(row, {"kind": "paused", "human_text": "没能继续，请再点一次"})
        note = f"{name_of(user)}在进展卡上点了「继续推进」：看一下各件事的状态，接着往下推。"
        kept = github_hooks.take_wakes(row)
        try:
            async with session.begin_nested():
                await execute.start(
                    session,
                    row,
                    bot=worker,
                    trigger="patrol",
                    triggered_by={"resumed_by": str(user.id)},
                    note=note + kept,
                    silent=row.requester_bot_id is not None or progress.group_root(row),
                    said=turns.news(kept),
                )
        except WorkTaskError:
            row.waiting_on, row.delivery = failed, before
            return "work_task_resume_failed"
        result = "work_task_resumed"
    await progress.refresh(session, row, base_url=ctx.public_base_url)
    return result
