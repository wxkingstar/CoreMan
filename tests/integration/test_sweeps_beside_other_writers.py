"""巡检与别的进程撞在同一行：正在收尾的让给它，做过的不再做第二遍，没到手的不动。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import chat_logs, interactions
from coreman.core.db.models import (
    BotLease,
    ChatLog,
    CronJob,
    CronRun,
    InteractionState,
    OutboxItem,
    Task,
    TaskStream,
)
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler import reaper
from coreman.runtime.scheduler.cron import run_tick
from tests.api.test_reaper_lost_tasks import _chat, _outbox, _stream, _worker_gone
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.test_approval_resume_rechecks import approved, notices, run
from tests.integration.test_cron_scheduler import job as cron_job
from tests.integration.worker_helpers import seed_bot

Sweep = Callable[[AsyncSession, datetime], Awaitable[int]]


async def _sweep_beside(
    db_engine: AsyncEngine, held: AsyncSession, sweep: Sweep, now: datetime
) -> tuple[int, bool]:
    """`held` 改了一行还没提交时巡检一轮，之后才提交；返回处理了几条、巡检有没有被它挡住。"""

    async def once() -> int:
        async with make_session_factory(db_engine)() as session:
            count = await sweep(session, now)
            await session.commit()
            return count

    running = asyncio.create_task(once())
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as probe:
            blocked = False
            while not running.done() and not blocked:
                blocked = bool(
                    await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                )
                await probe.rollback()
                await asyncio.sleep(0.01)
            await held.commit()
            return await running, blocked
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


# ---- 正在收尾的让给它 --------------------------------------------------------------


async def test_an_answer_being_finished_right_now_is_not_replaced_by_the_half_written_one(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """工作进程正在写完整的结尾：巡检让开，不拿半截正文盖掉、也不另发；别的照样补上。"""
    bot, _, _ = await seed_bot(db_session)
    ids = []
    for chat in ("finishing", "stuck"):
        task = await _chat(db_session, bot, chat)
        ids.append(task.id)
        await _stream(db_session, task, delivery_mode="proactive", reply_context={"chat_id": chat})
        await streams.update(db_session, task.id, pending_text=f"半截 {chat}")
        await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    later = datetime.now(UTC) + timedelta(seconds=90)
    async with make_session_factory(db_engine)() as worker:
        await streams.complete(worker, ids[0], final_text="完整的答复")
        recovered = await _sweep_beside(db_engine, worker, reaper.recover_terminal_streams, later)
    assert recovered == (1, False)
    rows = await db_session.execute(select(TaskStream.task_id, TaskStream.final_text))
    assert dict(rows.tuples().all()) == {ids[0]: "完整的答复", ids[1]: "半截 stuck"}
    assert [i.target["chat_id"] for i in await _outbox(db_session)] == ["stuck"]


async def test_a_conversation_record_being_closed_right_now_keeps_its_own_ending(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """别的进程正在按自己知道的原因结掉这条记录：巡检让开，不改写成笼统的结局。"""
    bot, _, _ = await seed_bot(db_session)
    now = datetime.now(UTC)
    ids = []
    for chat in ("closing", "abandoned"):
        task = await _chat(db_session, bot, chat)
        ids.append(task.id)
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform=bot.platform,
                chat_type="single",
                message_type="text",
                status="running",
                request_at=now - timedelta(minutes=20),
                task_id=task.id,
            )
        )
        await tasks.finish(db_session, task.id, status="failed", error_code="relay_error")
    await db_session.execute(update(Task).values(finished_at=now - timedelta(minutes=10)))
    await db_session.commit()
    async with make_session_factory(db_engine)() as other:
        assert await chat_logs.close_running(
            other,
            ids[0],
            status="timeout",
            error_code="run_timeout",
            error_message="超过时限",
            bot_id=bot.id,
        )
        closed = await _sweep_beside(db_engine, other, reaper.close_abandoned_turns, now)
    assert closed == (1, False)
    rows = await db_session.execute(select(ChatLog.task_id, ChatLog.status, ChatLog.error_code))
    assert {row[0]: (row[1], row[2]) for row in rows} == {
        ids[0]: ("timeout", "run_timeout"),
        ids[1]: ("error", "relay_error"),
    }


# ---- 连接的归属 ------------------------------------------------------------------


async def _lease(session: AsyncSession, silent: int) -> BotLease:
    """`gw-old` 持有的一条连接，心跳停在 `silent` 秒前；`gw-new` 也在。"""
    bot, _, _ = await seed_bot(session)
    for name in ("gw-old", "gw-new"):
        await instances.register(
            session, instance_id=name, service="gateway-wecom", version="dev", capacity=None
        )
    await leases.ensure_rows(session, "wecom")
    row = await leases.acquire(session, bot_id=bot.id, platform="wecom", instance_id="gw-old")
    assert row is not None
    row.heartbeat_at = datetime.now(UTC) - timedelta(seconds=silent)
    await session.commit()
    return row


async def test_a_connection_just_taken_over_is_not_taken_away(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """旧网关没了、新网关刚接手：巡检看到的是旧的心跳，也不能把新网关的连接放掉。"""
    lease = await _lease(db_session, 60)
    async with make_session_factory(db_engine)() as gateway:
        taken = await leases.acquire(
            gateway, bot_id=lease.bot_id, platform="wecom", instance_id="gw-new"
        )
        assert taken is not None
        released = await _sweep_beside(
            db_engine, gateway, reaper.release_stale_leases, datetime.now(UTC)
        )
    assert released == (0, True)
    await db_session.refresh(lease)
    assert lease.holder_instance == "gw-new" and lease.released_at is None


async def test_a_connection_already_let_go_is_not_released_again(
    db_session: AsyncSession,
) -> None:
    """没人持有的连接每轮都会扫到：只在放掉的那一轮算一次，断开时刻不往后挪。"""
    lease = await _lease(db_session, 60)
    now = datetime.now(UTC)
    assert await reaper.release_stale_leases(db_session, now) == 1
    await db_session.commit()
    assert await reaper.release_stale_leases(db_session, now + timedelta(minutes=5)) == 0
    await db_session.commit()
    await db_session.refresh(lease)
    assert (lease.holder_instance, lease.connection_state) == (None, "disconnected")
    assert lease.released_at == now


# ---- 做过的不再做第二遍 -------------------------------------------------------------


async def test_one_due_time_of_a_schedule_runs_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一个到点时刻又轮到一次（时刻被写了回去）：不再跑；别的任务、下一个时刻照常。"""
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    first = await cron_job(db_session, now)
    second = CronJob(
        bot_id=first.bot_id,
        created_by=first.created_by,
        name="周报",
        cron_expression="* * * * *",
        prompt="请生成周报",
        next_run_at=now,
    )
    db_session.add(second)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    assert await run_tick(factory, now) == 2

    async def finished_and_due_at(at: datetime) -> None:
        await db_session.execute(update(Task).values(status="succeeded"))
        await db_session.execute(update(CronRun).values(status="success"))
        await db_session.execute(update(CronJob).values(running_task_id=None, next_run_at=at))
        await db_session.commit()

    async def runs() -> list[str]:
        queued = await db_session.scalars(select(Task.payload["cron_job_id"].astext))
        recorded = await db_session.scalars(select(CronRun.cron_job_id))
        ids = sorted(queued)
        assert ids == sorted(map(str, recorded))
        return ids

    both = sorted([str(first.id), str(second.id)])
    assert await runs() == both
    await finished_and_due_at(now)
    assert await run_tick(factory, now + timedelta(seconds=5)) == 0
    assert await runs() == both
    await finished_and_due_at(now + timedelta(minutes=1))
    assert await run_tick(factory, now + timedelta(minutes=1)) == 2
    assert await runs() == sorted(both * 2)


