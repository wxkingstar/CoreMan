"""收到停止信号之后、退出之前：worker 手上的回答不被误判中断，企微网关走得干净。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.db.models import BotLease, ProcessInstance, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration import test_gateway_wecom as wecom
from tests.integration.test_worker_service import (
    RecordingHandler,
    _bot,
    _enqueue,
    _run_service,
    _until,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")


async def _beaten(session: AsyncSession, since: datetime) -> None:
    """等在跑的任务和 worker 实例的心跳都比 `since` 新。"""
    deadline = asyncio.get_running_loop().time() + 15
    while asyncio.get_running_loop().time() < deadline:
        beats = [
            await session.scalar(select(Task.heartbeat_at)),
            await session.scalar(select(ProcessInstance.heartbeat_at)),
        ]
        await session.rollback()
        if all(beat is not None and beat > since for beat in beats):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("收到停止信号之后心跳就断了")


@pytest.mark.parametrize("asked", ["signal", "drain"])
async def test_a_long_answer_is_not_declared_lost_while_the_worker_is_leaving(
    db_engine: AsyncEngine, db_session: AsyncSession, asked: str
) -> None:
    """发布时回答还要跑好几分钟：等它做完的这段时间心跳照写，看护不会把它当成掉线收走。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    worker = WorkerService(port=0, handlers={"chat": handler}, heartbeat_seconds=0.05)
    runner = await _run_service(worker)
    try:
        [task_id] = await _enqueue(db_session, bot, 1)
        await _until(lambda: handler.started == [task_id], "任务没有跑起来")
        if asked == "signal":
            worker.request_stop("SIGTERM")
        else:
            assert await instances.request_drain(db_session, worker.instance_id)
            await db_session.commit()
        await _until(lambda: worker.draining, "worker 没有开始收尾")
        # 两次「离上次心跳已经十分钟」都要补得回来：头一次可能是收到信号前就在路上的那一轮写的。
        long_ago = datetime.now(UTC) - timedelta(minutes=10)
        for _ in range(2):
            await db_session.execute(update(Task).values(heartbeat_at=long_ago))
            await db_session.execute(update(ProcessInstance).values(heartbeat_at=long_ago))
            await db_session.commit()
            await _beaten(db_session, long_ago)
        counts = await reaper.run_tick(make_session_factory(db_engine), datetime.now(UTC))
        assert counts["lost_tasks"] == 0 and counts["dead_instances"] == 0
        assert not runner.done() and handler.cancelled == []
    finally:
        release.set()
        worker.request_stop("test")
        await asyncio.wait_for(runner, 15)
    row = await tasks.get(db_session, task_id)
    assert row is not None and row.status == "succeeded"


async def test_a_stopped_wecom_gateway_leaves_no_lease_and_no_database_connection(
    db_session: AsyncSession,
) -> None:
    """交还租约、标记停止都做完才关连接池：反过来做，后面几步会另开连接，再没人关。"""

    async def connections() -> set[int]:
        rows = await db_session.scalars(
            text(
                "SELECT pid FROM pg_stat_activity"
                " WHERE datname = current_database() AND backend_type = 'client backend'"
            )
        )
        found = set(rows)
        await db_session.rollback()
        return found

    bot_id = (await wecom._bot(db_session)).id
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    before = await connections()
    gateway, runner = await wecom._start(await fake.start())
    try:
        await wecom._wait(lambda: "bot1" in fake.connections and bool(gateway.runners), timeout=15)
        assert await connections() - before
        gateway.request_stop("SIGTERM")
        await asyncio.wait_for(runner, 15)
        lease = await db_session.get(BotLease, bot_id)
        assert lease is not None and lease.holder_instance is None
        instance = await db_session.scalar(select(ProcessInstance))
        assert instance is not None and instance.stopped_at is not None
        await db_session.rollback()
        await wecom._wait(lambda: "bot1" not in fake.connections, timeout=15)

        async def closed() -> bool:
            return not await connections() - before

        await wecom._wait(closed, timeout=15)
    finally:
        gateway.request_stop("test")
        await asyncio.wait_for(runner, 15)
        await fake.stop()
