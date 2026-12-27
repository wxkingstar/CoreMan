"""企微的一帧没送到时，用户还没看到的那段文字照样要补上：断线后重推，流失效后改发消息。"""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, TaskStream
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.runner import BotRunner, load_bot_info
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import FAST_WS, _bot, _stream_row, _wait
from tests.integration.test_gateway_wecom_delivery import _outbox_rows
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings")

GENERATION = 7


@contextlib.asynccontextmanager
async def _connected(bot: Bot, fake: FakeWeComWs) -> AsyncIterator[BotRunner]:
    """一条真连接，不起后台循环：推送由用例一趟一趟地叫。"""
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start(), **FAST_WS))
    async with service.factory() as session:
        info = await load_bot_info(session, Cipher(MASTER), bot.id)
    assert info is not None
    runner = BotRunner(service, info, GENERATION)
    try:
        await runner.start()
        await _wait(lambda: runner.ws.state == "subscribed", timeout=15)
        yield runner
    finally:
        await runner.stop()
        await service._engine.dispose()
        await fake.stop()


async def _stream(session: AsyncSession, bot: Bot, text: str) -> int:
    task = await tasks.enqueue(
        session, tasks.NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="zs")
    )
    assert task is not None
    await streams.create(
        session,
        task_id=task.id,
        bot_id=bot.id,
        platform="wecom",
        stream_id="s1",
        reply_context={"req_id": "req-s1", "chat_id": "zs"},
        lease_generation=GENERATION,
        running_since=datetime.now(UTC),
    )
    await _write(session, task.id, text)
    return int(task.id)


async def _write(session: AsyncSession, task_id: int, text: str) -> None:
    await streams.update(session, task_id, pending_text=text)
    await session.commit()


async def _row(db_engine: AsyncEngine, task_id: int) -> TaskStream:
    row = await _stream_row(db_engine, task_id)
    assert row is not None
    return row


async def test_text_written_after_the_last_delivered_frame_is_sent_when_the_stream_is_refused(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """worker 收尾时把全文都写进了库：该补多少只看真正推到用户眼前的，不看写了多少。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_session, bot, "第一段。")
        await runner.pusher.push_pending()
        # 时钟拨过错误码的延迟预算：已经推过的那一帧这时才算确认送达。
        runner.pusher.clock = lambda: time.monotonic() + 100.0
        await _write(db_session, task_id, "第一段。第二段。第三段。")
        await streams.complete(db_session, task_id, final_text="第一段。第二段。第三段。")
        await db_session.commit()
        fake.reject_finish_frames(errcode=846608, errmsg="stream finished")
        await runner.pusher.push_pending()
        rows = await _outbox_rows(db_engine)
        assert {key: row.payload["markdown"] for key, row in rows.items()} == {
            f"{task_id}:send:final": "第二段。第三段。"
        }
        assert (await _row(db_engine, task_id)).finish_pushed_at is not None


async def test_progress_that_met_a_broken_connection_is_shown_after_reconnecting(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """内容没有再变也要重推：只记下「推过了」的话，长任务的进度会一直停在断线之前。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        runner.pusher.min_interval = 0.0
        task_id = await _stream(db_session, bot, "写到一半")
        fake.accepted.clear()  # 断开之后先连不回来
        await fake.connections["bot1"].close()
        await _wait(lambda: runner.ws.state != "subscribed", timeout=15)
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == []
        row = await _row(db_engine, task_id)
        assert row.pushed_version < row.version

        fake.accepted["bot1"] = "sec"
        await _wait(lambda: runner.ws.state == "subscribed", timeout=15)
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == [("写到一半" + msg("running_indicator"), False)]
        row = await _row(db_engine, task_id)
        assert row.pushed_version == row.version
