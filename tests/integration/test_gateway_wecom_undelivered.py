"""企微这一侧没送到（没回执、断线、换网关、收件人变了）时，消息该补的补、该拦的拦。

这里不起网关的后台循环：一条真连接，推送、出站、排空由用例一趟一趟地叫，结果只取决于这一趟。
"""

import contextlib
import functools
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from websockets.asyncio.server import ServerConnection

from coreman.core.bus import outbox, streams, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, TaskStream, User, UserIdentity, UserReached
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_wecom.runner import BotRunner, load_bot_info
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WeComWsClient, WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import FAST_WS, _bot, _stream_row, _wait
from tests.integration.test_gateway_wecom_delivery import _add_sends, _make_due, _outbox_rows
from tests.integration.worker_helpers import MASTER

GENERATION = 7
CARD = {"card_type": "vote_interaction", "task_id": "choice:1"}


class UnreliableWs(FakeWeComWs):
    """对 `lose` 选中的帧：收到了但不回执，`hang_up` 时收到就断开连接。"""

    lose: Callable[[dict[str, Any]], bool] | None = None
    hang_up = False

    async def _send(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        if self.lose is None or not self.lose(self.frames[-1]):
            await super()._send(ws, frame)
        elif self.hang_up:
            await ws.close()


class DeadStreamWs(FakeWeComWs):
    """`dead` 之后，推流帧的回执都是「流不存在」。"""

    dead = False

    async def _send(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        if self.dead and _is_stream(self.frames[-1]):
            frame = {**frame, "errcode": 846606, "errmsg": "stream not exist"}
        await super()._send(ws, frame)


def _is_send(frame: dict[str, Any]) -> bool:
    return frame["cmd"] == "aibot_send_msg"


def _is_stream(frame: dict[str, Any]) -> bool:
    return frame["cmd"] == "aibot_respond_msg"


@contextlib.asynccontextmanager
async def _connected(bot: Bot, fake: FakeWeComWs) -> AsyncIterator[BotRunner]:
    url = await fake.start()
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=url, **FAST_WS))
    async with service.factory() as session:
        info = await load_bot_info(session, Cipher(MASTER), bot.id)
    assert info is not None
    runner = BotRunner(service, info, GENERATION)
    # 会话频控与排空宽限不是这里要看的，去掉免得干等。
    runner.outbox.min_chat_interval = 0.0
    runner.errcode_grace = 0.0
    try:
        await runner.start()
        await _online(runner)
        yield runner
    finally:
        await runner.stop()
        await service._engine.dispose()
        await fake.stop()


async def _online(runner: BotRunner) -> None:
    await _wait(lambda: runner.ws.state == "subscribed")


def _lose(
    runner: BotRunner,
    fake: UnreliableWs,
    frames: Callable[[dict[str, Any]], bool],
    *,
    hang_up: bool = False,
) -> None:
    fake.lose, fake.hang_up = frames, hang_up
    if not hang_up:
        # 只在收不到回执的这一段缩短回执时限，不等真实的十秒；正常收发仍用原来的时限。
        runner.ws.send_confirmed = functools.partial(  # type: ignore[method-assign]
            WeComWsClient.send_confirmed, runner.ws, timeout=0.2
        )


async def _recover(runner: BotRunner, fake: UnreliableWs) -> None:
    fake.lose, fake.accepted["bot1"] = None, "sec"
    vars(runner.ws).pop("send_confirmed", None)
    await _online(runner)


async def _go_offline(runner: BotRunner, fake: FakeWeComWs) -> None:
    fake.accepted.clear()  # 断开之后也连不回来
    await fake.connections["bot1"].close()
    await _wait(lambda: runner.ws.state != "subscribed")


