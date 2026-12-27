"""认领的先后：同一个对话一条接一条做，别的 worker、别的员工在忙都不该让人多等。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Task
from coreman.core.db.session import make_session_factory
from tests.integration.test_bus_tasks import _bot, _instance

GROUP = "group-1"


async def _message(
    session: AsyncSession,
    bot_id: uuid.UUID,
    *,
    key: str = GROUP,
    kind: str = "chat",
    lane: str = "normal",
    postponed: bool = False,
) -> int:
    """一条要按顺序处理的消息；`postponed` 是还没到时间的（比如等着重试）。"""
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot_id,
            kind=kind,
            lane=lane,
            session_key=key,
            payload={"serialize_session": True},
            run_after=datetime.now(UTC) + timedelta(hours=1) if postponed else None,
        ),
    )
    await session.commit()
    assert task is not None
    return task.id


async def _claim(session: AsyncSession, worker: str, lane: str = "normal") -> int | None:
    task = await tasks.claim(session, lane=lane, instance_id=worker)
    await session.commit()
    return task.id if task is not None else None


async def test_a_message_another_worker_is_claiming_is_skipped_not_waited_for(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两个 worker 同时来领：后到的不等前一个提交，直接领下一条，这一次不会空手而归。"""
    bot = await _bot(db_session)
    one, two = [(await _instance(db_session, name)).id for name in ("worker-a", "worker-b")]
    first, second = [await _message(db_session, bot.id, key=key) for key in ("u1", "u2")]
    factory = make_session_factory(db_engine)
    async with factory() as ahead, factory() as behind:
        held = await tasks.claim(ahead, lane="normal", instance_id=one)
        assert held is not None and held.id == first
        # 前一个还没提交，那一行锁着。
        attempt = asyncio.create_task(tasks.claim(behind, lane="normal", instance_id=two))
        try:
            await asyncio.wait({attempt}, timeout=5)
            assert attempt.done(), "后到的 worker 在等前一个提交"
            claimed = attempt.result()
            assert claimed is not None and claimed.id == second
        finally:
            attempt.cancel()
            await asyncio.gather(attempt, return_exceptions=True)
        await behind.commit()
        await ahead.commit()
    rows = [await tasks.get(db_session, task_id) for task_id in (first, second)]
    assert [(row.status, row.claimed_by, row.attempts) for row in rows if row] == [
        ("claimed", one, 1),
        ("claimed", two, 1),
    ]


async def test_a_postponed_message_still_goes_before_the_later_ones(
    db_session: AsyncSession,
) -> None:
    """前一条推迟到过会儿再试：后一条已经能做也等着，先说的先答。"""
    bot = await _bot(db_session)
    worker = (await _instance(db_session)).id
    earlier = await _message(db_session, bot.id, postponed=True)
    later = await _message(db_session, bot.id)
    assert await _claim(db_session, worker) is None, "后一条抢在前一条前面做了"
    await db_session.execute(update(Task).where(Task.id == earlier).values(run_after=func.now()))
    await db_session.commit()
    assert await _claim(db_session, worker) == earlier
    assert await _claim(db_session, worker) is None, "前一条还没做完，后一条就开始了"
    await tasks.finish(db_session, earlier, status="succeeded")
    assert await _claim(db_session, worker) == later


async def test_a_withdrawn_message_does_not_hold_up_the_later_ones(
    db_session: AsyncSession,
) -> None:
    """推迟的那条被本人取消了：它还在队里等到点，后面的不用陪着等。"""
    bot = await _bot(db_session)
    worker = (await _instance(db_session)).id
    withdrawn = await _message(db_session, bot.id, postponed=True)
    later = await _message(db_session, bot.id)
    assert await _claim(db_session, worker) is None
    assert await tasks.request_cancel(db_session, withdrawn, "user_stop")
    await db_session.commit()
    assert await _claim(db_session, worker) == later, "已取消的消息还挡着后面的"


@pytest.mark.parametrize("ahead", ["running", "queued"])
async def test_a_command_does_not_wait_for_the_conversation(
    db_session: AsyncSession, ahead: str
) -> None:
    """「停止」这样的命令：上一条还在跑或还在排队，都马上能领，不等它做完。"""
    bot = await _bot(db_session)
    worker = (await _instance(db_session)).id
    message = await _message(db_session, bot.id, postponed=ahead == "queued")
    if ahead == "running":
        assert await _claim(db_session, worker) == message
        await tasks.start(db_session, message)
        await db_session.commit()
    command = await _message(db_session, bot.id, kind="command", lane="fast")
    assert await _claim(db_session, worker, "fast") == command, "命令在等上一条做完"


@pytest.mark.parametrize("ahead", ["running", "queued"])
async def test_another_employee_busy_in_the_same_group_is_no_reason_to_wait(
    db_session: AsyncSession, ahead: str
) -> None:
    """同一个群里两位员工：一位手上有事（或有事在排队），问另一位的消息照样马上做。"""
    busy, asked = await _bot(db_session, "b1"), await _bot(db_session, "b2")
    worker = (await _instance(db_session)).id
    theirs = await _message(db_session, busy.id, postponed=ahead == "queued")
    if ahead == "running":
        assert await _claim(db_session, worker) == theirs
        await tasks.start(db_session, theirs)
        await db_session.commit()
    message = await _message(db_session, asked.id)
    assert await _claim(db_session, worker) == message, "别的员工在忙，把这位员工也挡住了"
