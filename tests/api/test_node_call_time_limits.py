"""调节点的时限：不能干活的节点当场回绝；领走后慢一点照样等，两分钟没动静才放弃。

节点这一侧由用例扮演：照协议领取命令、回传响应帧。
"""

import asyncio
import base64
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import RelayServer, RuntimeCall, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay import client as relay_client
from coreman.core.relay.client import ChatRequest, RelayError
from coreman.core.relay.sse import TextDelta
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import NODE_OFFLINE, now
from coreman.runtime.worker.service import default_relay_client
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.fakes.fake_relay import DONE, FINISH, _text


async def instance(client, db_session) -> tuple[RelayServer, dict[str, str]]:
    """注册一个在线节点，取它的 Claude 实例与节点凭证。"""
    _, body, headers = await enrollment(client, db_session)
    relay = await db_session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == uuid.UUID(body["node_id"]),
            RelayServer.model_provider == "claude",
        )
    )
    return relay, headers


async def converse(relay: RelayServer, received: list[str], total_timeout: float = 3600.0) -> str:
    """按 worker 平时的接线发一轮，空闲时限用默认的；`received` 随到随记。"""
    request = ChatRequest(
        model="m",
        system_prompt="s",
        user_content="hi",
        working_dir="/data/demo-bot",
        session_id="s-1",
        backend="claude",
    )
    caller = default_relay_client(relay)
    try:
        async for event in caller.chat_stream(request, total_timeout=total_timeout):
            if isinstance(event, TextDelta):
                received.append(event.text)
    finally:
        await caller.aclose()
    return "".join(received)


async def push(client, headers, call_id: str, text: str, **extra: Any) -> None:
    frame = {"seq": 0, "data": base64.b64encode(text.encode()).decode(), "status_code": 200}
    response = await client.post(
        f"/api/runtime/calls/{call_id}/frames",
        headers=headers,
        json={**frame, "content_type": "text/event-stream", **extra},
    )
    assert response.status_code == 200, response.text


async def until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "等待的条件一直没有成立"
        await asyncio.sleep(0.01)


async def stop(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class SkippedTime:
    """平台等节点动静时不真等：每等一次就把时钟拨快 5 秒，拨够数为止。"""

    STEP = 5.0

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        loop = asyncio.get_running_loop()
        clock = loop.time
        self.wait_event = transport.wait_event
        self.passed = self.target = 0.0
        self.settled = False
        monkeypatch.setattr(loop, "time", lambda: clock() + self.passed)
        monkeypatch.setattr(transport, "wait_event", self._wait)
        # 整轮的总时限按系统的单调时钟算，跟着一起拨。
        ticking = SimpleNamespace(monotonic=lambda: time.monotonic() + self.passed)
        monkeypatch.setattr(relay_client, "time", ticking)

    async def _wait(self, event: asyncio.Event, timeout: float) -> bool:  # noqa: ASYNC109
        if self.passed >= self.target:
            # 拨完之后它又看过一眼、仍决定接着等。
            self.settled = True
            return await self.wait_event(event, min(timeout, 0.05))
        self.passed += self.STEP
        for _ in range(3):  # 到点的定时器先跑
            await asyncio.sleep(0)
        return event.is_set()

    async def skip(self, seconds: float, reading: asyncio.Task[Any]) -> None:
        self.target, self.settled = self.passed + seconds, False
        await until(lambda: self.settled or reading.done())


@pytest.mark.parametrize("why", ["offline", "disabled"])
async def test_a_node_that_cannot_work_refuses_on_the_spot(client, db_session, db_engine, why):
    relay, _ = await instance(client, db_session)
    change = {
        "offline": {"heartbeat_at": now() - timedelta(minutes=2)},
        "disabled": {"is_active": False},
    }[why]
    await db_session.execute(update(RuntimeNode).values(**change))
    await db_session.commit()
    with pytest.raises(RelayError, match="HTTP 503") as caught:
        await asyncio.wait_for(converse(relay, []), 10)
    # 带着原因：回复里说的是运行时离线，不是连接失败。
    assert caught.value.unavailable == NODE_OFFLINE
    # 没有排过队：节点回来之后不会再把这句话跑一遍。
    assert await db_session.scalar(select(RuntimeCall.id)) is None


async def test_a_node_may_take_its_time_before_the_first_word(client, db_session, monkeypatch):
    """排了一分半钟才被领走，又想了一分多钟才说第一个字：两段各算各的时限，回答照样收得到。"""
    relay, headers = await instance(client, db_session)
    clock = SkippedTime(monkeypatch)
    reading = asyncio.create_task(converse(relay, []))
    try:
        await clock.skip(90, reading)
        command = await poll_command(client, headers)
        await clock.skip(100, reading)
        await push(
            client, headers, command["id"], "".join([_text("想好了"), FINISH, DONE]), done=True
        )
        assert await asyncio.wait_for(reading, 10) == "想好了"
    finally:
        await stop(reading)


@pytest.mark.parametrize("said", [[], ["半截"]], ids=["before_the_first_word", "midway"])
async def test_a_node_silent_for_two_minutes_is_given_up(
    client, db_session, db_engine, monkeypatch, said
):
    relay, headers = await instance(client, db_session)
    clock = SkippedTime(monkeypatch)
    received: list[str] = []
    reading = asyncio.create_task(converse(relay, received))
    try:
        command = await poll_command(client, headers)
        for text in said:
            await push(client, headers, command["id"], _text(text))
        await until(lambda: received == said)
        await clock.skip(100, reading)
        assert not reading.done()
        await clock.skip(30, reading)
        with pytest.raises(RelayError, match="120 秒无字节"):
            await asyncio.wait_for(reading, 10)
    finally:
        await stop(reading)
    assert received == said
    # 节点下一次来问就知道要停手，不会没人等结果还在跑。
    async with make_session_factory(db_engine)() as session:
        assert await session.scalar(select(RuntimeCall.status)) == "cancelled"


async def test_a_turn_that_keeps_talking_runs_until_its_own_limit(client, db_session, monkeypatch):
    """一直有动静的长任务不会被提前掐断，到了员工自己的总时限才停。"""
    relay, headers = await instance(client, db_session)
    clock = SkippedTime(monkeypatch)
    received: list[str] = []
    reading = asyncio.create_task(converse(relay, received, total_timeout=800.0))
    try:
        command = await poll_command(client, headers)
        for seq in range(7):
            await clock.skip(100, reading)
            await push(client, headers, command["id"], _text(str(seq)), seq=seq)
            await until(lambda sent=seq + 1: len(received) == sent or reading.done())
            assert not reading.done()
        # 离上一段还不到两分钟：停下来是因为总时限，不是因为没动静。
        await clock.skip(105, reading)
        with pytest.raises(RelayError, match="总时长超过 800 秒"):
            await asyncio.wait_for(reading, 10)
    finally:
        await stop(reading)
    assert received == [str(seq) for seq in range(7)]