async def _stream(
    db_engine: AsyncEngine, bot: Bot, stream_id: str = "s1", *, generation: int = GENERATION
) -> int:
    """按 worker 的做法开一条流，已写出「正文」两个字。"""
    async with make_session_factory(db_engine)() as s:
        task = await tasks.enqueue(
            s,
            tasks.NewTask(
                bot_id=bot.id, kind="chat", payload={}, session_key="zs", dedupe_key=stream_id
            ),
        )
        assert task is not None
        await streams.create(
            s,
            task_id=task.id,
            bot_id=bot.id,
            platform="wecom",
            stream_id=stream_id,
            reply_context={"req_id": f"req-{stream_id}", "chat_id": "zs"},
            lease_generation=generation,
            running_since=datetime.now(UTC),
        )
        await streams.update(s, task.id, pending_text="正文")
        await s.commit()
        return int(task.id)


async def _complete(
    db_engine: AsyncEngine, task_id: int, final: str, card: dict[str, Any] | None = None
) -> None:
    async with make_session_factory(db_engine)() as s:
        await streams.complete(s, task_id, final_text=final, pending_card=card)
        await s.commit()


async def _row(db_engine: AsyncEngine, task_id: int) -> TaskStream:
    row = await _stream_row(db_engine, task_id)
    assert row is not None
    return row


async def _queued(db_engine: AsyncEngine) -> dict[str, Any]:
    """出站箱里要发的内容：幂等键 → 文字或卡片。"""
    rows = await _outbox_rows(db_engine)
    assert all(row.target == {"chat_id": "zs"} for row in rows.values())
    return {k: r.payload.get("markdown") or r.payload.get("card") for k, r in rows.items()}


def _texts(fake: FakeWeComWs) -> list[str]:
    return [body["markdown"]["content"] for body in fake.sent_messages()]


# ---- 主动消息 --------------------------------------------------------------


@pytest.mark.parametrize("hang_up", [False, True])
async def test_a_message_without_a_receipt_is_sent_again(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, hang_up: bool
) -> None:  # type: ignore[no-untyped-def]
    """发出去了却没等到回执：宁可多发一次也不能当成已送达，后台长任务的结果只有这一条路。"""
    bot = await _bot(db_session)
    fake = UnreliableWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        await _add_sends(
            db_engine,
            bot.id,
            [("51:send:final", {"markdown": "结果"}), ("52:send:final", {"markdown": "另一件事"})],
        )
        _lose(runner, fake, _is_send, hang_up=hang_up)
        await runner.outbox.consume()
        rows = await _outbox_rows(db_engine)
        lost, waiting = rows["51:send:final"], rows["52:send:final"]
        assert (lost.status, lost.attempts, lost.sent_at) == ("pending", 1, None)
        assert lost.last_error.startswith("delivery_unknown")
        # 连接多半已经不通：这一趟到此为止，后面的条目原样留着，不跟着耗重试额度。
        assert (waiting.status, waiting.attempts) == ("pending", 0)
        assert _texts(fake) == ["结果"]

        await _recover(runner, fake)
        await _make_due(db_engine)
        await runner.outbox.consume()
        assert {r.status for r in (await _outbox_rows(db_engine)).values()} == {"sent"}
        assert _texts(fake) == ["结果", "结果", "另一件事"]


@pytest.mark.parametrize("change", ["none", "left", "chat_moved", "account_rebound"])
async def test_a_private_message_is_dropped_when_the_recipient_changed_while_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, change: str
) -> None:  # type: ignore[no-untyped-def]
    """排队期间收件人停用、换了账号：内容不再发进原来那个私聊，别的消息照发。"""
    bot = await _bot(db_session)
    user = User(login_name="zs", display_name="收件人")
    db_session.add(user)
    await db_session.flush()
    identity = UserIdentity(user_id=user.id, platform="wecom", platform_user_id="zs")
    reached = UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="zs")
    db_session.add_all([identity, reached])
    await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="wecom",
        kind="send",
        dedupe_key="remind:1",
        target={
            "chat_id": "zs",
            "recipient_user_id": str(user.id),
            "recipient_platform_user_id": "zs",
        },
        payload={"markdown": "私人提醒"},
    )
    await db_session.commit()
    if change == "left":
        user.status = "disabled"
    elif change == "chat_moved":
        reached.platform_chat_id = "zs-new"
    elif change == "account_rebound":
        identity.platform_user_id = "zs-new"
    await db_session.commit()
    await _add_sends(db_engine, bot.id, [("group:1", {"markdown": "群通知"})])

    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        await runner.outbox.consume()
        rows = await _outbox_rows(db_engine)
    if change == "none":
        assert rows["remind:1"].status == "sent" and _texts(fake) == ["私人提醒", "群通知"]
    else:
        assert rows["remind:1"].status == "skipped" and rows["remind:1"].last_error
        assert _texts(fake) == ["群通知"]


