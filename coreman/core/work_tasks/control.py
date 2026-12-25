"""暂停之后的「继续推进」：在进展卡上点、在任务页上点是同一回事。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import Bot, User, WorkTask
from coreman.core.work_tasks import (
    execute,
    github_hooks,
    progress,
    service,
    ship,
    sources,
    turns,
    waits,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, name_of


async def pause_held(session: AsyncSession, row: WorkTask, user: User, reason: str) -> None:
    """整件事由人负责、下面还有 AI 员工在做或平台在合并发布的：停下的是下面那些。他手上的卡不动，
    原来的状态记着，继续时还原。"""
    row.waiting_on = {
        "kind": "paused",
        "human_text": f"{name_of(user)}暂停了",
        "held": {"status": row.status, "waiting_on": row.waiting_on},
    }
    row.status = "waiting"
    add_event(
        session,
        row,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=f"{name_of(user)}在群里叫调度员暂停了这件事",
        detail={"paused": True, "reason": reason},
    )


def _goes_on(session: AsyncSession, row: WorkTask, user: User) -> None:
    add_event(
        session,
        row,
        kind="comment",
        actor_type="human",
        actor_id=str(user.id),
        human_text=f"{name_of(user)}让这件事继续推进",
        detail={"paused": False},
    )


def resume_held(session: AsyncSession, row: WorkTask, user: User) -> None:
    """由人负责的那件继续（见 `pause_held`）：没有员工要叫醒，平台自己接着做下面的。"""
    was = (row.waiting_on or {}).get("held") or {}
    row.status, row.waiting_on = was.get("status") or "in_progress", was.get("waiting_on")
    _goes_on(session, row, user)


async def resume(session: AsyncSession, row: WorkTask, user: User, bot: Bot, *, where: str) -> None:
    """清掉暂停、排一轮让执行员工接着做，暂停期间 GitHub 上的动静一起交给它。

    调用方已锁住这一行，核对过它暂停着、这个人能管。`where` 是在哪点的，写给员工看。
    排不上时抛 `WorkTaskError`，任务照旧暂停。
    """
    paused, before = row.waiting_on, row.delivery
    # 只清掉「已暂停」：在等的 CI、约好的时间照旧收着（见 waits）。
    row.waiting_on = waits.keep(row, {"kind": "queue", "human_text": "排队等下一轮开始"})
    _goes_on(session, row, user)
    if service.holds(row):
        # 暂停前在等人批准：那张卡仍有效，接着等他，点了才交回员工，暂停期间 GitHub 上的
        # 动静也到那时一起交。
        service.wait_on_ask(row)
        github_hooks.keep_wakes(row)
        return
    note = f"{name_of(user)}在{where}上点了「继续推进」："
    left = ""
    if not is_lead(row) and (ships := await ship.unsettled(session, row)):
        # 直接派给员工的：它这一轮看不到平台手上还有什么，写明了免得它自己去做、或当成都做完了。
        left = (
            f"合并卡、发布卡 {'、'.join(ships)} 还没有结果（在等人点，或点过了平台正在做），"
            "有结果平台会交回你：不要自己去合并、发布，也不要现在交付；"
            "没有别的要做就调用 wait_for 结束这一轮。"
        )
    if row.assignee_bot_id != row.dispatcher_bot_id and row.origin_event_id is not None:
        # 交给员工直接办的事：交回它接着做，回复照常挂在群里原来那条消息下面。
        note += "接着把这件事做完。" + left
        kept = github_hooks.take_wakes(row)
        await sources.hand_back(session, row, row.origin_event_id, note, kept=kept)
        return
    kept = github_hooks.take_wakes(row)
    note += "看一下各件事的状态，接着往下推。" + left + kept
    try:
        async with session.begin_nested():
            await execute.start(
                session,
                row,
                bot=bot,
                trigger="patrol",
                triggered_by={"resumed_by": str(user.id)},
                note=note,
                silent=row.requester_bot_id is not None or progress.group_root(row),
                said=turns.news(kept),
            )
    except WorkTaskError:
        row.waiting_on, row.delivery = paused, before
        raise
