"""看护只动过了时限的：刚做完的任务、正在收尾的回复、还有心跳的实例都不碰。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Bot, ProcessInstance, Task, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler import reaper
from tests.integration.worker_helpers import seed_bot


async def _finished(
    session: AsyncSession, bot: Bot, status: str, at: datetime, *, answering: bool = False
) -> int:
    """一件在 `at` 结束的任务；`answering` 时回复还没推完。"""
    task = await tasks.enqueue(session, NewTask(bot_id=bot.id, kind="chat", session_key="zs"))
    assert task is not None
    if answering:
        await streams.create(
            session,
            task_id=task.id,
            bot_id=bot.id,
            platform=bot.platform,
            stream_id=f"s{task.id}",
            reply_context={"chat_id": "zs"},
            lease_generation=1,
            running_since=at,
        )
        await streams.update(session, task.id, pending_text="写到一半")
    await tasks.finish(session, task.id, status=status)
    await session.execute(update(Task).where(Task.id == task.id).values(finished_at=at))
    return task.id


async def test_finished_tasks_are_kept_for_ninety_days(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """任务记录要供人回头查：昨天的、将近三个月的都在，过了三个月才清，不论怎么结束的。"""
    bot, _, _ = await seed_bot(db_session)
    now = datetime.now(UTC)
    kept, dropped = set(), set()
    for status in ("succeeded", "failed", "cancelled", "timed_out"):
        for age in (timedelta(minutes=1), timedelta(days=1), timedelta(days=89)):
            kept.add(await _finished(db_session, bot, status, now - age))
        dropped.add(await _finished(db_session, bot, status, now - timedelta(days=91)))
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now)
    assert set(await db_session.scalars(select(Task.id))) == kept
    assert counts["old_tasks"] == len(dropped)


async def test_an_answer_still_being_wrapped_up_is_left_alone_for_a_minute(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """任务刚结束时处理它的进程还在写结尾：一分钟内不替它补，免得把完整的结尾换成半截。"""
    bot, _, _ = await seed_bot(db_session)
    now = datetime.now(UTC)
    recent = await _finished(
        db_session, bot, "succeeded", now - timedelta(seconds=50), answering=True
    )
    stuck = await _finished(
        db_session, bot, "succeeded", now - timedelta(seconds=70), answering=True
    )
    await db_session.commit()
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert counts["terminal_streams_recovered"] == 1
    rows = await db_session.execute(select(TaskStream.task_id, TaskStream.is_complete))
    assert {task_id: done for task_id, done in rows} == {recent: False, stuck: True}


async def test_an_instance_with_a_recent_heartbeat_is_not_marked_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """标成已停止的实例收不到排空请求，也不算能接手的网关：心跳断了一分钟才算没了。"""
    now = datetime.now(UTC)
    for name, silent in (("alive", 0), ("slow", 50), ("gone", 70)):
        row = await instances.register(
            db_session, instance_id=name, service="worker", version="dev", capacity=1
        )
        row.heartbeat_at = now - timedelta(seconds=silent)
    await db_session.commit()
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert counts["dead_instances"] == 1
    rows = await db_session.execute(
        select(ProcessInstance.id).where(ProcessInstance.stopped_at.is_not(None))
    )
    assert rows.scalars().all() == ["gone"]