# ---- 流 --------------------------------------------------------------------


@pytest.mark.parametrize("trouble", ["no_receipt", "hung_up", "offline"])
async def test_a_final_frame_without_a_receipt_is_pushed_again(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, trouble: str
) -> None:  # type: ignore[no-untyped-def]
    """最后一帧没确认送达就不算推完，否则用户看到的回答永远停在半截。"""
    bot = await _bot(db_session)
    fake = UnreliableWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        await _complete(db_engine, task_id, "正文，全部完成", CARD)
        if trouble == "offline":
            await _go_offline(runner, fake)
        else:
            _lose(runner, fake, _is_stream, hang_up=trouble == "hung_up")
        await runner.pusher.push_pending()
        row = await _row(db_engine, task_id)
        assert row.finish_pushed_at is None and row.pushed_version < row.version
        assert await _queued(db_engine) == {}  # 卡片也等终稿送到再发

        await _recover(runner, fake)
        await runner.pusher.push_pending()
        row = await _row(db_engine, task_id)
        assert row.finish_pushed_at is not None and row.pushed_version == row.version
        frames = fake.stream_contents("req-s1")
        assert frames == [("正文，全部完成", True)] * (1 if trouble == "offline" else 2)
        assert await _queued(db_engine) == {f"{task_id}:card:0": CARD}


