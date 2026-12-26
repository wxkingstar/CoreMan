"""并发用例公共件：别处的改动已写下、还没提交时启动被测动作，等它停下（或做完）再提交。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.context import TaskContext

TIMEOUT = 15


@asynccontextmanager
async def uncommitted(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """占着行的那个事务；中途出错自动回滚放行。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as gate:
        yield gate


async def settle(engine: AsyncEngine, *running: asyncio.Task[Any]) -> None:
    """等到每个动作都停在数据库的锁上，或者已经自己做完（漏了锁才会这样，由业务断言发现）。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as probe:
        while await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ) < sum(not task.done() for task in running):
            await probe.rollback()
            await asyncio.sleep(0.01)


async def release(
    engine: AsyncEngine, gate: AsyncSession, *running: asyncio.Task[Any]
) -> list[Any]:
    """等动作停住，提交 `gate`，返回各动作的结果（异常也原样返回）。"""
    try:
        await settle(engine, *running)
        await gate.commit()
        async with asyncio.timeout(TIMEOUT):
            return list(await asyncio.gather(*running, return_exceptions=True))
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)


class Pause:
    """让动作停在某一步：到了就报到，放行才往下走。"""

    def __init__(self) -> None:
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    def after(self, real: Any) -> Any:
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            out = await real(*args, **kwargs)
            self.reached.set()
            await self.go.wait()
            return out

        return wrapped


def hold_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """下一次心跳还没到点：取消只能在收尾读任务行时看到，心跳也不会先停在任务行上。"""

    async def not_yet(_ctx: TaskContext) -> None:
        return None

    monkeypatch.setattr(TaskContext, "heartbeat", not_yet)
