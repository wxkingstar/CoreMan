"""业务系统的任务撞了额度、正在另排重跑时被取消：排上的那一轮也要停，不能到点又执行。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import control, quota, service
from coreman.core.db.models import ApiTask
from coreman.core.db.session import make_session_factory
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_task_clients import _create, _setup
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent


@pytest.mark.parametrize("by", ["client", "token"])
async def test_cancelling_while_the_limited_turn_is_requeued_stops_the_retry(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    _, _, client = await _setup(db_session)
    row, _ = await _create(db_session, client)
    await _trigger_sent(db_session, row)
    task = await _claim(db_session)
    factory = make_session_factory(db_engine)
    requeued, go = asyncio.Event(), asyncio.Event()
    real = quota.requeue

    async def held(*args: Any) -> Any:
        at = await real(*args)
        requeued.set()
        await go.wait()
        return at

    monkeypatch.setattr(quota, "requeue", held)

    async def cancel() -> bool:
        async with factory() as session:
            mine = await session.get(ApiTask, row.id)
            assert mine is not None
            done = (
                await control.cancel(session, client, mine)
                if by == "client"
                else await service.cancel(session, mine)
            )
            await session.commit()
            return done

    running: list[asyncio.Task[Any]] = [
        asyncio.create_task(_run(db_engine, task, FakeRelay("rate_limit")))
    ]
    try:
        async with asyncio.timeout(15), factory() as probe:
            # 重跑的那一轮已排上、还没提交时来取消：等它停在旧任务的行锁上再放行。
            await requeued.wait()
            cancelling = asyncio.create_task(cancel())
            running.append(cancelling)
            while not cancelling.done() and not await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                await probe.rollback()
                await asyncio.sleep(0.01)
            go.set()
            _, cancelled = await asyncio.gather(*running)
    finally:
        for item in running:
            item.cancel()
        await asyncio.gather(*running, return_exceptions=True)
    assert cancelled is True
    fresh = await db_session.get(ApiTask, row.id, populate_existing=True)
    assert fresh is not None and fresh.task_id != task.id
    # 没有能认领的一轮了，调用方看到的也是已取消。
    assert await control.open_rows(db_session, client) == []
    assert (await service.view(db_session, fresh))["status"] == "cancelled"