async def test_an_unconfirmed_progress_frame_never_counts_as_delivered(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """进行中的帧没等到回执：同一版本重推；这时换成主动推送，要从头发起，不能少一段。"""
    bot = await _bot(db_session)
    fake = UnreliableWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        _lose(runner, fake, _is_stream)
        await runner.pusher.push_pending()
        row = await _row(db_engine, task_id)
        assert row.pushed_version < row.version
        assert len(fake.stream_contents("req-s1")) == 1

        await _go_offline(runner, fake)
        # 时钟拨过错误码的延迟预算：真送到了的帧这时才算数。
        runner.pusher.clock = lambda: time.monotonic() + 100.0
        await runner.drain()
        row = await _row(db_engine, task_id)
        assert row.delivery_mode == "proactive" and row.background_state["offset"] == 0


async def test_one_stream_without_a_receipt_stops_the_round(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """连接不通时不挨个去试（每条都要等满回执时限），恢复后一条都不少。"""
    bot = await _bot(db_session)
    fake = UnreliableWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        for stream_id in ("s1", "s2"):
            await _complete(db_engine, await _stream(db_engine, bot, stream_id), "完成")
        _lose(runner, fake, _is_stream)
        await runner.pusher.push_pending()
        assert len(fake.stream_contents("req-s1")) == 1
        assert fake.stream_contents("req-s2") == []

        await _recover(runner, fake)
        await runner.pusher.push_pending()
        assert fake.stream_contents("req-s1")[-1] == ("完成", True)
        assert fake.stream_contents("req-s2") == [("完成", True)]


async def test_an_answer_finished_while_the_gateway_was_changing_is_sent_as_a_message(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """上一任网关走了、worker 恰好写完：流属于断掉的连接推不动，完整答案改发普通消息，只发一次。"""
    bot = await _bot(db_session)
    task_id = await _stream(db_engine, bot, generation=GENERATION - 1)
    await _complete(db_engine, task_id, "正文，全部完成", CARD)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        await runner.pusher.push_pending()
        await runner.pusher.push_pending()
        assert await _queued(db_engine) == {
            f"{task_id}:send:final": "正文，全部完成",
            f"{task_id}:card:0": CARD,
        }
        row = await _row(db_engine, task_id)
        assert row.finish_pushed_at is not None and row.pushed_version == row.version

        await runner.outbox.consume()
        assert [body["msgtype"] for body in fake.sent_messages()] == ["markdown", "template_card"]
        assert not [f for f in fake.frames if _is_stream(f)]


async def test_a_dead_stream_that_finishes_later_sends_the_rest_as_a_message(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """流失效的错误码到达时数据库正好不可用，没交接成；之后写完的答案仍要补上没送到的那一段。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        await runner.pusher.push_pending()
        runner.pusher.clock = lambda: time.monotonic() + 100.0  # 第一帧算确认送达
        service, factory = runner.service, runner.service.factory

        def unavailable() -> None:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

        service.factory = unavailable  # type: ignore[assignment]
        await fake.respond_errcode("bot1", "req-s1", 846606, "stream not exist")
        await _wait(lambda: "s1" in runner.pusher.blocked)
        service.factory = factory

        await _complete(db_engine, task_id, "正文，全部完成")
        await runner.pusher.push_pending()
        assert await _queued(db_engine) == {f"{task_id}:send:final": "，全部完成"}
        assert (await _row(db_engine, task_id)).finish_pushed_at is not None
        assert len(fake.stream_contents("req-s1")) == 1  # 失效的流不再推


async def test_a_refused_final_frame_sends_the_rest_as_a_message_right_away(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """最后一帧的回执就是「流已结束」：同一趟里改发普通消息，只补用户还没看到的部分。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        await runner.pusher.push_pending()
        runner.pusher.clock = lambda: time.monotonic() + 100.0
        fake.reject_finish_frames(errcode=846608, errmsg="stream finished")
        await _complete(db_engine, task_id, "正文，全部完成", CARD)
        await runner.pusher.push_pending()
        assert await _queued(db_engine) == {
            f"{task_id}:send:final": "，全部完成",
            f"{task_id}:card:0": CARD,
        }
        assert (await _row(db_engine, task_id)).finish_pushed_at is not None


async def test_a_stream_that_dies_halfway_leaves_the_rest_to_the_worker(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """还没写完流就失效：改成主动推送、从已送达处接着发；当成写完了收尾的话，后面的答案没人送。"""
    bot = await _bot(db_session)
    fake = DeadStreamWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        await runner.pusher.push_pending()
        runner.pusher.clock = lambda: time.monotonic() + 100.0  # 第一帧算确认送达
        async with make_session_factory(db_engine)() as s:
            await streams.update(s, task_id, pending_text="正文，还在写")
            await s.commit()
        fake.dead = True
        await runner.pusher.push_pending()
        assert len(fake.stream_contents("req-s1")) == 2
        row = await _row(db_engine, task_id)
        assert not row.is_complete and row.delivery_mode == "proactive"
        assert row.background_state["offset"] == len("正文")
        assert row.finish_pushed_at is not None and row.pushed_version == row.version
        assert await _queued(db_engine) == {}


# ---- 排空 ------------------------------------------------------------------


@pytest.mark.parametrize("online", [True, False])
async def test_draining_delivers_an_answer_that_was_just_finished(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, online: bool
) -> None:  # type: ignore[no-untyped-def]
    """发布时回答刚写完还没推：排空推出最后一帧、跟上选择卡；连接已断就改发普通消息。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as runner:
        task_id = await _stream(db_engine, bot)
        await _complete(db_engine, task_id, "正文，全部完成", CARD)
        if not online:
            await _go_offline(runner, fake)
        await runner.drain()
    queued = await _queued(db_engine)
    if online:
        # 答案已经完整，不带「切换中」的尾巴。
        assert fake.stream_contents("req-s1") == [("正文，全部完成", True)]
        assert queued == {f"{task_id}:card:0": CARD}
    else:
        assert fake.stream_contents("req-s1") == []
        assert queued == {f"{task_id}:send:final": "正文，全部完成", f"{task_id}:card:0": CARD}
    row = await _row(db_engine, task_id)
    # 终稿归网关送完了：不翻成主动推送，下一任网关也不会再送一遍。
    assert row.delivery_mode == "stream"
    assert row.finish_pushed_at is not None and row.pushed_version == row.version
