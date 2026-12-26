"""并发用例公共件：让几次操作确定地撞在同一刻，不靠睡眠或 gather 碰运气。"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from sqlalchemy import Select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.session import make_session_factory

TIMEOUT = 15


async def at_once(
    db_engine: AsyncEngine, row: Select[Any], *calls: Coroutine[Any, Any, Any]
) -> list[Any]:
    """先占住 `row` 那一行，让 `calls` 依次停在数据库的锁上再放开，按传入顺序返回各自的结果。

    产品里有行锁时，它们停在取这一行，放开后先排队的先拿到，即传入顺序就是处理的先后；
    锁被漏掉时，它们都已读到旧状态、停在写回，放开后各做一遍。
    """
    factory = make_session_factory(db_engine)
    running: list[asyncio.Task[Any]] = []
    try:
        async with asyncio.timeout(TIMEOUT), factory() as gate:
            assert (await gate.execute(row.with_for_update())).first() is not None
            for call in calls:
                running.append(asyncio.create_task(call))
                await waiting_on_locks(db_engine, running)
            await gate.commit()
            return list(await asyncio.gather(*running))
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        for call in calls[len(running) :]:
            call.close()


async def waiting_on_locks(db_engine: AsyncEngine, running: list[asyncio.Task[Any]]) -> None:
    """等到 `running` 每一个都在等数据库的锁；提前结束的说明没有撞上，直接失败。"""
    async with make_session_factory(db_engine)() as probe:
        while await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ) < len(running):
            await probe.rollback()
            for task in running:
                assert not task.done(), f"没有停在锁上就结束了：{task}"
            await asyncio.sleep(0.01)
