import asyncio
import contextlib
import io
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs

from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Bot, ProcessInstance, Task, User
from coreman.core.db.session import make_session_factory
from coreman.core.logging import configure_logging, get_logger
from coreman.core.settings_store import SettingsStore
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.service import POOL_TOTAL_MAX, WorkerService, pool_limits
from tests.integration.worker_helpers import build_ctx


class RecordingHandler:
    kind = "chat"

    def __init__(self, hold: float = 0.0, *, release: asyncio.Event | None = None) -> None:
        # 给了 release 就一直跑到它被 set（hold 仍是下限），用例据此精确决定任务何时结束。
        self.hold, self.release, self.started, self.cancelled = hold, release, [], []
        # 每开始一个任务 set 一次：用例等它，而不是赌固定 sleep 够认领加启动。
        self.task_started = asyncio.Event()

    def _holding(self, deadline: float) -> bool:
        if asyncio.get_running_loop().time() < deadline:
            return True
        return self.release is not None and not self.release.is_set()

    async def run(self, ctx: TaskContext) -> None:
        self.started.append(ctx.task.id)
        self.task_started.set()
        deadline = asyncio.get_running_loop().time() + self.hold
        while self._holding(deadline):
            if ctx.cancel_event.is_set():
                self.cancelled.append((ctx.task.id, ctx.cancel_reason))
                async with ctx.session_factory() as s:
                    await tasks.finish(
                        s, ctx.task.id, status="cancelled", error_code=ctx.cancel_reason
                    )
                    await s.commit()
                return
            await asyncio.sleep(0.05)
        async with ctx.session_factory() as s:
            await tasks.finish(s, ctx.task.id, status="succeeded", result={"ok": True})
            await s.commit()


