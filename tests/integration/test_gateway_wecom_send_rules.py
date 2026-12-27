"""企微网关发什么、什么时候发：会话限速、只发自己机器人的回答、转后台时原消息怎么收尾。

不起网关的后台循环：一条真连接，出站、推送、排空由用例一趟一趟地叫；间隔用可控时钟，不真等。
"""

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import outbox, streams, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, OutboxItem, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom.runner import BotRunner, load_bot_info
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import DeliveryRejected, WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _bot, _stream_row, _wait
from tests.integration.test_gateway_wecom_delivery import _make_due, _outbox_rows
from tests.integration.worker_helpers import MASTER

GENERATION = 7


@contextlib.asynccontextmanager
async def _connected(bot: Bot, fake: FakeWeComWs) -> AsyncIterator[BotRunner]:
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start()))
    async with service.factory() as session:
        info = await load_bot_info(session, Cipher(MASTER), bot.id)
    assert info is not None
    runner = BotRunner(service, info, GENERATION)
    runner.errcode_grace = 0.0  # 排空后等迟到的错误码不是这里要看的
    try:
        await runner.start()
        await _wait(lambda: runner.ws.state == "subscribed", timeout=15)
        yield runner
    finally:
        await runner.stop()
        await service._engine.dispose()
        await fake.stop()


# ---- 会话限速 --------------------------------------------------------------


async def _queue(db_engine: AsyncEngine, bot: Bot, *items: tuple[str, str, str]) -> datetime:
    """按 (幂等键, 会话, 正文) 排队，返回此刻的数据库时间。"""
    async with make_session_factory(db_engine)() as s:
        for key, chat_id, text in items:
            await outbox.add(
                s,
                bot_id=bot.id,
                platform="wecom",
                kind="send",
                dedupe_key=key,
                target={"chat_id": chat_id},
                payload={"markdown": text},
            )
        await s.commit()
        return (await s.execute(select(func.now()))).scalar_one()


async def _consume(runner: BotRunner) -> None:
    """跑一趟出站；放回队列时没推迟的话这一趟永远停不下来，限时让它自己报错。"""
    await asyncio.wait_for(runner.outbox.consume(), 10)


def _arrived(fake: FakeWeComWs) -> list[tuple[str, str]]:
    return [(body["chatid"], body["markdown"]["content"]) for body in fake.sent_messages()]


