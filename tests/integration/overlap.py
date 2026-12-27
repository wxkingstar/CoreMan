"""并发用例公共件：一处改动写下还没提交时启动另一处，等它停在锁上或自己做完，再提交前者。"""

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
    """先到的那个事务；用例中途出错时回滚放行。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as first:
        yield first


async def alongside(
    engine: AsyncEngine, first: AsyncSession, call: Callable[[AsyncSession], Awaitable[Any]]
) -> tuple[Any, bool]:
    """`first` 还没提交时，在另一个连接里做 `call` 并提交；返回它的结果、它有没有等过 `first`。"""

    async def second() -> Any:
        async with make_session_factory(engine)() as session:
            result = await call(session)
            await session.commit()
            return result

    holder = await first.scalar(text("SELECT pg_backend_pid()"))
    running = asyncio.create_task(second())
    try:
        waited = False
        async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as probe:
            while not running.done() and not waited:
                waited = bool(await probe.scalar(_WAITING, {"holder": holder}))
                await probe.rollback()
                await asyncio.sleep(0.01)
            await first.commit()
            return await running, waited
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