async def _bot(session: AsyncSession) -> Bot:
    u = User(login_name="c", display_name="c")
    session.add(u)
    await session.flush()
    # bot_key 有 ck_bots_bot_key 约束（至少两个字符），单个 "b" 进不去。
    b = Bot(
        bot_key="b1",
        platform="wecom",
        name="b",
        created_by=u.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    session.add(b)
    await session.commit()
    return b


async def _until(predicate: Callable[[], bool], failure: str) -> None:
    try:
        async with asyncio.timeout(10):
            while not predicate():  # noqa: ASYNC110 ready / draining 是服务暴露的布尔标志
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(failure) from None


async def _run_service(service: WorkerService) -> asyncio.Task[None]:
    t = asyncio.create_task(service.run())
    await _until(lambda: service.ready, "worker 未就绪")
    return t


async def test_claims_via_notify_respects_slots_and_cancels(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    handler = RecordingHandler(hold=1.0)
    service = WorkerService(
        port=0, handlers={"chat": handler}, max_concurrent_override=2, fast_slots_override=1
    )
    runner = await _run_service(service)
    try:
        inst = (await db_session.execute(select(ProcessInstance))).scalar_one()
        assert inst.service == "worker" and inst.capacity == 2
        ids = []
        for i in range(3):
            t = await tasks.enqueue(
                db_session,
                NewTask(bot_id=bot.id, kind="chat", payload={"i": i}, session_key=str(i)),
            )
            assert t
            ids.append(t.id)
        await db_session.commit()
        await asyncio.sleep(0.5)
        assert sorted(handler.started) == ids[:1]  # normal 槽 = 2 - 1 = 1
        assert await tasks.request_cancel(db_session, ids[0], "user_stop") is True
        await db_session.commit()
        await asyncio.sleep(0.5)
        assert handler.cancelled and handler.cancelled[0] == (ids[0], "user_stop")
        await asyncio.sleep(1.5)
        assert sorted(handler.started) == ids
        fast = await tasks.enqueue(
            db_session,
            NewTask(bot_id=bot.id, kind="chat", lane="fast", payload={}, session_key="f"),
        )
        await db_session.commit()
        await asyncio.sleep(0.5)
        assert fast and fast.id in handler.started
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with make_session_factory(db_engine)() as s:
        inst = (await s.execute(select(ProcessInstance))).scalar_one()
        assert inst.stopped_at is not None
        rows = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
        assert [r.status for r in rows] == ["cancelled", "succeeded", "succeeded", "succeeded"]


async def test_drain_stops_claiming_and_waits(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    # 兜底轮询拉长到用例跑不到的时长：认领只由入队通知和任务结束触发，排空生效前后
    # 不会恰好有一轮定时认领在飞。
    service = WorkerService(
        port=0, handlers={"chat": handler}, heartbeat_seconds=0.2, poll_interval=60.0
    )
    runner = await _run_service(service)
    try:
        running = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        await db_session.commit()
        await asyncio.wait_for(handler.task_started.wait(), 10)
        assert running and handler.started == [running.id]
        assert await instances.request_drain(db_session, service.instance_id) is True
        await db_session.commit()
        await _until(lambda: service.draining, "worker 没有察觉排空请求")
        later = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="b")
        )
        await db_session.commit()
        assert not runner.done()  # 在途任务还没跑完，排空不能先退出
        release.set()
        await asyncio.wait_for(runner, 10)  # 排空后自行退出
        assert later and later.id not in handler.started
    finally:
        if not runner.done():
            service.request_stop("test")
            await asyncio.wait_for(runner, 10)
    async with make_session_factory(db_engine)() as s:
        row = await tasks.get(s, running.id)
        assert row and row.status == "succeeded"
        pending = await tasks.get(s, later.id)
        assert pending and pending.status == "queued"


async def test_queued_notice_survives_a_claim_in_flight_on_the_other_lane(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """normal 车道的认领语句还没返回（快照早于入队）时，fast 车道先被这次入队叫醒。

    两条车道若直接共用监听器上 tasks_queued 的同一个事件，fast 醒来就把它清掉了，normal 认领
    落空、回去等待时再也看不到这次入队，只能干等兜底轮询。兜底轮询拉长到用例跑不到的时长，
    任务仍须立刻被认领。
    """
    bot = await _bot(db_session)
    real_claim = tasks.claim
    normal_in_flight, release_normal, fast_woke = asyncio.Event(), asyncio.Event(), asyncio.Event()
    queued = False

    async def gated_claim(session: AsyncSession, *, lane: str, instance_id: str) -> Task | None:
        if lane == "fast" and queued:
            fast_woke.set()
        claimed = await real_claim(session, lane=lane, instance_id=instance_id)
        if lane == "normal" and not release_normal.is_set():
            # 已经查过一遍、没看到后面才入队的任务，停在这里模拟语句还没返回。
            normal_in_flight.set()
            await release_normal.wait()
        return claimed

    monkeypatch.setattr(tasks, "claim", gated_claim)
    handler = RecordingHandler()
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        poll_interval=60.0,
        max_concurrent_override=2,
        fast_slots_override=1,
    )
    runner = await _run_service(service)
    try:
        await asyncio.wait_for(normal_in_flight.wait(), 10)
        task = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        queued = True  # 通知随提交发出，所以在提交之前置位
        await db_session.commit()
        await asyncio.wait_for(fast_woke.wait(), 10)
        release_normal.set()
        await asyncio.wait_for(handler.task_started.wait(), 10)
        assert task and handler.started == [task.id]
    finally:
        release_normal.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)


async def test_unknown_kind_and_handler_crash_are_recorded(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)

    class Boom:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            raise RuntimeError("boom")

    service = WorkerService(port=0, handlers={"chat": Boom()})
    runner = await _run_service(service)
    try:
        a = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        b = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="cron_run", payload={}, session_key="b")
        )
        await db_session.commit()
        await asyncio.sleep(0.8)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with make_session_factory(db_engine)() as s:
        assert a and b
        ra, rb = await tasks.get(s, a.id), await tasks.get(s, b.id)
        assert (
            ra
            and ra.status == "failed"
            and ra.error_code == "RuntimeError"
            and "boom" in (ra.error_message or "")
        )
        assert rb and rb.status == "failed" and rb.error_code == "unknown_kind"
        assert datetime.now(UTC) > ra.finished_at


