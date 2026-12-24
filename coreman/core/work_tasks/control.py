"""暂停之后的「继续推进」：在进展卡上点、在任务页上点是同一回事。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.dispatch import is_lead
from coreman.core.db.models import Bot, User, WorkTask
from coreman.core.work_tasks import execute, github_hooks, progress, service, ship, sources
from coreman.core.work_tasks.service import WorkTaskError, add_event, name_of


async def resume(session: AsyncSession, row: WorkTask, user: User, bot: Bot, *, where: str) -> None:
    """清掉暂停、排一轮让执行员工接着做，暂停期间 GitHub 上的动静一起交给它。

    调用方已锁住这一行，核对过它暂停着、这个人能管。`where` 是在哪点的，写给员工看。
    排不上时抛 `WorkTaskError`，任务照旧暂停。
    """
    paused, before = row.waiting_on, row.delivery
    row.waiting_on = None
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
        note += "接着把这件事做完。" + left + github_hooks.take_wakes(row)
        await sources.hand_back(session, row, row.origin_event_id, note)
        return
    note += "看一下各件事的状态，接着往下推。" + left + github_hooks.take_wakes(row)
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
            )
    except WorkTaskError:
        row.waiting_on, row.delivery = paused, before
        raise
