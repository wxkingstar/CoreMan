"""企微网关：一条回答被平台临时拒绝不耽误别的，写库后马上推，主动消息里不露出卡片原文。"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from websockets.asyncio.server import ServerConnection

from coreman.core.bus import outbox, streams, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.runner import BotRunner, load_bot_info
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _bot, _stream_row, _wait
from tests.integration.test_gateway_wecom_delivery import _outbox_rows
from tests.integration.worker_helpers import MASTER

GENERATION = 7
CARD = {"card_type": "vote_interaction", "task_id": "choice:1"}


class BusyWs(FakeWeComWs):
    """对 `busy` 里的 req_id 各回一次「系统繁忙」，其余照常确认。"""

    def __init__(self, *, accepted: dict[str, str]) -> None:
        super().__init__(accepted=accepted)
        self.busy: set[str] = set()

    async def _send(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        req_id = frame["headers"]["req_id"]
        if req_id in self.busy:
            self.busy.discard(req_id)
            frame = {**frame, "errcode": -1, "errmsg": "system busy"}
        await super()._send(ws, frame)


@contextlib.asynccontextmanager
async def _connected(bot: Bot, fake: FakeWeComWs) -> AsyncIterator[BotRunner]:
    """一条真连接，不起后台循环：推送和出站由用例一趟一趟地叫。"""
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start()))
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


async def _stream(
    db_engine: AsyncEngine, bot: Bot, name: str, *, generation: int = GENERATION
) -> int:
    """按 worker 的做法开一条流，还没写正文。"""
    async with make_session_factory(db_engine)() as s:
        task = await tasks.enqueue(
            s,
            tasks.NewTask(
                bot_id=bot.id, kind="chat", payload={}, session_key="zs", dedupe_key=name
            ),
        )
        assert task is not None
        await streams.create(
            s,
            task_id=task.id,
            bot_id=bot.id,
            platform="wecom",
            stream_id=name,
            reply_context={"req_id": f"req-{name}", "chat_id": "zs"},
            lease_generation=generation,
            running_since=datetime.now(UTC),
        )
        await s.commit()
        return int(task.id)


async def _write(db_engine: AsyncEngine, task_id: int, text: str) -> None:
    async with make_session_factory(db_engine)() as s:
        await streams.update(s, task_id, pending_text=text)
        await s.commit()


async def _complete(
    db_engine: AsyncEngine, task_id: int, text: str, card: dict[str, Any] | None = None
) -> None:
    async with make_session_factory(db_engine)() as s:
        await streams.complete(s, task_id, final_text=text, pending_card=card)
        await s.commit()


async def _row(db_engine: AsyncEngine, task_id: int) -> TaskStream:
    row = await _stream_row(db_engine, task_id)
    assert row is not None
    return row


# ---- 平台临时拒绝 -----------------------------------------------------------


async def test_a_busy_reply_to_one_answer_does_not_hold_up_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """平台对第一条说繁忙：同一趟里后面几条照推，第一条过了推送间隔原样重推。"""
    bot = await _bot(db_session)
    fake = BusyWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        clock = [1000.0]
        runner.pusher.clock = lambda: clock[0]
        refused, other = [await _stream(db_engine, bot, name) for name in ("s1", "s2")]
        await _write(db_engine, refused, "甲写到一半")
        await _write(db_engine, other, "乙写到一半")
        fake.busy.add("req-s1")
        await runner.pusher.push_pending()
        frame = ("甲写到一半" + msg("running_indicator"), False)
        assert fake.stream_contents("req-s1") == [frame]
        assert fake.stream_contents("req-s2") == [("乙写到一半" + msg("running_indicator"), False)]
        row = await _row(db_engine, refused)
        assert row.pushed_version < row.version

        # 被拒的也守推送间隔，不逮着同一个错误连着发。
        clock[0] = 1000.9
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == [frame]
        clock[0] = 1001.0
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == [frame, frame]
        assert len(fake.stream_contents("req-s2")) == 1
        row = await _row(db_engine, refused)
        assert row.pushed_version == row.version and row.delivery_mode == "stream"


async def test_a_busy_reply_to_a_finished_answer_only_delays_that_answer(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """收尾那一帧被说繁忙：别的回答照常收尾；这一条下一趟重推，选择卡等答案送到才排队。"""
    bot = await _bot(db_session)
    fake = BusyWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        refused, other = [await _stream(db_engine, bot, name) for name in ("s1", "s2")]
        await _complete(db_engine, refused, "甲答完了，选一个", CARD)
        await _complete(db_engine, other, "乙答完了")
        fake.busy.add("req-s1")
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s2") == [("乙答完了", True)]
        assert (await _row(db_engine, other)).finish_pushed_at is not None
        assert (await _row(db_engine, refused)).finish_pushed_at is None
        assert await _outbox_rows(db_engine) == {}

        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == [("甲答完了，选一个", True)] * 2
        assert len(fake.stream_contents("req-s2")) == 1
        assert (await _row(db_engine, refused)).finish_pushed_at is not None
        assert list(await _outbox_rows(db_engine)) == [f"{refused}:card:0"]


# ---- 写库就推 --------------------------------------------------------------


async def test_every_write_reaches_the_user_without_waiting_for_the_next_poll(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """轮询设成十分钟一次：正文、终稿、选择卡都只能靠写库时发的通知送出去。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service = GatewayWecomService(
        port=0,
        lease_interval=0.2,
        poll_interval=600.0,
        ws_config=WsConfig(url=await fake.start()),
        stop_grace_seconds=10,
    )
    running = asyncio.create_task(service.run())

    async def idle() -> None:
        # 上一趟还没结束时来的通知不再叠一趟（留给轮询补），所以等它走完再写下一笔。
        await _wait(lambda: all(job.done() for job in service._inflight.values()), timeout=15)

    try:
        await _wait(
            lambda: bot.id in service.runners and service.runners[bot.id].ws.state == "subscribed",
            timeout=15,
        )
        generation = service.runners[bot.id].generation
        task_id = await _stream(db_engine, bot, "s1", generation=generation)
        await _write(db_engine, task_id, "写到一半")
        await _wait(lambda: fake.stream_contents("req-s1"), timeout=15)
        await idle()
        await _complete(db_engine, task_id, "答完了，选一个", CARD)
        await _wait(lambda: fake.sent_cards(), timeout=15)
        assert fake.stream_contents("req-s1") == [
            ("写到一半" + msg("running_indicator"), False),
            ("答完了，选一个", True),
        ]
        assert [body["template_card"] for body in fake.sent_cards()] == [CARD]
        await idle()
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()


# ---- 主动消息的内容 ---------------------------------------------------------


async def test_card_blocks_in_a_message_are_shown_as_text(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """企微的普通消息画不了卡片块：数据写成文字发出去，用户不该看到一段 JSON。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="wecom",
            kind="send",
            dedupe_key="51:send:final",
            target={"chat_id": "zs"},
            payload={
                "markdown": "昨天的结果。\n\n"
                '```card:kpi\n{"items": [{"label": "订单", "value": 97}]}\n```\n\n以上。'
            },
        )
        await db_session.commit()
        await runner.outbox.consume()
    [body] = fake.sent_messages()
    content = body["markdown"]["content"]
    assert "昨天的结果。" in content and "以上。" in content
    assert "订单" in content and "97" in content
    assert "card:kpi" not in content and "{" not in content
