"""没有人在对话里等着的轮次：定时执行、个人助理的平台轮次、后台观察任务，各自怎么收尾。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.kinds import SUBTASK_KIND
from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import (
    Announcement,
    Bot,
    ChatLog,
    CronJob,
    CronRun,
    OutboxItem,
    RelayServer,
    Task,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.assistant_jobs import AssistantSubtaskHandler
from coreman.runtime.worker.background_watch import DRAIN_REASON
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.cron_handler import CronRunHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_relay import FakeRelay
from tests.integration.job_helpers import round_task, spawned
from tests.integration.test_assistant_platform_turn_handler import assistant, streams_of
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.test_worker_service import RecordingHandler, _bot, _run_service
from tests.integration.worker_helpers import build_ctx

# ---- 定时执行 ---------------------------------------------------------------


async def due_run(engine: AsyncEngine, session: AsyncSession) -> tuple[CronJob, Task]:
    """一个每分钟跑的定时任务，到点的那次执行已被认领。"""
    now = datetime.now(UTC)
    row = await job(session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(engine), now)
    task = await claim(session)
    await session.refresh(row)
    return row, task


async def execute(engine: AsyncEngine, task: Task, relay: FakeRelay) -> None:
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await CronRunHandler().run(ctx)
    await ctx.chat_logs.drain(5)


async def test_a_failed_log_write_is_made_up_after_the_run(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """收尾事务里对话记录没写进去：执行照样结束，记录随后补上回复与用量，不停在进行中。"""
    _, task = await due_run(db_engine, db_session)
    failed: list[str] = []

    def once(_conn: Any, _cur: Any, statement: str, *_rest: Any) -> None:
        if statement.startswith("UPDATE chat_logs") and not failed:
            failed.append(statement)
            raise OperationalError(statement, {}, Exception("connection hiccup"))

    event.listen(db_engine.sync_engine, "before_cursor_execute", once)
    try:
        await execute(db_engine, task, FakeRelay("normal"))
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", once)
    assert failed
    run = await db_session.scalar(select(CronRun))
    assert run is not None and run.status == "success"
    (row,) = await db_session.scalars(select(ChatLog).where(ChatLog.task_id == task.id))
    assert row.status == "success" and row.response_at is not None
    assert row.response_content == run.reply == "你好，世界\n\n。"
    assert row.input_tokens == run.input_tokens == 100


async def test_running_the_same_occurrence_again_does_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """每分钟跑的任务跑完仍是启用的：同一次执行再跑一遍，不叫模型也不再推送。"""
    row, task = await due_run(db_engine, db_session)
    relay = FakeRelay("normal")
    await execute(db_engine, task, relay)
    await execute(db_engine, task, relay)
    await db_session.refresh(row)
    assert row.enabled and row.last_status == "success"
    assert len(relay.requests) == 1
    assert await db_session.scalar(select(func.count()).select_from(OutboxItem)) == 1


@pytest.mark.parametrize("lost", ["job_moved_on", "run_closed"])
async def test_an_occurrence_that_is_no_longer_ours_never_calls_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession, lost: str
) -> None:
    """任务已在跑另一次执行，或这次的执行记录已被结掉：两样各自都足以拦下。"""
    row, task = await due_run(db_engine, db_session)
    if lost == "job_moved_on":
        row.running_task_id = task.id + 1
    else:
        await db_session.execute(update(CronRun).values(status="failed", error_message="x"))
    await db_session.commit()
    relay = FakeRelay("normal")
    await execute(db_engine, task, relay)
    assert relay.requests == []
    run = await db_session.scalar(select(CronRun).execution_options(populate_existing=True))
    assert run is not None and run.status == "failed" and run.reply is None
    await db_session.refresh(row)
    # 别的那次执行仍占着这个任务。
    assert row.running_task_id == (task.id + 1 if lost == "job_moved_on" else task.id)


# ---- 个人助理的平台轮次 -----------------------------------------------------


async def subtask(session: AsyncSession) -> tuple[Bot, User, Task]:
    """一位能跑轮次的助理派出的子任务，第一轮已认领。"""
    bot, owner = await assistant(session)
    return bot, owner, await round_task(session, await spawned(session, bot))


async def run_round(
    engine: AsyncEngine,
    session: AsyncSession,
    task: Task,
    handler: AssistantSubtaskHandler | None = None,
) -> tuple[Task, FakeRelay]:
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await (handler or AssistantSubtaskHandler()).run(ctx)
    await ctx.chat_logs.drain(5)
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done, relay


async def assert_silent(session: AsyncSession, task: Task, relay: FakeRelay) -> None:
    """没叫模型，所有者的私聊里也什么都没有。"""
    assert relay.requests == [] and await streams_of(session, task) == []
    assert await session.scalar(select(func.count()).select_from(OutboxItem)) == 0


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("change", ["disabled", "unbound"])
async def test_a_round_is_dropped_once_the_owner_is_gone(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """排好之后所有者的账号停用，或他的飞书身份已不在通讯录里：不再以他的身份跑。"""
    _, owner, task = await subtask(db_session)
    if change == "disabled":
        await db_session.execute(update(User).where(User.id == owner.id).values(status="disabled"))
    else:
        identity = await db_session.scalar(
            select(UserIdentity).where(
                UserIdentity.user_id == owner.id, UserIdentity.platform == "feishu"
            )
        )
        await db_session.delete(identity)
    await db_session.commit()
    done, relay = await run_round(db_engine, db_session, task)
    assert (done.status, done.error_code) == ("cancelled", "subtask_owner_changed")
    await assert_silent(db_session, task, relay)


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("scope", ["global", "relay", "bot"])
async def test_a_round_is_dropped_quietly_during_an_announcement(
    db_engine: AsyncEngine, db_session: AsyncSession, scope: str
) -> None:
    """全平台、这台运行时、这个助理：公告发在哪一级都拦得住。"""
    bot, _, task = await subtask(db_session)
    target: dict[str, Any] = {
        "global": {},
        "relay": {"relay_server_id": bot.relay_server_id},
        "bot": {"bot_id": bot.id},
    }[scope]
    db_session.add(Announcement(scope=scope, content="维护中，稍后再试", **target))
    await db_session.commit()
    done, relay = await run_round(db_engine, db_session, task)
    assert (done.status, done.error_code) == ("cancelled", "subtask_announced")
    await assert_silent(db_session, task, relay)


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("change", ["inactive", "unassigned"])
async def test_a_round_fails_quietly_without_a_usable_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    bot, _, task = await subtask(db_session)
    if change == "inactive":
        await db_session.execute(
            update(RelayServer).where(RelayServer.id == bot.relay_server_id).values(is_active=False)
        )
    else:
        bot.relay_server_id = None
    await db_session.commit()
    done, relay = await run_round(db_engine, db_session, task)
    assert (done.status, done.error_code) == ("failed", "relay_unavailable")
    await assert_silent(db_session, task, relay)


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("attempts", [1, AssistantSubtaskHandler.SUPERSEDE_MAX_ATTEMPTS])
async def test_a_busy_session_ends_the_round_without_telling_the_owner(
    db_engine: AsyncEngine, db_session: AsyncSession, attempts: int
) -> None:
    """普通私聊会放回队列重试、到头回一句「上一条还没停下」；这一轮没人在等，只记失败。"""
    bot, owner = await assistant(db_session)
    earlier = Task(bot_id=bot.id, kind=SUBTASK_KIND, payload={}, user_id=owner.id, status="queued")
    db_session.add(earlier)
    await db_session.flush()
    row = await spawned(db_session, bot)
    task = await round_task(db_session, row)
    earlier.session_key, task.attempts = row.session_key, attempts
    await db_session.commit()

    class LateRival(AssistantSubtaskHandler):
        SUPERSEDE_WAIT_SECONDS = 0.0

        async def _take_session(self, ctx: TaskContext, intake: Intake) -> bool:
            taken = await super()._take_session(ctx, intake)
            # 刚看过没有别的任务，另一个 worker 就认领了同会话更早的那一个，且一直不结束。
            await db_session.execute(
                update(Task).where(Task.id == earlier.id).values(status="running")
            )
            await db_session.commit()
            return taken

    done, relay = await run_round(db_engine, db_session, task, LateRival())
    assert (done.status, done.error_code) == ("failed", "session_busy")
    await assert_silent(db_session, task, relay)
    await db_session.refresh(earlier)
    assert earlier.status == "running" and earlier.cancel_requested_at is None


# ---- 停机与排空 -------------------------------------------------------------


@pytest.mark.parametrize("how", ["stop", "drain"])
async def test_leaving_hands_over_watches_at_once_and_waits_for_the_rest(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings: None, how: str
) -> None:
    """后台观察任务一挂几小时：停机或收到排空请求时马上交接；正在答复的对话照旧等它做完。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    watch, chat = RecordingHandler(release=release), RecordingHandler(release=release)
    service = WorkerService(
        port=0,
        handlers={"background_watch": watch, "chat": chat},
        heartbeat_seconds=0.05,
        max_concurrent_override=2,
        fast_slots_override=1,
    )
    runner = await _run_service(service)
    try:
        ids: dict[str, int] = {}
        for kind in ("background_watch", "chat"):
            task = await tasks.enqueue(
                db_session, NewTask(bot_id=bot.id, kind=kind, payload={}, session_key=kind)
            )
            assert task is not None
            ids[kind] = task.id
        await db_session.commit()
        for handler in (watch, chat):
            await asyncio.wait_for(handler.task_started.wait(), 10)
        if how == "stop":
            service.request_stop("test")
        else:
            assert await instances.request_drain(db_session, service.instance_id)
            await db_session.commit()
        async with asyncio.timeout(5):
            while not watch.cancelled:  # noqa: ASYNC110 处理器记下的列表，没有事件可等
                await asyncio.sleep(0.01)
        assert watch.cancelled == [(ids["background_watch"], DRAIN_REASON)]
        assert chat.cancelled == [] and not runner.done()
        release.set()
        await asyncio.wait_for(runner, 10)
    finally:
        release.set()
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    async with make_session_factory(db_engine)() as session:
        rows = {t.kind: t for t in await session.scalars(select(Task))}
    assert (rows["background_watch"].status, rows["background_watch"].error_code) == (
        "cancelled",
        DRAIN_REASON,
    )
    assert rows["chat"].status == "succeeded"
