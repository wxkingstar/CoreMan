"""向同事的求助正被一处改着，另一处恰好也来处理它：以先写下的为准，不把它盖掉。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import (
    BotHumanPartner,
    CronJob,
    HumanCollaboration,
    InboundEvent,
    Task,
)
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_human_collaboration import handoff, register
from tests.integration.test_human_collaboration_recovery import ANSWER, cron_ask, waiting

LATER = timedelta(hours=human.WAIT_SECONDS // 3600 + 1)


async def _reply(session: AsyncSession, row: HumanCollaboration) -> HumanCollaboration:
    """同事的答复在 `session` 里记下，还没提交。"""
    mine = await session.get(HumanCollaboration, row.id)
    event = await session.scalar(select(InboundEvent).order_by(InboundEvent.id).limit(1))
    assert mine is not None and event is not None
    await human.record_reply(session, mine, event=event, text=ANSWER)
    await session.flush()
    return mine


async def test_deleting_a_job_leaves_the_ask_the_scheduler_is_closing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """看护正在把超时的求助结掉：删任务不等它（两边加锁的先后相反，等就会互相卡住），也不改写结局。"""
    s = await cron_ask(db_session, config={})
    job_id = s.job.id

    async def delete(session: AsyncSession) -> None:
        job = await session.get(CronJob, job_id, with_for_update=True)
        await human.cancel_for_job(session, job_id, "定时任务已删除")
        await session.delete(job)

    async with uncommitted(db_engine) as scheduler:
        assert await human.tick(scheduler, datetime.now(UTC) + LATER) == 1
        await scheduler.flush()
        _, waited = await alongside(db_engine, scheduler, delete)
    assert not waited
    await db_session.refresh(s.row)
    assert s.row.status == "timed_out"
    assert await db_session.scalar(select(CronJob.id)) is None


async def test_deleting_a_job_stops_its_answered_ask_and_no_other_jobs(
    db_session: AsyncSession,
) -> None:
    """删掉的任务已有答复、续跑刚排上：一并停掉；同一位员工别的任务还在等的求助不受影响。"""
    s = await cron_ask(db_session, config={})
    resumed = (await _reply(db_session, s.row)).resume_task_id
    other_job = CronJob(
        bot_id=s.bot.id,
        name="每周盘点",
        cron_expression="0 9 * * 1",
        prompt="汇总盘点",
        created_by=s.origin.id,
    )
    db_session.add(other_job)
    await db_session.flush()
    source = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=s.bot.id,
            kind="cron_run",
            user_id=s.origin.id,
            payload={"cron_job_id": str(other_job.id), "config": {"name": other_job.name}},
        ),
    )
    assert source is not None
    other = await human.request_help(
        db_session,
        task=source,
        source=None,
        actor=s.origin.id,
        target_key=human.partner_key(s.helper.id),
        question="这周盘点差异原因？",
        cipher=None,
    )
    await human.send_ask(db_session, other)
    await db_session.commit()

    await human.cancel_for_job(db_session, s.job.id, "定时任务已删除")
    await db_session.commit()
    await db_session.refresh(s.row)
    await db_session.refresh(other)
    follow = await db_session.get(Task, resumed, populate_existing=True)
    assert (s.row.status, other.status) == ("cancelled", "waiting")
    assert follow is not None
    assert follow.status == "cancelled" or follow.cancel_requested_at is not None


async def test_the_sweep_leaves_the_ask_being_answered_and_closes_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """快到点时同事的答复正在记：看护让开这一条，不判超时、也不等它；另一条照常判超时。"""
    s = await waiting(db_session, db_engine)
    task = await chat_task(
        db_session, s.bot, "B 仓呢", sender="asker-id", chat_type="group", chat_id="group"
    )
    other = await register(db_session, task, s.origin, s.helper)
    await handoff(db_session, db_engine, task, other)

    async with uncommitted(db_engine) as worker:
        await _reply(worker, s.row)
        swept = await alongside(
            db_engine, worker, lambda session: human.tick(session, datetime.now(UTC) + LATER)
        )
    assert swept == (1, False)
    await db_session.refresh(s.row)
    await db_session.refresh(other)
    assert (s.row.status, s.row.response, other.status) == ("resuming", ANSWER, "timed_out")


async def test_stopping_right_after_the_answer_also_stops_the_continuation(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同事刚答完、续跑刚排上，提问人喊停：连同续跑一起停，不会过一会儿又冒出答复。"""
    s = await waiting(db_session, db_engine)
    async with uncommitted(db_engine) as worker:
        resumed = (await _reply(worker, s.row)).resume_task_id
        stopped, _ = await alongside(
            db_engine,
            worker,
            lambda session: human.stop_for(session, s.bot.id, "group", "asker-id"),
        )
    assert stopped == 1
    await db_session.refresh(s.row)
    follow = await db_session.get(Task, resumed, populate_existing=True)
    assert s.row.status == "cancelled"
    assert follow is not None and follow.cancel_requested_at is not None


async def test_removing_a_colleague_keeps_the_answer_he_just_gave(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """管理员移除同事时他的答复正在记（任务在忙，等着续跑）：已经答完的不撤回。"""
    s = await cron_ask(db_session, config={}, busy=True)

    async def remove(session: AsyncSession) -> None:
        partner = await session.get(BotHumanPartner, s.row.partner_id)
        assert partner is not None
        await human.cancel_partner(session, partner, "管理员已移除该协作同事")

    async with uncommitted(db_engine) as worker:
        await _reply(worker, s.row)
        await alongside(db_engine, worker, remove)
    await db_session.refresh(s.row)
    assert (s.row.status, s.row.response, s.row.error) == ("answered", ANSWER, None)
