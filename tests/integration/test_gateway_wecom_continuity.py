"""企微回答不中途断掉：健康的长连接不被掐，停机前把话收住，收尾帧被拒时补上没看到的部分。"""

import asyncio
import itertools
import time

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import leases, streams
from coreman.core.db.models import BotLease, ProcessInstance
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import (
    _bot,
    _seed_stream,
    _start,
    _stream_row,
    _wait,
    _wait_first_frame,
)
from tests.integration.test_ws_client import _client


async def test_a_quiet_connection_stays_up_while_pings_are_answered() -> None:
    """没人说话时只有心跳的回包：这也算有动静，看门狗不能把好好的连接掐断。"""
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    client, _, states = await _client(
        await fake.start(), fake, ping_interval=0.01, watchdog_interval=0.01, idle_timeout=90.0
    )

    def pings() -> int:
        return sum(frame["cmd"] == "ping" for frame in fake.frames)

    # 每看一次时钟算过了五秒，两次回包之间也有空闲；看门狗与心跳同频，机器再忙也不会凭空超时。
    ticks = itertools.count(step=5)
    client.clock = lambda: float(next(ticks))
    try:
        await client.start()
        await _wait(lambda: pings() >= 30, timeout=10)
        assert states == ["connecting", "subscribed"]
        assert client.connections == 1 and fake.subscribe_attempts == 1
    finally:
        await client.stop()
        await fake.stop()


async def test_a_stopping_gateway_ends_the_running_answer_and_returns_the_lease(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """发布时进程直接收到停止信号：在答的先收尾，租约当场交还，新网关不用等它过期。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service, running = await _start(await fake.start())
    try:
        await _wait(lambda: "bot1" in fake.connections and bool(service.runners))
        service.runners[bot.id].errcode_grace = 0.0  # 迟到的错误码不是这里要看的，不干等
        req = await fake.send_message("bot1", text="hi", msgid="m1")
        task_id = await _seed_stream(db_engine, bot.id, service, req)
        await _wait(lambda: bool(fake.stream_contents(req)))
        service.request_stop("SIGTERM")
        await asyncio.wait_for(running, 15)

        content, finished = fake.stream_contents(req)[-1]
        assert finished and content.startswith("正文") and content.endswith(msg("drain_suffix"))
        row = await _stream_row(db_engine, task_id)
        assert row and row.finish_pushed_at is not None
        # 余下的回答由 worker 从这里接着发。
        assert row.delivery_mode == "proactive" and row.background_state["offset"] == len("正文")
        async with make_session_factory(db_engine)() as s:
            lease = await s.get(BotLease, bot.id)
            assert lease and lease.holder_instance is None and lease.released_at is not None
            assert await leases.acquirable(s, "wecom") == [bot.id]
            # 运维页面上这个实例是已停止，不是失联。
            instance = await s.get(ProcessInstance, service.instance_id)
            assert instance and instance.stopped_at is not None
    finally:
        if not running.done():
            service.request_stop("test")
            await asyncio.wait_for(running, 15)
        await fake.stop()


async def test_a_refused_final_frame_sends_everything_the_user_has_not_seen(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """上一帧之后又写了一段才答完，最后一帧却被判流已结束：从用户看到的地方接着补，一段不漏。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service, running = await _start(await fake.start())
    try:
        await _wait(lambda: "bot1" in fake.connections and bool(service.runners))
        req = await fake.send_message("bot1", text="hi", msgid="m1")
        task_id = await _seed_stream(db_engine, bot.id, service, req)
        await _wait_first_frame(service, bot.id, fake, req)
        # 时钟往后拨过错误码的延迟预算：第一帧「正文」算确认送达。
        service.runners[bot.id].pusher.clock = lambda: time.monotonic() + 100.0
        fake.reject_finish_frames(errcode=846608, errmsg="stream finished")
        full = "正文，还有一段，全部完成"
        async with make_session_factory(db_engine)() as s:
            # worker 收尾就是这样写的：最后一版正文与终稿同一个事务。
            await streams.update(s, task_id, pending_text=full)
            await streams.complete(s, task_id, final_text=full)
            await s.commit()

        async def handed_over() -> bool:
            row = await _stream_row(db_engine, task_id)
            return row is not None and row.finish_pushed_at is not None

        await _wait(handed_over)
        await _wait(lambda: bool(fake.sent_messages()))
        assert fake.sent_messages() == [
            {"chatid": "zs", "msgtype": "markdown", "markdown": {"content": full[len("正文") :]}}
        ]
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()