async def test_handler_crash_after_open_closes_the_running_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    from coreman.core.chat import chat_logs
    from coreman.core.chat.chat_logs import ChatLogEntry
    from coreman.core.db.models import ChatLog

    bot = await _bot(db_session)

    class OpensThenCrashes:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            async with ctx.session_factory() as session:
                await chat_logs.open_turn(
                    session,
                    ChatLogEntry(
                        bot_id=bot.id,
                        bot_key=bot.bot_key,
                        platform="wecom",
                        chat_type="group",
                        message_type="text",
                        status="running",
                        request_at=datetime.now(UTC),
                        task_id=ctx.task.id,
                        message_content="开流之后崩了",
                    ),
                )
                await session.commit()
            raise RuntimeError("boom")

    service = WorkerService(port=0, handlers={"chat": OpensThenCrashes()})
    runner = await _run_service(service)
    try:
        task = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        await db_session.commit()
        assert task
        factory = make_session_factory(db_engine)
        for _ in range(100):
            async with factory() as s:
                row = await tasks.get(s, task.id)
                if row and row.status not in tasks.OPEN:
                    break
            await asyncio.sleep(0.05)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with factory() as s:
        log = await s.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.status == "error" and log.error_code == "RuntimeError"
    assert log.message_content == "开流之后崩了" and log.latency_ms is not None


async def _crash_after_writing(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    written: str,
    *,
    reply_context: dict[str, object] | None = None,
    bot: Bot | None = None,
):  # type: ignore[no-untyped-def]
    """处理器开了流、写出 `written` 之后崩了；返回任务编号和补上终态的那条流。"""
    from coreman.core.bus import streams
    from coreman.core.db.models import TaskStream

    bot = bot or await _bot(db_session)

    class WritesThenCrashes:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            async with ctx.session_factory() as session:
                await streams.create(
                    session,
                    task_id=ctx.task.id,
                    bot_id=bot.id,
                    platform="wecom",
                    stream_id=f"s-{ctx.task.id}",
                    reply_context=reply_context or {},
                    lease_generation=1,
                    running_since=datetime.now(UTC),
                )
                if written:
                    await streams.update(session, ctx.task.id, pending_text=written)
                await session.commit()
            raise RuntimeError("boom")

    service = WorkerService(port=0, handlers={"chat": WritesThenCrashes()})
    runner = await _run_service(service)
    factory = make_session_factory(db_engine)
    try:
        task = await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
        )
        await db_session.commit()
        assert task
        for _ in range(200):
            async with factory() as s:
                row = await tasks.get(s, task.id)
                if row and row.status not in tasks.OPEN:
                    break
            await asyncio.sleep(0.05)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with factory() as s:
        row = await tasks.get(s, task.id)
        stream = await s.get(TaskStream, task.id)
    assert row and row.status == "failed" and row.error_code == "RuntimeError"
    assert stream is not None and stream.is_complete
    return task.id, stream


