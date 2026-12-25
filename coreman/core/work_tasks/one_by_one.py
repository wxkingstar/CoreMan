"""调度器的几个循环共用：任务一件一件处理，每件一个短事务，动手前锁住重读。

几个循环会同时看到同一件任务（GitHub 有动静、到点该重试、巡检）：谁先锁住谁动手，另一个跳过，
下一轮按新的状态再看。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask
from coreman.core.logging import failure_fields, get_logger

log = get_logger(__name__)


async def lock(session: AsyncSession, row_id: int, *still: Any) -> WorkTask | None:
    """锁住这件任务并重读；别人正锁着、已经不满足 `still` 的返回 None。"""
    row: WorkTask | None = await session.scalar(
        select(WorkTask)
        .where(WorkTask.id == row_id, *still)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return row


async def each(
    session: AsyncSession, ids: Iterable[int], step: str, work: Callable[[int], Awaitable[int]]
) -> int:
    """逐件处理并提交，返回处理了几件。一件出错只回滚它自己、记日志，接着下一件。"""
    count = 0
    for row_id in ids:
        try:
            done = await work(row_id)
            await session.commit()
        except Exception as exc:  # noqa: BLE001 一件出错不拖累别的
            await session.rollback()
            log.warning("work_task_row_failed", step=step, row_id=row_id, **failure_fields(exc))
            continue
        count += done
    return count
