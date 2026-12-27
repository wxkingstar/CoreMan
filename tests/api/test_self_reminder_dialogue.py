"""本人提醒：「二十分钟后」换算成几点、「取消提醒」作废这次、群里设提醒请去私聊、掉线不误报。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import CronJob, CronRun, InteractionState, OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.reminders import handle_request, parse_request
from coreman.runtime.scheduler.cron import recover_runs, run_tick
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.api.test_feishu_personal import setup
from tests.api.test_self_reminders import confirmed, direct, set_text
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import build_ctx

# 北京时间 09:00 整：提醒时间好核对。
NINE = datetime(2030, 1, 1, 1, 0, tzinfo=UTC)
MINUTE, HOUR, DAY = 60, 3600, 86400


@pytest.mark.parametrize(
    "spoken,seconds",
    [
        ("十分钟", 10 * MINUTE),
        ("十五分钟", 15 * MINUTE),
        ("二十分钟", 20 * MINUTE),
        ("二十五分钟", 25 * MINUTE),
        ("九十分钟", 90 * MINUTE),
        ("一百分钟", 100 * MINUTE),
        ("一百二十分钟", 120 * MINUTE),
        ("两百五十分钟", 250 * MINUTE),
        ("一百二十五分钟", 125 * MINUTE),
        ("十二小时", 12 * HOUR),
        ("三十天", 30 * DAY),
        # 最长 30 天。
        ("三十一天", None),
    ],
)
def test_spoken_tens_and_hundreds(spoken, seconds):
    expected = None if seconds is None else (seconds, "喝水")
    assert parse_request(f"{spoken}后提醒我喝水") == expected


async def test_twenty_minutes_later_is_twenty_minutes_later(db_session, app):
    _, _, task = await direct(db_session, app, "二十分钟后提醒我喝水")
    reply = await handle_request(db_session, task, app.state.cipher, now=NINE)
    assert "将在 2030-01-01 09:20:00（北京时间 UTC+08:00）" in reply
    await set_text(db_session, task, "确认提醒")
    reply = await handle_request(
        db_session, task, app.state.cipher, now=NINE + timedelta(minutes=1)
    )
    assert "2030-01-01 09:20:00" in reply
    job = await db_session.scalar(select(CronJob))
    # 从提出时算起，不是从确认时算起。
    assert job.run_at == job.next_run_at == NINE + timedelta(minutes=20)


async def test_cancelled_proposal_cannot_be_confirmed_afterwards(db_session, app):
    _, _, task = await direct(db_session, app, "二十分钟后提醒我喝水")
    assert "取消提醒" in await handle_request(db_session, task, app.state.cipher, now=NINE)
    await set_text(db_session, task, "取消提醒")
    reply = await handle_request(db_session, task, app.state.cipher, now=NINE)
    assert reply == "已取消本次待确认提醒。"
    await db_session.commit()

    for text in ("确认提醒", "取消提醒"):
        await set_text(db_session, task, text)
        reply = await handle_request(db_session, task, app.state.cipher, now=NINE)
        assert reply == "没有待确认的有效提醒，请重新发送提醒请求。"
    assert await db_session.scalar(select(CronJob)) is None

    # 重新提一次照常可以确认。
    await set_text(db_session, task, "十分钟后提醒我喝水")
    assert "09:10:00" in await handle_request(db_session, task, app.state.cipher, now=NINE)
    await set_text(db_session, task, "确认提醒")
    assert "已设置" in await handle_request(db_session, task, app.state.cipher, now=NINE)
    assert (await db_session.scalar(select(CronJob))).run_at == NINE + timedelta(minutes=10)


@pytest.mark.parametrize("text", ["十分钟后提醒我开会", "明天提醒我交水费", "确认提醒"])
async def test_reminder_asked_in_a_group_is_pointed_to_the_private_chat(
    db_session, app, db_engine, text
):
    _, _, task = await setup(db_session, app, chat_type="group")
    await set_text(db_session, task, text)

    def forbidden(_):
        pytest.fail("群里设提醒不该交给模型")

    await ChatTaskHandler().run(build_ctx(db_engine, task, relay_client_factory=forbidden))
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert stream is not None and stream.is_complete
    assert stream.final_text == "请在机器人私聊中设置本人提醒。"
    assert await db_session.scalar(select(InteractionState)) is None
    assert await db_session.scalar(select(CronJob)) is None


async def test_reminder_lost_with_its_worker_pushes_no_failure_notice(db_session, app, db_engine):
    _, _, job = await confirmed(db_session, app)
    factory = make_session_factory(db_engine)
    assert await run_tick(factory, job.run_at) == 1
    await db_session.commit()
    task = await claim(db_session)
    await tasks.finish(db_session, task.id, status="failed", error_code="worker_lost")
    await db_session.commit()
    assert await recover_runs(factory, job.run_at, app.state.cipher) == 1
    run = await db_session.scalar(select(CronRun))
    assert run.status == "failed" and run.error_message == "worker_lost"
    await db_session.refresh(job)
    assert not job.enabled and job.running_task_id is None and job.last_status == "failed"
    # 「定时任务执行失败」说的是 AI 任务，设提醒的人看不懂，不推给他。
    assert await db_session.scalar(select(OutboxItem)) is None
