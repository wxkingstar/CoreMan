"""数据库抖一下，进程的主循环要接着跑：worker 的心跳、scheduler 的看护。

循环一退出进程还活着，但心跳断了的 worker 一分钟后就被判失联，在跑的回答全部中断；看护停了，
掉线的任务和死网关的租约没人处理。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import instances, leases, tasks
from coreman.core.bus.notify import asyncpg_dsn
from coreman.core.config import get_settings, reset_settings_cache
from coreman.core.db.models import BotLease, ProcessInstance, Task
from coreman.runtime.base import Service
from coreman.runtime.scheduler.service import LOCK_SQL, SchedulerService
from coreman.runtime.worker.service import WorkerService
from tests.fakes.db_proxy import DatabaseProxy, database_proxy
from tests.integration.test_worker_service import RecordingHandler, _bot, _enqueue

pytestmark = pytest.mark.usefixtures("runtime_settings")


async def _until(svc: Service, check: Callable[[], Any | Awaitable[Any]], what: str) -> None:
    """等到条件成立；期间有循环自己退出了（/health 会变 503）就当场失败，不干等。"""
    deadline = asyncio.get_running_loop().time() + 30
    while asyncio.get_running_loop().time() < deadline:
        health = json.loads(svc._health_payload())
        assert health["status"] == "ok", f"没等到「{what}」，循环就停了：{health}"
        found = check()
        if await found if isinstance(found, Awaitable) else found:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"一直没等到：{what}")


# ---- worker 心跳 --------------------------------------------------------------


@pytest.fixture
async def proxy(
    migrated_database: str, runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DatabaseProxy]:
    """worker 经可掐断的代理连测试库，用例自己直连。"""
    async with database_proxy(migrated_database) as proxy:
        monkeypatch.setenv("DATABASE_URL", proxy.url)
        reset_settings_cache()
        yield proxy


async def test_worker_heartbeats_go_on_after_a_database_outage(
    db_session: AsyncSession, proxy: DatabaseProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await _bot(db_session)

    def watched(owner: Any, name: str) -> list[Exception]:
        """记下这种心跳失败了几次；连不上和语句跑到一半断开是两类错，轮着抛。"""
        real, missed = getattr(owner, name), []

        async def beat(*args: Any, **kwargs: Any) -> Any:
            try:
                return await real(*args, **kwargs)
            except Exception as exc:
                missed.append(exc)
                if len(missed) % 2:
                    raise OperationalError(
                        "UPDATE", {}, Exception("connection was closed")
                    ) from exc
                raise

        monkeypatch.setattr(owner, name, beat)
        return missed

    missed = [watched(instances, "heartbeat"), watched(tasks, "heartbeat_many")]
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    worker = WorkerService(port=0, handlers={"chat": handler}, heartbeat_seconds=0.05)

    async def beats() -> list[datetime]:
        found = [
            await db_session.scalar(select(ProcessInstance.heartbeat_at)),
            await db_session.scalar(select(Task.heartbeat_at)),
        ]
        await db_session.rollback()
        return [beat for beat in found if beat is not None]

    runner = asyncio.create_task(worker.run())
    try:
        await _until(worker, lambda: worker.ready, "worker 就绪")
        [task_id] = await _enqueue(db_session, bot, 1)
        await _until(worker, lambda: handler.started == [task_id], "任务跑起来")
        await proxy.cut()
        try:
            await _until(worker, lambda: min(map(len, missed)) >= 2, "断开期间心跳还在一轮轮地试")
            last = await beats()
        finally:
            await proxy.restore()
        assert len(last) == 2

        async def beating() -> bool:
            return all(now > then for now, then in zip(await beats(), last, strict=True))

        await _until(worker, beating, "库回来以后实例和在跑任务的心跳接着写")
        assert handler.cancelled == []
    finally:
        release.set()
        worker.request_stop("test")
        await asyncio.wait_for(runner, 15)
    row = await tasks.get(db_session, task_id)
    assert row is not None and row.status == "succeeded"


# ---- scheduler 看护 ------------------------------------------------------------


class Scheduler(SchedulerService):
    """数看护主循环转了几轮。"""

    rounds = 0

    async def _sleep(self, seconds: float) -> None:
        task = asyncio.current_task()
        if self.is_leader and task and task.get_name() == "scheduler-leader":
            self.rounds += 1
        await super()._sleep(seconds)


async def _abandoned_lease(session: AsyncSession) -> BotLease:
    """网关死了五分钟，机器人还挂在它名下。"""
    bot = await _bot(session)
    gateway = await instances.register(
        session, instance_id="gw-lost", service="gateway-wecom", version="dev", capacity=None
    )
    await leases.ensure_rows(session, "wecom")
    assert await leases.acquire(session, bot_id=bot.id, platform="wecom", instance_id=gateway.id)
    lease = await session.get(BotLease, bot.id)
    assert lease is not None
    lease.heartbeat_at = gateway.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
    await session.commit()
    return lease


async def test_the_scheduler_keeps_looking_after_things_after_failed_rounds(
    db_session: AsyncSession,
) -> None:
    """连接数用满时看护权还在手里，每一轮却都失败：恢复之后同一个进程接着处理。"""
    lease = await _abandoned_lease(db_session)
    scheduler = Scheduler(port=0, tick_seconds=0.05, cleanup_seconds=0.0, leader_retry_seconds=0.02)
    full = True

    def refuse(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        # 一轮是查询报错，一轮是连新连接时驱动直接抛的错：两种都不能让看护停下。
        if full and scheduler.rounds % 2:
            raise asyncpg.TooManyConnectionsError("sorry, too many clients already")
        if full:
            raise OperationalError(statement, {}, Exception("connection was closed"))

    other = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
    assert await other.fetchval(LOCK_SQL)
    runner = asyncio.create_task(scheduler.run())
    try:
        await _until(scheduler, lambda: scheduler.ready, "scheduler 就绪")
        event.listen(scheduler._engine.sync_engine, "before_cursor_execute", refuse)
        await other.close()  # 原来的主退出，轮到它，从第一轮起就查不了库
        await _until(scheduler, lambda: scheduler.rounds >= 2, "出错之后还在一轮轮地转")
        await db_session.refresh(lease)
        assert lease.holder_instance == "gw-lost"
        await db_session.rollback()
        full = False

        async def released() -> bool:
            await db_session.refresh(lease)
            holder = lease.holder_instance
            await db_session.rollback()
            return holder is None

        await _until(scheduler, released, "恢复之后放掉死网关的租约")
    finally:
        scheduler.request_stop("test")
        await asyncio.wait_for(runner, 15)
        if not other.is_closed():
            await other.close()