@pytest.mark.parametrize("ended", ["worker_lost", "ending_not_sent"])
async def test_each_interrupted_turn_is_told_once(db_session: AsyncSession, ended: str) -> None:
    """同一轮被善后两次（收过之后状态又被写了回去）只说一次；别的轮次各有各的，同一会话也算。"""
    bot, _, _ = await seed_bot(db_session)
    turns = [await _chat(db_session, bot, chat) for chat in ("chat-1", "chat-2", "chat-1")]
    ids = [task.id for task in turns]

    async def interrupted(task_id: int) -> None:
        if ended == "worker_lost":
            stale = datetime.now(UTC) - timedelta(minutes=5)
            values = {"status": "running", "claimed_at": stale, "heartbeat_at": stale}
            await db_session.execute(update(Task).where(Task.id == task_id).values(**values))
        else:
            await db_session.execute(
                update(TaskStream).where(TaskStream.task_id == task_id).values(is_complete=False)
            )
        await db_session.commit()

    async def settle() -> int:
        now = datetime.now(UTC) + timedelta(seconds=90 if ended == "ending_not_sent" else 0)
        sweep: Sweep = (
            reaper.reap_lost_tasks if ended == "worker_lost" else reaper.recover_terminal_streams
        )
        count = await sweep(db_session, now)
        await db_session.commit()
        return count

    if ended == "ending_not_sent":
        for task in turns:
            chat = {"chat_id": task.session_key}
            await _stream(db_session, task, delivery_mode="proactive", reply_context=chat)
            await tasks.finish(db_session, task.id, status="succeeded")
    for task_id in ids:
        await interrupted(task_id)
    assert await settle() == 3
    await interrupted(ids[0])
    assert await settle() == 1
    told = [item.target["chat_id"] for item in await _outbox(db_session)]
    assert told == ["chat-1", "chat-2", "chat-1"]