async def test_handler_crash_after_open_keeps_what_was_written_and_names_the_task(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """开流之后崩了：终稿会换掉卡片上的正文，所以已经写出的内容照留，说明接在后面。"""
    from coreman.core.i18n.messages import msg

    task_id, stream = await _crash_after_writing(db_engine, db_session, "已经写出的半截回复\n")
    notice = msg("task_crashed", task_id=task_id)
    assert stream.final_text == f"已经写出的半截回复\n\n{notice}"
    # 是平台自己出的错：不套「AI 连接出现错误（运行时 ?），请稍后再试」。
    assert "?" not in stream.final_text and "请稍后再试" not in stream.final_text
    assert "连接出现错误" not in stream.final_text and str(task_id) in notice


async def test_handler_crash_after_open_before_any_text_only_says_what_happened(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    from coreman.core.i18n.messages import msg

    task_id, stream = await _crash_after_writing(db_engine, db_session, "")
    assert stream.final_text == msg("task_crashed", task_id=task_id)
    assert "?" not in stream.final_text and "请稍后再试" not in stream.final_text


async def test_crash_does_not_post_the_half_written_text_of_a_final_only_round(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """旁听、调度这类只发终稿的轮次：半截内容没有给人看过（调度的还是内部决定），不带出去。"""
    from coreman.core.i18n.messages import msg

    task_id, stream = await _crash_after_writing(
        db_engine, db_session, '{"action": "assign"', reply_context={"_observe": True}
    )
    assert stream.final_text == msg("task_crashed", task_id=task_id)


async def test_crash_keeps_the_readable_text_of_a_personal_assistant(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, assistant_master
) -> None:  # type: ignore[no-untyped-def]
    """个人助理写到一半的正文在库里是密文：留下来的是还原后的内容，不是密文串。"""
    from coreman.core.i18n.messages import msg
    from tests.integration.assistant_helpers import SECRET, raw, seed_assistant

    bot, _ = await seed_assistant(db_session)
    task_id, stream = await _crash_after_writing(db_engine, db_session, SECRET, bot=bot)
    assert stream.final_text == f"{SECRET}\n\n{msg('task_crashed', task_id=task_id)}"
    stored = await raw(
        db_session, "SELECT final_text FROM task_streams WHERE task_id = :id", id=task_id
    )
    assert SECRET not in stored


# 心跳循环每一轮先写一条实例心跳，再写任务心跳：用例按前者把语句切成一轮一轮。
ROUND_SQL = "UPDATE process_instances SET"
HEARTBEAT_SQL = "UPDATE tasks SET heartbeat_at=now() WHERE"


def _watch_sql(service: WorkerService) -> list[str]:
    """记下服务自己的连接池上发出的每条语句。服务就绪后再挂：池是启动时按并发数定的。"""
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen.append(statement)

    sa_event.listen(service._engine.sync_engine, "before_cursor_execute", record)
    return seen


def _beats_per_round(statements: list[str]) -> list[int]:
    """每一轮心跳里发了几条任务心跳语句。"""
    rounds: list[int] = []
    for statement in statements:
        if statement.startswith(ROUND_SQL):
            rounds.append(0)
        elif rounds and statement.startswith(HEARTBEAT_SQL):
            rounds[-1] += 1
    return rounds


async def _enqueue(session: AsyncSession, bot: Bot, count: int) -> list[int]:
    ids = []
    for i in range(count):
        task = await tasks.enqueue(
            session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key=f"k{i}")
        )
        assert task
        ids.append(task.id)
    await session.commit()
    return ids


async def _heartbeats(engine: AsyncEngine, ids: list[int]) -> list[datetime]:
    async with make_session_factory(engine)() as s:
        rows = await s.execute(select(Task.id, Task.heartbeat_at).where(Task.id.in_(ids)))
        found = {row[0]: row[1] for row in rows}
    return [found[i] for i in ids]


async def _until_beaten(engine: AsyncEngine, task_id: int, after: datetime) -> None:
    """等这个任务的心跳被再写一次。"""
    for _ in range(200):
        if (await _heartbeats(engine, [task_id]))[0] > after:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("任务心跳没有再被写入")


def _log_lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """服务写到标准输出的结构化日志。"""
    lines = []
    for raw in capsys.readouterr().out.splitlines():
        with contextlib.suppress(ValueError):
            lines.append(json.loads(raw))
    return [line for line in lines if isinstance(line, dict)]


async def test_heartbeat_round_is_one_statement_for_all_running_tasks(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """一轮心跳只发一条任务心跳语句，不随在跑任务数增加；这一条把每个任务的心跳都写了。

    逐个任务各开会话、各提交一次的话，库慢或连接池吃紧时一轮就可能拖过失联判定的 60 秒。
    """
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        heartbeat_seconds=0.2,
        max_concurrent_override=5,
        fast_slots_override=0,
    )
    runner = await _run_service(service)
    statements = _watch_sql(service)
    try:
        ids = await _enqueue(db_session, bot, 5)
        await _until(lambda: len(handler.started) == 5, "5 个任务没有都跑起来")
        mark = len(statements)
        before = await _heartbeats(db_engine, ids)
        # 多等一轮：最后一轮可能才发了开头那条实例心跳，不算数。
        await _until(lambda: len(_beats_per_round(statements[mark:])) >= 4, "心跳循环没有转")
        rounds = _beats_per_round(statements[mark:])[:-1]
        after = await _heartbeats(db_engine, ids)
    finally:
        release.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert rounds == [1] * len(rounds), rounds
    assert all(later > earlier for earlier, later in zip(before, after, strict=True))


async def test_heartbeat_round_gives_each_task_its_own_verdict(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """没有取消通知可依靠时，每个任务仍从心跳里得到自己的结论：被请求取消的按原因取消，
    行被别人结掉或已不存在的按失联停手；其余任务不受牵连，心跳照写。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        heartbeat_seconds=0.2,
        max_concurrent_override=4,
        fast_slots_override=0,
    )
    runner = await _run_service(service)
    try:
        healthy, stopped, reaped, deleted = await _enqueue(db_session, bot, 4)
        await _until(lambda: len(handler.started) == 4, "4 个任务没有都跑起来")
        # 直接改行、不发 task_cancel 通知：只有心跳能把它带给任务。
        await db_session.execute(
            update(Task)
            .where(Task.id == stopped)
            .values(cancel_requested_at=func.now(), cancel_reason="user_stop")
        )
        await tasks.finish(db_session, reaped, status="failed", error_code=tasks.LOST_ERROR_CODE)
        await db_session.execute(delete(Task).where(Task.id == deleted))
        await db_session.commit()
        await _until(lambda: len(handler.cancelled) == 3, "心跳没有把取消和失联带给任务")
        (seen,) = await _heartbeats(db_engine, [healthy])
        await _until_beaten(db_engine, healthy, seen)
    finally:
        release.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert sorted(handler.cancelled) == sorted(
        [(stopped, "user_stop"), (reaped, "reaper"), (deleted, "reaper")]
    )
    async with make_session_factory(db_engine)() as s:
        row = await tasks.get(s, healthy)
    assert row and row.status == "succeeded"


async def test_row_locked_elsewhere_does_not_hold_up_other_heartbeats(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """别的事务锁着一个任务的行时，这一轮只是不写它：别的任务心跳照常，它也不会被当成失联；
    锁放开后它的心跳接着写。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        heartbeat_seconds=0.2,
        max_concurrent_override=2,
        fast_slots_override=0,
    )
    runner = await _run_service(service)
    try:
        held, free = await _enqueue(db_session, bot, 2)
        await _until(lambda: len(handler.started) == 2, "2 个任务没有都跑起来")
        await db_session.execute(select(Task.id).where(Task.id == held).with_for_update())
        frozen, seen = await _heartbeats(db_engine, [held, free])
        # 等两次：不论两个任务在一轮里谁先谁后，另一个任务的心跳都没有被锁着的那一行卡住。
        await _until_beaten(db_engine, free, seen)
        (seen,) = await _heartbeats(db_engine, [free])
        await _until_beaten(db_engine, free, seen)
        assert await _heartbeats(db_engine, [held]) == [frozen]
        await db_session.rollback()
        await _until_beaten(db_engine, held, frozen)
    finally:
        await db_session.rollback()
        release.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert handler.cancelled == []


async def test_failed_heartbeat_round_logs_the_error_type_and_is_retried(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings,
    capsys: pytest.CaptureFixture[str],
) -> None:  # type: ignore[no-untyped-def]
    """任务心跳写不进去：日志里要有异常类型，任务不因此被取消，下一轮照常再写。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    service = WorkerService(port=0, handlers={"chat": handler}, heartbeat_seconds=0.2)
    runner = await _run_service(service)
    blips: list[str] = []
    failing = True

    def blip(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if failing and statement.startswith(HEARTBEAT_SQL):
            blips.append(statement)
            raise RuntimeError("db blip")

    sa_event.listen(service._engine.sync_engine, "before_cursor_execute", blip)
    try:
        (task_id,) = await _enqueue(db_session, bot, 1)
        await _until(lambda: handler.started == [task_id], "任务没有跑起来")
        (before,) = await _heartbeats(db_engine, [task_id])
        await _until(lambda: len(blips) >= 2, "心跳循环没有转")
        assert await _heartbeats(db_engine, [task_id]) == [before]
        failing = False
        await _until_beaten(db_engine, task_id, before)
    finally:
        release.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    failures = [line for line in _log_lines(capsys) if line["event"] == "task_heartbeat_failed"]
    assert failures and all(line.get("error") == "RuntimeError" for line in failures), failures
    assert handler.cancelled == []


def test_pool_grows_with_concurrency_within_bounds() -> None:
    """连接池随并发数变大；不小于其它进程用的 5 + 5，并发调到最高也不超过封顶。"""
    totals = [sum(pool_limits(n)) for n in (1, 10, 20, 30, 50, 100, 500)]
    assert totals == sorted(totals) and totals[0] < totals[-1]
    assert pool_limits(1) == pool_limits(10) == (5, 5)
    assert pool_limits(30) == (10, 10)
    assert pool_limits(50) == pool_limits(500) == (15, 15)
    assert totals[-1] == POOL_TOTAL_MAX


@pytest.mark.parametrize(("stored", "expected"), [(None, (10, 10)), (50, (15, 15))])
async def test_pool_is_sized_from_stored_concurrency_and_reported_at_start(
    db_engine: AsyncEngine,
    runtime_settings,
    capsys: pytest.CaptureFixture[str],
    stored: int | None,
    expected: tuple[int, int],
) -> None:  # type: ignore[no-untyped-def]
    """并发数存在库里：进程启动时读出来定连接池，会话走的就是这只池，启动日志写明实际大小。"""
    if stored is not None:
        await SettingsStore(make_session_factory(db_engine)).set("max_concurrent_tasks", stored)
    service = WorkerService(port=0, handlers={})
    runner = await _run_service(service)
    try:
        pool = service._engine.pool
        assert (pool.size(), pool._max_overflow) == expected  # type: ignore[attr-defined]
        async with service._factory() as s:
            assert s.bind is service._engine
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    (line,) = [line for line in _log_lines(capsys) if line["event"] == "db_pool_sized"]
    assert (line["pool_size"], line["max_overflow"]) == expected
    assert line["max_concurrent_tasks"] == (stored or 30)


async def test_a_crashed_task_runner_is_logged_with_its_type_and_location(
    runtime_settings,
) -> None:  # type: ignore[no-untyped-def]
    """`_run` 自己崩了（兜底里再出错）：日志要有异常类型与调用栈，消息文本不进日志。"""
    text = "message body 3a9f"

    async def runner() -> None:
        raise RuntimeError(f"fail while failing: {text}")

    service = WorkerService(port=0, handlers={})
    run = asyncio.create_task(runner())
    await asyncio.wait({run})
    with capture_logs() as logs:
        service._on_task_done(7, run)
    (entry,) = [e for e in logs if e["event"] == "task_runner_crashed"]
    assert (entry["log_level"], entry["task_id"], entry["error"]) == ("error", 7, "RuntimeError")
    assert entry["exception"].startswith("RuntimeError\n") and "in runner" in entry["exception"]
    assert text not in json.dumps(entry)


class _Boom:
    kind = "chat"

    async def run(self, ctx: TaskContext) -> None:
        raise RuntimeError("boom")


async def _crash_before_any_reply(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    *,
    platform: str = "wecom",
    reply_context: dict[str, str] | None = None,
    inbound: bool = True,
    origin: str | None = None,
):  # type: ignore[no-untyped-def]
    """一条消息排出的任务，处理器在开流之前就崩了；返回任务和它留下的出站项。"""
    from coreman.core.db.models import InboundEvent, OutboxItem

    bot = await _bot(db_session)
    bot.platform = platform
    event_id = None
    if inbound:
        event = InboundEvent(
            bot_id=bot.id,
            platform=platform,
            platform_msg_id="m1",
            kind="message",
            chat_type="group",
            chat_id="chat-1",
            payload={},
            reply_context=reply_context or {},
        )
        db_session.add(event)
        await db_session.flush()
        event_id = event.id
    await db_session.commit()
    service = WorkerService(port=0, handlers={"chat": _Boom()})
    runner = await _run_service(service)
    factory = make_session_factory(db_engine)
    try:
        task = await tasks.enqueue(
            db_session,
            NewTask(
                bot_id=bot.id,
                kind="chat",
                payload={"origin": origin} if origin else {},
                session_key="chat-1",
                inbound_event_id=event_id,
            ),
        )
        await db_session.commit()
        assert task
        for _ in range(200):
            async with factory() as s:
                row = await tasks.get(s, task.id)
                if row and row.status not in tasks.OPEN:
                    break
            await asyncio.sleep(0.05)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with factory() as s:
        row = await tasks.get(s, task.id)
        items = (await s.scalars(select(OutboxItem).where(OutboxItem.bot_id == bot.id))).all()
    assert row and row.status == "failed" and row.error_code == "RuntimeError"
    return row, items


async def test_handler_crash_before_any_reply_tells_the_asker(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    from coreman.core.i18n.messages import msg

    task, items = await _crash_before_any_reply(db_engine, db_session)
    assert [(i.kind, i.dedupe_key, i.target) for i in items] == [
        ("send", f"{task.id}:send:crashed", {"chat_id": "chat-1"})
    ]
    assert items[0].payload == {"markdown": msg("task_crashed", task_id=task.id)}
    assert str(task.id) in items[0].payload["markdown"]


async def test_crash_notice_quotes_the_message_on_feishu(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    from coreman.core.i18n.messages import msg

    task, items = await _crash_before_any_reply(
        db_engine, db_session, platform="feishu", reply_context={"message_id": "om_1"}
    )
    assert [i.target for i in items] == [{"chat_id": "chat-1", "message_id": "om_1"}]
    assert items[0].payload == {"text": msg("task_crashed", task_id=task.id), "_reply": True}


async def test_crash_stays_silent_when_nobody_asked(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """平台安排的一轮（旁听、调度、告警等带 origin）没有人在等这一句。"""
    _, items = await _crash_before_any_reply(db_engine, db_session, origin="observe")
    assert items == []


async def test_crash_stays_silent_without_an_inbound_message(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    _, items = await _crash_before_any_reply(db_engine, db_session, inbound=False)
    assert items == []


async def test_task_logs_carry_its_ids_before_any_stream_and_concurrent_tasks_do_not_mix(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """开流之前、不经 `ctx.log` 打出的日志也带任务号与员工 id；同时在跑的两个任务各带各的。"""
    bot = await _bot(db_session)
    plain = get_logger("tests.worker.plain")  # 自己什么都没绑：这两个字段只能来自日志上下文
    both_running = asyncio.Event()
    running: list[int] = []

    class LogsBeforeStream:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            plain.info("before_stream", own=ctx.task.id)
            running.append(ctx.task.id)
            if len(running) == 2:
                both_running.set()
            # 等到另一个任务也跑起来再打第二行：两个任务的上下文此时同时存在。
            await asyncio.wait_for(both_running.wait(), 10)
            plain.info("while_the_other_runs", own=ctx.task.id)
            async with ctx.session_factory() as s:
                await tasks.finish(s, ctx.task.id, status="succeeded", result={})
                await s.commit()

    service = WorkerService(
        port=0,
        handlers={"chat": LogsBeforeStream()},
        max_concurrent_override=4,
        fast_slots_override=0,
    )
    runner = await _run_service(service)
    out = io.StringIO()
    # 服务启动时把日志配到了 stdout：改写到内存里，下面按行读真实格式的日志。
    configure_logging(service="worker", instance="w", stream=out)
    factory = make_session_factory(db_engine)
    try:
        ids = []
        for key in ("a", "b"):
            queued = await tasks.enqueue(
                db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key=key)
            )
            assert queued
            ids.append(queued.id)
        await db_session.commit()
        for _ in range(200):
            async with factory() as s:
                rows = [await tasks.get(s, task_id) for task_id in ids]
            if all(row and row.status not in tasks.OPEN for row in rows):
                break
            await asyncio.sleep(0.05)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
        structlog.reset_defaults()
    assert [row.status for row in rows if row] == ["succeeded", "succeeded"]
    lines = [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
    for event in ("before_stream", "while_the_other_runs"):
        seen = [line for line in lines if line["event"] == event]
        assert sorted(line["own"] for line in seen) == ids
        assert [(line.get("task_id"), line.get("bot_id")) for line in seen] == [
            (line["own"], str(bot.id)) for line in seen
        ]


async def test_task_log_context_is_cleared_before_the_next_task_in_the_same_coroutine(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """任务结束（跑完或崩了）就清掉它的任务号、员工 id 和流 id：同一个协程里接着处理的下一个
    任务不会带着上一个的字段，全部结束后也不残留。"""
    bot = await _bot(db_session)
    at_start: dict[int, dict[str, object]] = {}
    after_open: dict[int, dict[str, object]] = {}

    class OpensStream:
        kind = "chat"

        async def run(self, ctx: TaskContext) -> None:
            at_start[ctx.task.id] = structlog.contextvars.get_contextvars()
            ctx.bind_stream(f"stream-{ctx.task.id}")
            after_open[ctx.task.id] = structlog.contextvars.get_contextvars()
            if ctx.task.session_key == "crashes":
                raise RuntimeError("boom")
            async with ctx.session_factory() as s:
                await tasks.finish(s, ctx.task.id, status="succeeded", result={})
                await s.commit()

    service = WorkerService(port=0, handlers={"chat": OpensStream()})
    try:
        ids = []
        for key in ("finishes", "crashes", "finishes-too"):
            queued = await tasks.enqueue(
                db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key=key)
            )
            await db_session.commit()
            assert queued
            ids.append(queued.id)
            await service._run(build_ctx(db_engine, queued))
            assert structlog.contextvars.get_contextvars() == {}
    finally:
        await service._engine.dispose()
    own = [{"task_id": task_id, "bot_id": str(bot.id)} for task_id in ids]
    assert [at_start[task_id] for task_id in ids] == own
    assert [after_open[task_id] for task_id in ids] == [
        {**fields, "stream_id": f"stream-{fields['task_id']}"} for fields in own
    ]
