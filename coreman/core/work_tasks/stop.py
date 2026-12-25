"""换了执行员工、取消了任务：原来那位在跑的一轮停掉，新的等它停下再开。

停的只是 AI 员工的回合：平台正在替人合并、发布的不在这里停（见 `refuse_shipping`）。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import background_runs
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Task, WorkTask
from coreman.core.work_tasks import cascade, progress, results, ship
from coreman.core.work_tasks.service import WorkTaskError, now

# 新员工隔几秒看一次旧的停了没有；看这么多次还没停（节点失联）就不再等，照常开。
WAIT_SECONDS = 3.0
WAIT_ATTEMPTS = 40


async def lock_turns(session: AsyncSession, code: str) -> None:
    """先锁这件事、下面各层子任务没做完的几轮（取消会一路停下去，见 cascade），调用方再锁任务：
    和一轮收尾同一个顺序，不会互相等。"""
    tree = select(WorkTask.id, WorkTask.code).where(WorkTask.code == code).cte(recursive=True)
    below = select(WorkTask.id, WorkTask.code).join(tree, WorkTask.parent_id == tree.c.id)
    tree = tree.union_all(below)
    codes = list(await session.scalars(select(tree.c.code)))
    await session.execute(
        select(Task.id)
        .where(
            Task.session_key.in_([work_session_key(one) for one in codes]),
            Task.status.in_(tasks.OPEN),
        )
        .order_by(Task.id)
        .with_for_update(key_share=True)
    )


async def stop_turns(session: AsyncSession, row: WorkTask, reason: str) -> bool:
    """停掉现在这位员工排着的、在跑的回合和后台任务，返回停了没有。重复调用没有副作用。

    停掉的几轮带着的子任务结果、子任务上的话放回任务上，由接手的员工带上。
    """
    if row.assignee_bot_id is None:
        return False
    key = work_session_key(row.code)
    live = list(
        await session.scalars(
            select(Task.id)
            .where(
                Task.bot_id == row.assignee_bot_id,
                Task.session_key == key,
                Task.status.in_(tasks.OPEN),
            )
            .order_by(Task.id)
        )
    )
    stopped = [turn_id for turn_id in live if await tasks.request_cancel(session, turn_id, reason)]
    for turn_id in live:
        turn = await session.get(Task, turn_id)
        assert turn is not None
        # 之前就有人点了停止、还没停下的也收：等它停下时任务已经不归这位员工，不会再收。
        results.put_back(row, turn, own=turn_id in stopped)
    closed = await background_runs.close_for_session(session, row.assignee_bot_id, key, "user")
    return bool(stopped) or closed is not None


async def still_stopping(session: AsyncSession, turn: Task) -> bool:
    """换了员工，被叫停的那位还没停下：新的先不开，免得两位同时改同一处。"""
    if turn.attempts >= WAIT_ATTEMPTS:
        return False
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.session_key == turn.session_key,
            Task.bot_id != turn.bot_id,
            Task.status.in_(tasks.ACTIVE),
            Task.cancel_requested_at.is_not(None),
        )
        .limit(1)
    )
    return found is not None


def refuse_shipping(row: WorkTask) -> None:
    """合并、发布已经发出去、停不下来的那一步：结果要平台记下来，这时不能取消、不能换人。

    点过同意、平台还在等的（检查、构建、复测、他本人）可以；平台因为整件事暂停停在原地的也可以：
    等不到它做完。停过又接着做的，平台认领着时照样算在做。
    """
    waiting = row.waiting_on or {}
    still = "paused" in waiting and not waiting.get("claimed_at")
    if progress.shipping(row) and not still and ship.unstoppable(waiting, now()):
        raise WorkTaskError(409, f"{row.code} 平台正在合并或发布，做完再取消或转交")


async def refuse_shipping_below(
    session: AsyncSession, row: WorkTask, *, triggered: bool = True
) -> None:
    """取消会连着取消下面没结束的（见 cascade）：合并、发布记在问人的那件子任务上，一样不能打断。
    `triggered` 为假：已经触发的发布不拦，它会自己跑完，放下时写明、告诉点同意的人。"""
    for item in await cascade.open_descendants(session, row):
        if triggered or not (progress.shipping(item) and ship.triggered(item.waiting_on or {})):
            refuse_shipping(item)
