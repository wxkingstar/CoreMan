"""并发用例公共件：别处的改动已写下、还没提交时启动被测动作，等它停在锁上或自己做完再提交。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.session import make_session_factory

TIMEOUT = 15
_WAITING = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND :holder = ANY(pg_blocking_pids(pid))"
)


@asynccontextmanager
async def uncommitted(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """先写的那个事务；用例中途出错时回滚放行。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as first:
        yield first


async def meanwhile(
    engine: AsyncEngine,
    first: AsyncSession,
    act: Callable[[AsyncSession], Awaitable[Any]],
    finish: Callable[[AsyncSession], Awaitable[Any]] | None = None,
) -> tuple[Any, bool]:
    """`first` 提交之前，在另一个连接里做 `act` 并提交；返回它的结果、它有没有等过 `first`。

    `finish`：`act` 等住或做完之后、提交之前，`first` 还要做的后半截。
    """

    async def second() -> Any:
        async with make_session_factory(engine)() as session:
            result = await act(session)
            await session.commit()
            return result

    holder = await first.scalar(text("SELECT pg_backend_pid()"))
    running = asyncio.create_task(second())
    waited = False
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as probe:
            while not running.done() and not waited:
                waited = bool(await probe.scalar(_WAITING, {"holder": holder}))
                await probe.rollback()
                await asyncio.sleep(0.01)
            if finish is not None:
                await finish(first)
            await first.commit()
            return await running, waited
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
