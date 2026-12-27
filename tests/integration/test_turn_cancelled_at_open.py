"""一轮正等着开流时被停止或被新消息替代：按取消收尾，不说「平台出错」。"""

import asyncio

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import InboundEvent, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.chat.models import Outcome
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, message, run, stream_of
from tests.integration.test_worker_service import _run_service
from tests.integration.worker_helpers import seed_bot

pytestmark = pytest.mark.usefixtures("runtime_settings")


class Waiting(ChatTaskHandler):
    """停在开流之前：相当于在等员工那一行的锁（换运行时、同一个员工的另一轮正在开流）。"""

    def __init__(self):
        super().__init__()
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def _open_turn(self, ctx, intake, relay, started):
        self.reached.set()
        await self.go.wait()
        return await super()._open_turn(ctx, intake, relay, started)


@pytest.mark.parametrize("reason", ["user_stop", "superseded"])
async def test_a_turn_cancelled_while_waiting_to_open_is_not_reported_as_a_crash(
    db_engine, db_session, reason
):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    factory, relay, handler = make_session_factory(db_engine), FakeRelay("normal"), Waiting()
    service = WorkerService(
        port=0,
        handlers={"chat": handler},
        relay_client_factory=lambda _r: relay.client(),
        stop_grace_seconds=1.0,
    )
    m = message("你好", platform="feishu", chat_type="single", chat_id="oc_1")
    sender = m["sender"]["platform_user_id"]
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=m["message_id"],
        kind="message",
        chat_type="single",
        chat_id="oc_1",
        sender_platform_user_id=sender,
        payload=m,
        reply_context={"message_id": "om_1", "chat_id": "oc_1"},
    )
    db_session.add(event)
    await db_session.flush()
    payload = {"message": m, "bot_key": bot.bot_key, "platform_user_id": sender}
    task = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            session_key="oc_1",
            inbound_event_id=event.id,
            payload=payload,
        ),
    )
    await db_session.commit()
    runner = await _run_service(service)
    try:
        await asyncio.wait_for(handler.reached.wait(), 10)
        assert await tasks.request_cancel(db_session, task.id, reason)
        await db_session.commit()
        handler.go.set()
        async with asyncio.timeout(10):
            while True:
                async with factory() as session:
                    row = await session.get(Task, task.id)
                if row.status not in tasks.ACTIVE:
                    break
                await asyncio.sleep(0.02)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    assert (row.status, row.error_code) == ("cancelled", reason)
    assert list(await db_session.scalars(select(OutboxItem))) == []


async def test_a_turn_stopped_while_its_request_is_rebuilt_ends_as_stopped(
    db_engine, db_session, monkeypatch
):
    """驱动拒收后重建请求时被停：流已经开着，按停止收尾，不说「平台出错」。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")

    async def refused(self, ctx, pre):
        assert await tasks.request_cancel(db_session, task.id, "user_stop")
        await db_session.commit()
        return Outcome(live_conflict="not_live")

    monkeypatch.setattr(ChatTaskHandler, "_converse", refused)
    await run(db_engine, task, FakeRelay("normal"))
    row = await db_session.get(Task, task.id, populate_existing=True)
    assert (row.status, row.error_code) == ("cancelled", "user_stop")
    stream = await stream_of(db_session, task.id)
    assert stream.is_complete and "停止" in stream.final_text