async def test_messages_to_one_chat_are_spaced_a_second_apart(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """长回答分几段连发：同一会话隔 1 秒一条，不去撞平台的频控；别的会话不受影响。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        clock = [1000.0]
        runner.outbox.clock = lambda: clock[0]
        queued_at = await _queue(
            db_engine,
            bot,
            ("51:send:0", "zs", "第一段"),
            ("51:send:1", "zs", "第二段"),
            ("52:send:0", "ls", "别的会话"),
        )
        await _consume(runner)
        assert _arrived(fake) == [("zs", "第一段"), ("ls", "别的会话")]
        second = (await _outbox_rows(db_engine))["51:send:1"]
        # 只是晚点发，不算失败，不消耗重试额度。
        assert (second.status, second.attempts) == ("pending", 0)
        assert second.not_before >= queued_at + timedelta(seconds=1)

        # 就算库里到点了，间隔不够也还是不发。
        clock[0] = 1000.9
        await _make_due(db_engine)
        await _consume(runner)
        assert len(_arrived(fake)) == 2

        clock[0] = 1001.0
        await _make_due(db_engine)
        await _consume(runner)
        assert _arrived(fake)[2:] == [("zs", "第二段")]
        rows = await _outbox_rows(db_engine)
        assert {(r.status, r.attempts) for r in rows.values()} == {("sent", 0)}


@pytest.mark.parametrize(("errcode", "failures"), [(846607, 0), (45009, 0), (45033, 0), (-1, 1)])
async def test_a_chat_refused_for_frequency_is_left_alone_for_ten_seconds(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, errcode: int, failures: int
) -> None:  # type: ignore[no-untyped-def]
    """平台说发太快（或系统繁忙）：这个会话静默 10 秒再接着发，静默期里再发只会继续被拒。

    限流不计失败；系统繁忙不是限流，照常算一次失败。
    """
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        clock = [990.0]
        runner.outbox.clock = lambda: clock[0]
        # 多半是先发成功过几条才被拒：上一条的间隔早过了，不能盖掉静默期。
        await _queue(db_engine, bot, ("50:send:0", "zs", "更早的一条"))
        await _consume(runner)
        assert _arrived(fake) == [("zs", "更早的一条")]
        fake.frames.clear()

        clock[0] = 1000.0
        fake.send_rejections.append((errcode, "too frequent"))
        queued_at = await _queue(
            db_engine,
            bot,
            ("51:send:0", "zs", "第一条"),
            ("52:send:0", "zs", "第二条"),
            ("53:send:0", "ls", "别的会话"),
        )
        await _consume(runner)
        assert _arrived(fake) == [("zs", "第一条"), ("ls", "别的会话")]
        rows = await _outbox_rows(db_engine)
        refused, waiting = rows["51:send:0"], rows["52:send:0"]
        assert (refused.status, refused.attempts) == ("pending", failures)
        # 后一条没去碰平台：推迟到静默期结束，不算失败。
        assert (waiting.status, waiting.attempts) == ("pending", 0)
        assert waiting.not_before >= queued_at + timedelta(seconds=10)

        # 被拒那条自己的退避只有 2 秒，到点了也要等静默期过完。
        clock[0] = 1009.9
        await _make_due(db_engine)
        await _consume(runner)
        assert len(_arrived(fake)) == 2

        for later in (1010.0, 1011.0):
            clock[0] = later
            await _make_due(db_engine)
            await _consume(runner)
        assert _arrived(fake)[2:] == [("zs", "第一条"), ("zs", "第二条")]
        rows = await _outbox_rows(db_engine)
        assert {key: (r.status, r.attempts) for key, r in rows.items()} == {
            "50:send:0": ("sent", 0),
            "51:send:0": ("sent", failures),
            "52:send:0": ("sent", 0),
            "53:send:0": ("sent", 0),
        }


async def _limited_since(db_engine: AsyncEngine, key: str, minutes: float) -> None:
    """把这条第一次被限流的时刻挪到 `minutes` 分钟前。"""
    async with make_session_factory(db_engine)() as s:
        item = (await s.execute(select(OutboxItem).filter_by(dedupe_key=key))).scalar_one()
        since = datetime.now(UTC) - timedelta(minutes=minutes)
        item.payload = {**item.payload, outbox.LIMITED_SINCE: since.timestamp()}
        await s.commit()


async def test_a_message_refused_for_frequency_is_given_up_after_half_an_hour(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """限流再多次也不判失败；从第一次被限流起满 30 分钟才放弃，写明原因，后一段照常发出。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        clock = [1000.0]
        runner.outbox.clock = lambda: clock[0]
        await _queue(db_engine, bot, ("51:send:0", "zs", "第一段"), ("51:send:1", "zs", "第二段"))

        async def refused_again() -> OutboxItem:
            clock[0] += 60
            fake.send_rejections.append((846607, "too frequent"))
            await _make_due(db_engine)
            await _consume(runner)
            return (await _outbox_rows(db_engine))["51:send:0"]

        for _ in range(outbox.MAX_ATTEMPTS + 2):
            row = await refused_again()
            assert (row.status, row.attempts) == ("pending", 0)
        await _limited_since(db_engine, "51:send:0", 29)
        assert (await refused_again()).status == "pending"
        await _limited_since(db_engine, "51:send:0", 30)
        row = await refused_again()
        assert row.status == "failed"
        assert "errcode=846607" in row.last_error and "持续限流，已放弃" in row.last_error

        clock[0] += 60
        await _make_due(db_engine)
        await _consume(runner)
        assert _arrived(fake)[-1] == ("zs", "第二段")
        assert (await _outbox_rows(db_engine))["51:send:1"].status == "sent"


async def test_a_late_frequency_refusal_does_not_requeue_a_settled_message(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """等回执时这一条已经有了结论（例如被回收后判了失败）：迟到的限流不能把它放回队列。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        await _queue(db_engine, bot, ("51:send:0", "zs", "第一段"))

        async def settled_meanwhile(frame: dict[str, Any]) -> None:
            async with make_session_factory(db_engine)() as s:
                await s.execute(update(OutboxItem).values(status="failed", last_error="已判失败"))
                await s.commit()
            raise DeliveryRejected(846607, "too frequent")

        monkeypatch.setattr(runner.ws, "send_confirmed", settled_meanwhile)
        await _consume(runner)
        row = (await _outbox_rows(db_engine))["51:send:0"]
        assert (row.status, row.last_error) == ("failed", "已判失败")


# ---- 流 --------------------------------------------------------------------


async def _stream(db_engine: AsyncEngine, bot_id: uuid.UUID, name: str, text: str) -> int:
    """按 worker 的做法开一条流，已写出 `text`。"""
    async with make_session_factory(db_engine)() as s:
        task = await tasks.enqueue(
            s,
            tasks.NewTask(
                bot_id=bot_id, kind="chat", payload={}, session_key="zs", dedupe_key=name
            ),
        )
        assert task is not None
        await streams.create(
            s,
            task_id=task.id,
            bot_id=bot_id,
            platform="wecom",
            stream_id=name,
            reply_context={"req_id": f"req-{name}", "chat_id": "zs"},
            lease_generation=GENERATION,
            running_since=datetime.now(UTC),
        )
        await streams.update(s, task.id, pending_text=text)
        await s.commit()
        return int(task.id)


async def _row(db_engine: AsyncEngine, task_id: int) -> TaskStream:
    row = await _stream_row(db_engine, task_id)
    assert row is not None
    return row


def _pushed_to(fake: FakeWeComWs) -> list[str]:
    return [f["headers"]["req_id"] for f in fake.frames if f["cmd"] == "aibot_respond_msg"]


async def test_only_this_bots_answers_go_through_its_connection(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """两个机器人都有回答在等：推送和排空都只碰自己的，用甲的连接发乙的回答平台不认。"""
    mine = await _bot(db_session)
    other = Bot(
        bot_key="other_bot",
        platform="wecom",
        name="另一个",
        created_by=mine.created_by,
        model="vllm/claude-sonnet-4-6",
        working_dir="/d",
        credentials_enc=Cipher(MASTER).encrypt(
            json.dumps({"bot_id": "bot2", "secret": "sec2"}), CREDENTIALS_AAD
        ),
    )
    db_session.add(other)
    await db_session.commit()
    others_task = await _stream(db_engine, other.id, "other", "乙的回答")
    my_task = await _stream(db_engine, mine.id, "mine", "甲的回答")
    untouched = await _row(db_engine, others_task)

    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(mine, fake) as runner:
        await runner.pusher.push_pending()
        assert _pushed_to(fake) == ["req-mine"]
        await runner.drain()
        assert _pushed_to(fake) == ["req-mine", "req-mine"]

    assert (await _row(db_engine, my_task)).finish_pushed_at is not None
    row = await _row(db_engine, others_task)
    # 乙的回答还在等它自己的网关来推。
    assert (row.version, row.pushed_version) == (untouched.version, untouched.pushed_version)
    assert row.delivery_mode == "stream" and row.finish_pushed_at is None


@pytest.mark.parametrize("finished", [False, True], ids=["still_writing", "just_finished"])
async def test_the_closing_frame_of_a_backgrounded_answer_stops_at_the_handover_point(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, finished: bool
) -> None:  # type: ignore[no-untyped-def]
    """转后台后又写了新内容才轮到收尾：新内容归后续消息，原消息里不能再出现一遍。"""
    bot = await _bot(db_session)
    handed_over, later = "交接之前写的。", "交接之后写的。"
    suffix = msg("timeout_background_progress")
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot.id, "s1", handed_over)
        async with make_session_factory(db_engine)() as s:
            state: dict[str, Any] = {
                "mode": "incremental",
                "offset": len(handed_over),
                "finish_suffix": suffix,
                "switched_at": datetime.now(UTC).isoformat(),
            }
            await streams.update(s, task_id, delivery_mode="proactive", background_state=state)
            await streams.update(s, task_id, pending_text=handed_over + later)
            if finished:
                await streams.complete(s, task_id, final_text=handed_over + later + "完成。")
            await s.commit()
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1") == [
            (handed_over + msg("running_indicator") + suffix, True)
        ]
    row = await _row(db_engine, task_id)
    assert row.finish_pushed_at is not None
    assert row.background_state["offset"] == len(handed_over)  # 后续消息从这里接着发
