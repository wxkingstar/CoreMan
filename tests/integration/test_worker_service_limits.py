"""worker 进程的边界情况：停机时限、不占名额的后台观察、认领时库断开、个人助理的日志脱敏。"""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import structlog
from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import Bot, ProcessInstance, Task
from coreman.core.db.session import make_session_factory
from coreman.core.logging import configure_logging
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.service import WorkerService
from tests.fakes.db_proxy import DatabaseProxy, database_proxy
from tests.integration.assistant_helpers import SECRET, seed_assistant, seed_standard

pytestmark = pytest.mark.usefixtures("runtime_settings")


async def _until(predicate: Callable[[], bool], failure: str) -> None:
    try:
        async with asyncio.timeout(10):
            while not predicate():  # noqa: ASYNC110 等的是服务和用例里的普通标志
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(failure) from None


async def _started(service: WorkerService) -> asyncio.Task[None]:
    runner = asyncio.create_task(service.run())
    await _until(lambda: service.ready, "worker 未就绪")
    return runner


async def _stopped(service: WorkerService, runner: asyncio.Task[None]) -> None:
    service.request_stop("test")
    await asyncio.wait_for(runner, 10)


async def _queue(
    session: AsyncSession, bot: Bot, key: str, *, kind: str = "chat", lane: str = "normal"
) -> int:
    task = await tasks.enqueue(
        session, NewTask(bot_id=bot.id, kind=kind, lane=lane, payload={}, session_key=key)
    )
    await session.commit()
    assert task is not None
    return task.id


async def _finish(ctx: TaskContext, status: str = "succeeded") -> None:
    async with ctx.session_factory() as session:
        await tasks.finish(session, ctx.task.id, status=status)
        await session.commit()


async def _row(engine: AsyncEngine, task_id: int) -> Task:
    async with make_session_factory(engine)() as session:
        row = await tasks.get(session, task_id)
    assert row is not None
    return row


async def _ended(engine: AsyncEngine, task_id: int) -> Task:
    """等到任务有了终态。"""
    async with asyncio.timeout(10):
        while True:
            row = await _row(engine, task_id)
            if row.status not in tasks.OPEN:
                return row
            await asyncio.sleep(0.02)


class Finishes:
    kind = "chat"

    def __init__(self) -> None:
        self.started: list[int] = []

    async def run(self, ctx: TaskContext) -> None:
        self.started.append(ctx.task.id)
        await _finish(ctx)


class Stuck:
    """一直跑不完；被取消时照真实处理器的做法给自己收尾（收尾也要花一点时间）。"""

    kind = "chat"

    def __init__(self) -> None:
        self.started: list[int] = []
        self.release = asyncio.Event()

    async def run(self, ctx: TaskContext) -> None:
        self.started.append(ctx.task.id)
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.3)
            await _finish(ctx, "cancelled")
            raise


