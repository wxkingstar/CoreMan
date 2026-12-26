"""收尾那一刻对话记录没写进去：事后补上，不丢回复和用量，也不多出一行；退出时不无限等。"""

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError

from coreman.core.bus import tasks
from coreman.core.chat import chat_logs
from coreman.core.chat.chat_logs import ChatLogWriter
from coreman.core.db.models import ChatLog, CronRun, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.fakes import fake_relay
from tests.fakes.fake_media import FakeMedia
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_background_runs import claim_task
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_chat_handler_media import KEY, PNG, run_with_media
from tests.integration.test_collaboration_interruptions import working
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.test_group_dispatch import _dispatch_turn, plan
from tests.integration.test_group_observe import _interjection_turn
from tests.integration.test_turn_log_lifecycle import _entry, _task
from tests.integration.worker_helpers import build_ctx, seed_bot


@pytest.fixture
def lost_write(db_engine) -> Iterator[list[str]]:
    """第一次把记录改成终态时数据库断一下，之后恢复正常；返回撞上的语句。"""
    hit: list[str] = []

    def fail(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.startswith("UPDATE chat_logs") and not hit:
            hit.append(statement)
            raise OperationalError("UPDATE chat_logs", None, Exception("connection lost"))

    event.listen(db_engine.sync_engine, "before_cursor_execute", fail)
    yield hit
    event.remove(db_engine.sync_engine, "before_cursor_execute", fail)


async def _only_log(session, lost: list[str]) -> ChatLog:
    """确实撞上了一次写失败，而最后还是只有一行、已经是终态。"""
    assert len(lost) == 1
    rows = await session.scalars(select(ChatLog).execution_options(populate_existing=True))
    [log] = rows
    assert log.status != "running"
    return log


async def test_an_answer_whose_record_was_lost_is_written_afterwards(
    db_engine, db_session, lost_write
):
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("normal"))
    log = await _only_log(db_session, lost_write)
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert log.status == "success" and log.task_id == task.id
    assert "你好，世界" in log.response_content and log.response_content == stream.final_text
    assert (log.input_tokens, log.tools_used) == (100, ["Bash"])
    assert log.latency_ms is not None
    row = await tasks.get(db_session, task.id)
    assert row.status == "succeeded"


async def test_the_record_written_afterwards_is_what_the_asker_received(
    db_engine, db_session, lost_write
):
    """额度预警是收尾之后才接到回复上的：补写的那一份也要带上，和他看到的一致。"""
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("91"), Decimal("10")
    relay.rate_limit_probed_at = datetime.now(UTC)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("normal"))
    log = await _only_log(db_session, lost_write)
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert "你好，世界" in stream.final_text and "91" in stream.final_text
    assert log.response_content == stream.final_text


async def test_a_rejected_attachment_is_recorded_afterwards_too(db_engine, db_session, lost_write):
    bot, _, _ = await seed_bot(db_session)
    media = FakeMedia()
    ref = {"url": media.add("/gone", PNG, aeskey=KEY, status=404), "aeskey": KEY}
    task = await chat_task(db_session, bot, "", parts=[{"type": "image", "ref": ref}])
    await run_with_media(db_engine, task, FakeRelay("normal"), media)
    log = await _only_log(db_session, lost_write)
    assert (log.status, log.error_code) == ("error", "media_failed")
    stream = await db_session.scalar(select(TaskStream).where(TaskStream.task_id == task.id))
    assert log.response_content == stream.final_text


async def test_a_scheduled_run_is_recorded_afterwards_too(db_engine, db_session, lost_write):
    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    log = await _only_log(db_session, lost_write)
    done = await db_session.scalar(select(CronRun))
    assert (log.status, log.chat_type) == ("success", "cron")
    assert log.response_content == done.reply and log.input_tokens == 100


async def test_an_interjection_is_recorded_afterwards_too(
    db_engine, db_session, monkeypatch, lost_write
):
    await _interjection_turn(db_engine, db_session, "normal", monkeypatch)
    log = await _only_log(db_session, lost_write)
    assert log.status == "success" and "你好，世界" in log.response_content
    assert log.input_tokens == 100


async def test_a_dispatch_turn_is_recorded_afterwards_too(
    db_engine, db_session, monkeypatch, lost_write
):
    answer = plan(action="none", reason="闲聊")
    await _dispatch_turn(db_engine, db_session, monkeypatch, answer)
    log = await _only_log(db_session, lost_write)
    assert log.status == "success" and "闲聊" in log.response_content


async def test_a_partners_silent_turn_is_recorded_afterwards_too(
    db_engine, db_session, monkeypatch, lost_write
):
    """协作伙伴那一轮不在群里出声：记录是唯一能看到它做过什么的地方。"""
    reply = json.dumps({"status": "completed", "answer": "库存 73"}, ensure_ascii=False)
    script = [fake_relay._text(reply), fake_relay.FINISH, fake_relay.DONE]
    monkeypatch.setitem(fake_relay.SCENARIOS, "partner_answer", lambda: script)
    _, _, row, helper_id = await working(db_session, "helper")
    helper = await claim_task(db_session, helper_id)
    await run(db_engine, helper, FakeRelay("partner_answer"))
    await db_session.refresh(row)
    assert row.status == "waiting_source" and row.response == "库存 73"
    log = await _only_log(db_session, lost_write)
    assert log.status == "success" and log.task_id == helper_id


async def test_leaving_does_not_wait_forever_for_a_record_that_cannot_be_written(
    db_engine, db_session
):
    """进程要退出、数据库却卡着：等到时限就放弃这一条，不拖住退出。"""
    bot, _, _ = await seed_bot(db_session)
    task = await _task(db_session, bot)
    opened = _entry(bot, task.id)
    await chat_logs.open_turn(db_session, opened)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    writer = ChatLogWriter(factory)
    async with factory() as holder:
        # 别的事务占着这一行不放。
        await holder.execute(
            update(ChatLog).where(ChatLog.task_id == task.id).values(user_name="占着")
        )
        writer.submit_finish(dataclasses.replace(opened, status="success"))
        assert writer.pending == 1
        await asyncio.wait_for(writer.drain(0.1), 5)
        assert writer.pending == 0
        await holder.rollback()
    status = await db_session.scalar(select(ChatLog.status).where(ChatLog.task_id == task.id))
    assert status == "running"  # 留给巡检按任务的结局结掉

    # 数据库好好的：等它写完再走。
    writer.submit_finish(dataclasses.replace(opened, status="success"))
    await asyncio.wait_for(writer.drain(5), 6)
    status = await db_session.scalar(select(ChatLog.status).where(ChatLog.task_id == task.id))
    assert status == "success"
