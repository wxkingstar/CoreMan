"""库短暂不可用：经可掐断的代理连测试库，看真实断连时的判别、等待与失败补记。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.config import reset_settings_cache
from coreman.core.db import outage
from coreman.core.db.models import Bot, TaskStream, User
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.service import WorkerService
from tests.fakes.db_proxy import DatabaseProxy, database_proxy


@pytest.fixture
async def proxy(migrated_database: str) -> AsyncIterator[DatabaseProxy]:
    async with database_proxy(migrated_database) as proxy:
        yield proxy


@pytest.fixture
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.05)
    monkeypatch.setattr(outage, "_MAX_DELAY", 0.2)


async def test_real_disconnects_are_recognised_and_waited_out(
    proxy: DatabaseProxy, fast_backoff: None
) -> None:
    """事务中途断开、重连被拒都认作库不可用；库回来以后 `retry` 接着做完。"""
    engine = make_engine(proxy.url)
    factory = make_session_factory(engine)
    try:
        async with factory() as session:
            assert await session.scalar(text("SELECT 1")) == 1
            await proxy.cut()
            with pytest.raises(sa_exc.DBAPIError) as dropped:
                await session.scalar(text("SELECT 2"))
        assert dropped.value.connection_invalidated and outage.unavailable(dropped.value)
        with pytest.raises(OSError) as refused:
            async with factory() as session:
                await session.scalar(text("SELECT 3"))
        assert outage.unavailable(refused.value)

        async def read() -> int | None:
            async with factory() as session:
                return await session.scalar(text("SELECT 4"))

        restored = asyncio.get_running_loop().call_later(
            0.5, lambda: asyncio.ensure_future(proxy.restore())
        )
        try:
            assert await outage.retry(read, what="probe", wait=10) == 4
        finally:
            restored.cancel()
    finally:
        await engine.dispose()


async def _bot(session: AsyncSession) -> Bot:
    user = User(login_name="c", display_name="c")
    session.add(user)
    await session.flush()
    bot = Bot(
        bot_key="b1",
        platform="wecom",
        name="b",
        created_by=user.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    session.add(bot)
    await session.commit()
    return bot


async def test_a_turn_that_outlasts_the_wait_is_recorded_once_the_database_is_back(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    proxy: DatabaseProxy,
    fast_backoff: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回合写出一段之后库断了、超过等待上限：任务照样记成失败（原因是库不可用），已写出的
    内容保留，后面接一句「平台数据库暂时连不上」。记失败那一刻库还没回来，就等它回来再记。"""
    monkeypatch.setenv("DATABASE_URL", proxy.url)
    reset_settings_cache()
    bot = await _bot(db_session)
    written = "已经写出的半截回复\n"
    gave_up = asyncio.Event()

    class OutlastsTheWait:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            async with ctx.session_factory() as session:
                await streams.create(
                    session,
                    task_id=ctx.task.id,
                    bot_id=bot.id,
                    platform="wecom",
                    stream_id=f"s-{ctx.task.id}",
                    reply_context={},
                    lease_generation=1,
                    running_since=datetime.now(UTC),
                )
                await streams.update(session, ctx.task.id, pending_text=written)
                await session.commit()
            await proxy.cut()

            async def read() -> None:
                async with ctx.session_factory() as session:
                    await session.scalar(text("SELECT 1"))

            try:
                await outage.retry(read, what="test_turn", wait=0.3)
            finally:
                gave_up.set()

    service = WorkerService(port=0, handlers={"chat": OutlastsTheWait()})
    runner = asyncio.create_task(service.run())
    factory = make_session_factory(db_engine)
    try:
        async with asyncio.timeout(10):
            while not service.ready:  # noqa: ASYNC110 ready 是服务暴露的布尔标志
                await asyncio.sleep(0.01)
        task = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        await db_session.commit()
        assert task
        await asyncio.wait_for(gave_up.wait(), 10)
        # 处理器已经放弃；失败还没记上，在等库回来。
        await asyncio.sleep(0.5)
        async with factory() as s:
            row = await tasks.get(s, task.id)
        assert row and row.status in tasks.ACTIVE
        await proxy.restore()
        async with asyncio.timeout(10):
            while True:
                async with factory() as s:
                    row = await tasks.get(s, task.id)
                if row and row.status not in tasks.OPEN:
                    break
                await asyncio.sleep(0.05)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 15)
        reset_settings_cache()
    async with factory() as s:
        row = await tasks.get(s, task.id)
        stream = await s.get(TaskStream, task.id)
    assert row and row.status == "failed" and row.error_code == outage.ERROR_CODE
    assert (row.error_message or "").startswith("数据库暂时不可用: ")
    notice = msg("task_db_unavailable", task_id=task.id)
    assert stream is not None and stream.is_complete
    assert stream.final_text == f"已经写出的半截回复\n\n{notice}"
