"""企微长连接碰上坏数据、上层报错、断线时的表现：能不断的不断，断了也要自己连回来。"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection

from coreman.runtime.gateway_wecom.ws_client import (
    DeliveryUncertain,
    WeComWsClient,
    _default_connect,
)
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_ws_client import _client, _wait


class RawReplyWs(FakeWeComWs):
    """第一次订阅的应答换成任意原文，之后照常应答。"""

    def __init__(self, *, accepted: dict[str, str], first_reply: str) -> None:
        super().__init__(accepted=accepted)
        self.first_reply: str | None = first_reply

    async def _send(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        raw, self.first_reply = self.first_reply, None
        if raw is None:
            await super()._send(ws, frame)
        else:
            await ws.send(raw)


class SilentWs(FakeWeComWs):
    """收到主动消息但不回执。"""

    async def _send(self, ws: ServerConnection, frame: dict[str, Any]) -> None:
        if self.frames[-1]["cmd"] != "aibot_send_msg":
            await super()._send(ws, frame)


@contextlib.asynccontextmanager
async def _unstarted(fake: FakeWeComWs) -> AsyncIterator[tuple[WeComWsClient, list, list]]:
    """备好还没启动的客户端：用例先换掉某个回调再启动。"""
    client, frames, states = await _client(await fake.start(), fake)
    try:
        yield client, frames, states
    finally:
        await client.stop()
        await fake.stop()


async def _connect(client: WeComWsClient) -> None:
    await client.start()
    await _wait(lambda: client.state == "subscribed")


async def test_a_failing_message_handler_does_not_drop_the_connection() -> None:
    """入库时数据库抖一下只影响这一条：连接不断，下一条照常送到。"""
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, _, _):
        seen: list[str] = []

        async def on_frame(frame: dict[str, Any]) -> None:
            seen.append(frame["body"]["text"]["content"])
            if len(seen) == 1:
                raise RuntimeError("database unavailable")

        client.on_frame = on_frame
        await _connect(client)
        await fake.send_message("bot1", text="第一条")
        await _wait(lambda: seen == ["第一条"])
        await fake.send_message("bot1", text="第二条")
        await _wait(lambda: seen == ["第一条", "第二条"])
        assert client.connections == 1 and fake.subscribe_attempts == 1


async def test_a_failing_state_handler_does_not_stop_the_connection_loop() -> None:
    """连接状态写库失败只是运维页面不准：该连的照连、该收的照收。"""
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, frames, _):

        async def on_state(_state: str) -> None:
            raise RuntimeError("database unavailable")

        client.on_state = on_state
        await _connect(client)
        await fake.send_message("bot1", text="你好")
        await _wait(lambda: len(frames) == 1)
        assert client.connections == 1


async def test_a_failing_errcode_handler_does_not_drop_the_connection() -> None:
    """迟到的错误码要查库补投，这时库不可用也只影响这一次：连接不断，消息照收。"""
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, frames, _):
        codes: list[int] = []

        async def on_errcode(_req_id: str, errcode: int, _errmsg: str) -> None:
            codes.append(errcode)
            raise RuntimeError("database unavailable")

        client.on_errcode = on_errcode
        await _connect(client)
        await fake.respond_errcode("bot1", "late", 846606, "stream not exist")
        await fake.send_message("bot1", text="你好")
        await _wait(lambda: len(frames) == 1)
        assert codes == [846606]
        assert client.connections == 1 and fake.subscribe_attempts == 1


@pytest.mark.parametrize("raw", ["not json", "[1, 2]"], ids=["not_json", "not_an_object"])
async def test_a_malformed_frame_is_skipped_without_reconnecting(raw: str) -> None:
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, frames, _):
        await _connect(client)
        await fake.connections["bot1"].send(raw)
        await fake.send_message("bot1", text="正常消息")
        await _wait(lambda: len(frames) == 1)
        assert frames[0]["body"]["text"]["content"] == "正常消息"
        assert client.connections == 1 and fake.subscribe_attempts == 1


@pytest.mark.parametrize("raw", ["<html>", "[0]"], ids=["not_json", "not_an_object"])
async def test_an_unreadable_subscribe_reply_counts_as_rejected_and_is_retried(raw: str) -> None:
    fake = RawReplyWs(accepted={"bot1": "sec"}, first_reply=raw)
    async with _unstarted(fake) as (client, frames, states):
        await _connect(client)
        # 读不懂应答不能当成订阅成功：先记成被拒，退避后重连才算连上。
        assert states == ["connecting", "auth_failed", "connecting", "subscribed"]
        assert client.connections == 1 and fake.subscribe_attempts == 2
        await fake.send_message("bot1", text="你好")
        await _wait(lambda: len(frames) == 1)


async def test_an_unexpected_error_while_connecting_is_retried() -> None:
    """建连时冒出意料之外的错误：连接循环不能就此停掉，机器人要能自己连回来。"""
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, _, states):
        connect = _default_connect(client.config)
        attempts: list[str] = []

        def flaky(url: str) -> Any:
            attempts.append(url)
            if len(attempts) == 1:
                raise RuntimeError("unexpected")
            return connect(url)

        client._connect = flaky
        await _connect(client)
        assert states == ["connecting", "disconnected", "connecting", "subscribed"]


async def test_losing_the_connection_wakes_whoever_waits_for_a_receipt() -> None:
    """等回执时断线：马上知道结果未知，不用干等满回执时限才去重推。"""
    fake = SilentWs(accepted={"bot1": "sec"})
    async with _unstarted(fake) as (client, _, _):
        await _connect(client)
        frame = {"cmd": "aibot_send_msg", "headers": {"req_id": "r1"}, "body": {"chatid": "zs"}}
        sending = asyncio.create_task(client.send_confirmed(frame, timeout=60))
        await fake.wait_frame(lambda f: f["cmd"] == "aibot_send_msg")
        await fake.connections["bot1"].close()
        done, _ = await asyncio.wait({sending}, timeout=3)
        sending.cancel()
        assert done, "断线后还在等回执"
        with pytest.raises(DeliveryUncertain, match="delivery_unknown"):
            sending.result()