async def test_a_task_still_running_at_the_stop_deadline_is_cancelled_and_closed(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """停机时限到了还没跑完：取消它、等它收完尾再退出，不会一直挂着，也不把任务丢在进行中。"""
    bot = await seed_standard(db_session)
    handler = Stuck()
    service = WorkerService(port=0, handlers={"chat": handler}, stop_grace_seconds=0.2)
    runner = await _started(service)
    try:
        queued = [await _queue(db_session, bot, key) for key in ("a", "b")]
        await _until(lambda: len(handler.started) == 2, "两条任务没有都开跑")
        service.request_stop("test")
        await asyncio.wait({runner}, timeout=5)
        assert runner.done(), "停机时限过了，进程还没退出"
        assert [(await _row(db_engine, i)).status for i in queued] == ["cancelled"] * 2
    finally:
        handler.release.set()
        await _stopped(service, runner)
    instance = (await db_session.execute(select(ProcessInstance))).scalar_one()
    assert instance.stopped_at is not None


class Watches:
    """后台观察任务：挂着一条流，直到被要求交接。"""

    kind = "background_watch"

    def __init__(self) -> None:
        self.started: list[int] = []

    async def run(self, ctx: TaskContext) -> None:
        self.started.append(ctx.task.id)
        await ctx.cancel_event.wait()
        await _finish(ctx)


async def test_background_watches_do_not_take_the_slots_of_conversations(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """观察任务一挂几小时：比名额还多的观察任务都挂着，新来的对话照样马上有人接。"""
    bot = await seed_standard(db_session)
    watches, chat = Watches(), Finishes()
    # 普通车道只有一个名额。
    service = WorkerService(
        port=0,
        handlers={"background_watch": watches, "chat": chat},
        max_concurrent_override=2,
        fast_slots_override=1,
    )
    runner = await _started(service)
    try:
        watching = [
            await _queue(db_session, bot, key, kind="background_watch") for key in ("w1", "w2")
        ]
        await _until(lambda: len(watches.started) == 2, "观察任务占了名额，第二个没有被接走")
        message = await _queue(db_session, bot, "a")
        await _until(lambda: chat.started == [message], "名额被观察任务占满，对话没有被接走")
        assert (await _ended(db_engine, message)).status == "succeeded"
        assert [(await _row(db_engine, i)).status for i in watching] == ["running", "running"]
    finally:
        await _stopped(service, runner)


@pytest.fixture
async def proxy(
    migrated_database: str, runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DatabaseProxy]:
    """worker 经可掐断的代理连测试库，用例自己直连。"""
    async with database_proxy(migrated_database) as proxy:
        monkeypatch.setenv("DATABASE_URL", proxy.url)
        reset_settings_cache()
        yield proxy


async def test_claiming_goes_on_after_the_database_was_unreachable(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    proxy: DatabaseProxy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认领时语句出错、或库断开一直连不上：隔一会儿再试、不空转；库回来以后两条车道都接着认领。"""
    bot = await seed_standard(db_session)
    poll = 0.1
    failed: dict[str, list[float]] = {"normal": [], "fast": []}
    real_claim = tasks.claim

    async def recording_claim(session: AsyncSession, *, lane: str, instance_id: str) -> Task | None:
        try:
            if not failed[lane]:  # 连得上、但这条语句被库中止了：和连不上是两类异常
                raise sa_exc.OperationalError("SELECT 1", {}, Exception("canceling statement"))
            return await real_claim(session, lane=lane, instance_id=instance_id)
        except Exception:
            failed[lane].append(asyncio.get_running_loop().time())
            raise

    monkeypatch.setattr(tasks, "claim", recording_claim)
    handler = Finishes()
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        poll_interval=poll,
        max_concurrent_override=2,
        fast_slots_override=1,
    )
    runner = await _started(service)
    try:
        await proxy.cut()
        await _until(
            lambda: all(len(times) >= 4 for times in failed.values()),
            "认领失败一次之后就没有再试",
        )
        for times in failed.values():
            gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
            assert min(gaps) >= poll * 0.9
        await proxy.restore()
        queued = [await _queue(db_session, bot, lane, lane=lane) for lane in ("normal", "fast")]
        for task_id in queued:
            assert (await _ended(db_engine, task_id)).status == "succeeded"
        assert sorted(handler.started) == queued
    finally:
        await _stopped(service, runner)


class QuotesTheMessage:
    kind = "chat"

    async def run(self, ctx: TaskContext) -> None:
        raise ValueError(f"bad value: {SECRET}")


async def _crash_logs(
    engine: AsyncEngine, session: AsyncSession, bot: Bot
) -> tuple[dict[str, Any], str]:
    """这位员工的一条任务崩了：返回那一行崩溃日志，和进程写出的全部日志。"""
    service = WorkerService(port=0, handlers={"chat": QuotesTheMessage()})
    runner = await _started(service)
    out = io.StringIO()
    # 服务启动时把日志配到了 stdout：改写到内存里，读到的就是真实格式的日志。
    configure_logging(service="worker", instance="w", stream=out)
    try:
        assert (await _ended(engine, await _queue(session, bot, "a"))).status == "failed"
    finally:
        await _stopped(service, runner)
        structlog.reset_defaults()
    text = out.getvalue()
    lines = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    [crash] = [line for line in lines if line["event"] == "task_handler_crashed"]
    return crash, text


@pytest.mark.usefixtures("assistant_master")
async def test_a_crashed_assistant_task_logs_the_error_without_its_text(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """个人助理的任务出错：日志里有异常类型和位置，没有异常里夹带的聊天内容。"""
    assistant, _ = await seed_assistant(db_session)
    crash, text = await _crash_logs(db_engine, db_session, assistant)
    assert crash["exception"].startswith("ValueError\n") and "in run" in crash["exception"]
    assert SECRET not in text


async def test_a_crashed_task_of_an_ordinary_employee_logs_the_full_error(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    crash, _ = await _crash_logs(db_engine, db_session, await seed_standard(db_session))
    assert f"ValueError: bad value: {SECRET}" in crash["exception"]