async def test_a_turn_that_should_stay_quiet_is_closed_without_a_message(
    db_session: AsyncSession,
) -> None:
    """助理派出去的一件悄悄收尾，不往会话里补发；同一批里要说的那件照发。"""
    bot, _, _ = await seed_bot(db_session)
    for chat, extra in (("quiet", {"_silent": True}), ("spoken", {})):
        task = await _chat(db_session, bot, chat)
        context = {"chat_id": chat, **extra}
        await _stream(db_session, task, delivery_mode="proactive", reply_context=context)
        await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    later = datetime.now(UTC) + timedelta(seconds=90)
    assert await reaper.recover_terminal_streams(db_session, later) == 2
    await db_session.commit()
    # 安静的那条也要结掉，不然网关一直当它还在写。
    assert list(await db_session.scalars(select(TaskStream.is_complete))) == [True, True]
    assert [item.target["chat_id"] for item in await _outbox(db_session)] == ["spoken"]


# ---- 问卷与审批 ------------------------------------------------------------------


async def test_answers_not_yet_taken_can_be_submitted_again(db_session: AsyncSession) -> None:
    """工作进程在收下答案之前就没了：问卷还开着，用户能再交一次，不能跟着清掉。"""
    bot, _, _ = await seed_bot(db_session)
    lost, states = [], []
    for scope, taken in (("not-taken", False), ("taken", True)):
        state = await interactions.open_state(
            db_session, bot_id=bot.id, kind="choice", scope_key=scope, state={}
        )
        states.append(state.id)
        if taken:
            assert await interactions.set_status(db_session, state.id, "submitted")
        task = await tasks.enqueue(
            db_session,
            NewTask(
                bot_id=bot.id,
                kind="choice_submit",
                session_key=scope,
                payload={"state_id": str(state.id)},
            ),
        )
        assert task is not None
        lost.append(task)
    now = await _worker_gone(db_session, *lost)
    assert await reaper.reap_lost_tasks(db_session, now) == 2
    await db_session.commit()
    kept = await db_session.scalars(select(InteractionState.id))
    assert list(kept) == states[:1]
    assert await interactions.set_status(db_session, states[0], "submitted")


async def test_an_approval_used_while_the_resume_starts_is_not_carried_out_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """续接开始时员工恰好自己用掉了这张审批：等它写完再看，不再让模型去执行一遍。"""
    _, _, claimed = await approved(db_session)
    running = None
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as agent:
            await agent.execute(update(CloudPendingApproval).values(status="executed"))
            running = asyncio.create_task(run(db_engine, db_session, claimed))
            await waiting_on_locks(db_engine, [running])
            await agent.commit()
            done, relay = await running
    finally:
        if running is not None:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert (done.status, done.error_code) == ("cancelled", "approval_resume_inactive")
    assert relay.requests == [] and await notices(db_session) == []
    assert (await db_session.scalars(select(OutboxItem))).all() == []
