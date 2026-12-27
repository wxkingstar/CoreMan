"""子任务撞上别处正在做的改动：名额不超、先到的结局算数、同一轮与同一次投回只排一份。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import jobs, platform_turns
from coreman.core.assistants.kinds import JOB_RESULT_KIND, SUBTASK_KIND
from coreman.core.db.models import AssistantJob, Bot, Task
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.job_helpers import (
    BRIEF,
    TITLE,
    reloaded,
    spawned,
    tasks_of,
)
from tests.integration.test_assistant_platform_turn_handler import assistant

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def mine(session: AsyncSession, bot: Bot) -> Bot:
    found = await session.get(Bot, bot.id)
    assert found is not None
    return found


async def finished(session: AsyncSession, bot: Bot, row: AssistantJob, result: str) -> Any:
    """在途的那一轮正常结束。"""
    return await jobs.complete(
        session,
        await mine(session, bot),
        row.id,
        task_id=row.last_task_id or 0,
        ok=True,
        result=result,
    )


async def test_the_last_slot_goes_to_the_first_of_two_spawns(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    for _ in range(jobs.MAX_ACTIVE - 1):
        await spawned(db_session, bot)

    async def spawn(session: AsyncSession) -> str:
        try:
            await jobs.spawn(session, await mine(session, bot), title=TITLE, brief=BRIEF)
        except jobs.JobError as exc:
            return exc.code
        return "ok"

    async with uncommitted(db_engine) as first:
        assert await spawn(first) == "ok"
        assert await meanwhile(db_engine, first, spawn) == ("too_many_jobs", True)
    assert len(await tasks_of(db_session, bot, SUBTASK_KIND)) == jobs.MAX_ACTIVE


async def test_a_round_ending_as_the_job_is_cancelled_stays_cancelled(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """取消先落库，这一轮的结论随后才到：仍是已取消，也不投回主会话。"""
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot)
    async with uncommitted(db_engine) as first:
        await jobs.cancel(first, bot.id, row.id)
        done, waited = await meanwhile(db_engine, first, lambda s: finished(s, bot, row, "晚了"))
    assert waited and done is None
    after = await reloaded(db_session, row)
    assert (after.status, after.error_code, after.result_enc) == ("cancelled", "cancelled", None)
    assert await tasks_of(db_session, bot, JOB_RESULT_KIND) == []


async def test_a_round_starting_as_the_job_is_cancelled_stays_cancelled(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """取消先落库，这一轮随后才开流：不会又变回进行中、白占一个名额。"""
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot)

    async def start(session: AsyncSession) -> bool:
        task = await session.get(Task, row.last_task_id)
        assert task is not None
        return await jobs.mark_running(session, bot.id, task)

    async with uncommitted(db_engine) as first:
        await jobs.cancel(first, bot.id, row.id)
        assert await meanwhile(db_engine, first, start) == (False, True)
    after = await reloaded(db_session, row)
    assert (after.status, after.started_at) == ("cancelled", None)


async def test_cancelling_a_job_that_just_finished_keeps_its_result(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """结论先落库，取消随后才到：告诉它已经结束，结论照常投回主会话。"""
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot)

    async def cancel(session: AsyncSession) -> str:
        try:
            await jobs.cancel(session, bot.id, row.id)
        except jobs.JobError as exc:
            await session.rollback()
            return exc.code
        return "ok"

    async with uncommitted(db_engine) as first:
        assert await finished(first, bot, row, "一千二") is not None
        assert await meanwhile(db_engine, first, cancel) == ("job_closed", True)
    after = await reloaded(db_session, row)
    assert (after.status, after.error_code, after.reported_at) == ("done", None, None)
    (result,) = await tasks_of(db_session, bot, JOB_RESULT_KIND)
    assert after.result_task_id == result.id


async def test_cancelling_everything_skips_a_job_that_just_finished(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    done, live = await spawned(db_session, bot), await spawned(db_session, bot)
    async with uncommitted(db_engine) as first:
        assert await finished(first, bot, done, "一千二") is not None
        stopped = await meanwhile(
            db_engine, first, lambda s: jobs.cancel_all(s, bot.id, "assistant_stopped")
        )
    assert stopped == (1, True)
    kept, gone = await reloaded(db_session, done), await reloaded(db_session, live)
    assert (kept.status, kept.error_code, kept.reported_at) == ("done", None, None)
    assert (gone.status, gone.error_code) == ("cancelled", "assistant_stopped")


async def test_a_follow_up_beats_the_old_result_being_marked_delivered(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """主会话追问后旧结论的投回作废：旧的那次随后才记账，也不能让新结论不再投回。"""
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot)
    await finished(db_session, bot, row, "一千二")
    await db_session.commit()
    old = (await reloaded(db_session, row)).result_task_id
    assert old is not None
    async with uncommitted(db_engine) as first:
        await jobs.message(first, await mine(first, bot), row.id, "含税吗")
        settled = await meanwhile(
            db_engine, first, lambda s: jobs.settle_report(s, old, "succeeded", None)
        )
    assert settled == (False, True)
    row = await reloaded(db_session, row)
    assert row.reported_at is None
    await finished(db_session, bot, row, "含税")
    await db_session.commit()
    results = await tasks_of(db_session, bot, JOB_RESULT_KIND)
    assert [t.id for t in results] == [old, (await reloaded(db_session, row)).result_task_id]


async def test_a_follow_up_sent_as_the_old_result_is_delivered_gets_its_own_delivery(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """旧结论刚记成已投到，追问随后才写：新结论还要再投一次，不能沿用旧的「已投到」。"""
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot)
    await finished(db_session, bot, row, "一千二")
    await db_session.commit()
    old = (await reloaded(db_session, row)).result_task_id
    assert old is not None

    async def ask(session: AsyncSession) -> None:
        await jobs.message(session, await mine(session, bot), row.id, "含税吗")

    async with uncommitted(db_engine) as first:
        assert await jobs.settle_report(first, old, "succeeded", None)
        _, waited = await meanwhile(db_engine, first, ask)
    assert waited
    row = await reloaded(db_session, row)
    await finished(db_session, bot, row, "含税")
    await db_session.commit()
    results = await tasks_of(db_session, bot, JOB_RESULT_KIND)
    assert [t.id for t in results] == [old, (await reloaded(db_session, row)).result_task_id]


async def _ask_again(session: AsyncSession, bot: Bot, row: AssistantJob) -> str:
    await finished(session, bot, row, "一千二")
    await session.commit()
    try:
        await jobs.message(session, bot, row.id, "含税吗")
    except jobs.JobError as exc:
        await session.rollback()
        await session.refresh(bot)
        return exc.code
    await session.commit()
    return "ok"


async def _deliver(session: AsyncSession, bot: Bot, row: AssistantJob) -> str:
    await finished(session, bot, row, "一千二")
    await session.commit()
    after = await reloaded(session, row)
    return "ok" if after.result_task_id is not None else "later"


@pytest.mark.parametrize(
    ("step", "kind", "key", "refused"),
    [
        (_ask_again, SUBTASK_KIND, "round:2", "assistant_unavailable"),
        (_deliver, JOB_RESULT_KIND, "result:1", "later"),
    ],
)
async def test_the_same_round_or_delivery_is_queued_only_once(
    db_session: AsyncSession,
    step: Callable[[AsyncSession, Bot, AssistantJob], Awaitable[str]],
    kind: str,
    key: str,
    refused: str,
) -> None:
    """这一份已经排上了：再走到这里不多排；另一个子任务的同一步照常排上。"""
    bot, _ = await assistant(db_session)
    row, other = await spawned(db_session, bot), await spawned(db_session, bot)
    session_key = row.session_key if kind == SUBTASK_KIND else row.origin_session_key
    queued = await platform_turns.enqueue(
        db_session,
        bot,
        kind,
        {"job_id": str(row.id)},
        session_key=session_key,
        dedupe_key=f"assistant-job:{row.id}:{key}",
    )
    assert queued is not None
    await db_session.commit()
    before = {task.id for task in await tasks_of(db_session, bot, kind)}
    assert await step(db_session, bot, row) == refused
    assert {task.id for task in await tasks_of(db_session, bot, kind)} == before
    await db_session.refresh(other)
    assert await step(db_session, bot, other) == "ok"
    (added,) = [t for t in await tasks_of(db_session, bot, kind) if t.id not in before]
    after = await reloaded(db_session, other)
    assert added.id in (after.last_task_id, after.result_task_id)
