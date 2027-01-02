"""换运行时的作业跑着的时候，定时告诉排着消息的人换到哪一步了（见 core/chat/switch_notice.py）。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from coreman.core.chat import switch_notice
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.context import TaskContext

# 几秒就换好的不打扰：隔离之后过一个间隔才开始说。
POLL_SECONDS = 5.0


async def _watch(ctx: TaskContext) -> None:
    since = None
    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            async with ctx.session_factory() as session:
                if await switch_notice.migration(session, ctx.task.bot_id) is None:
                    # 预同步还没隔离，员工照常干活。
                    continue
                since = since or utcnow()
                await switch_notice.tell_waiting(
                    session, ctx.task.bot_id, since=since, locale=ctx.locale
                )
                await session.commit()
        except Exception:  # noqa: BLE001 提示发不出去不能影响切换
            ctx.log.warning("switch_notice_failed", exc_info=True)


@contextlib.asynccontextmanager
async def telling(ctx: TaskContext) -> AsyncIterator[None]:
    watch = asyncio.create_task(_watch(ctx))
    try:
        yield
    finally:
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
