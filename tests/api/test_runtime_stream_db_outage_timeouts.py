"""库断开的那段时间不算节点没有动静：等库恢复后照常读下去；节点真的不出声，照样按时收场。"""

import asyncio
import base64
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select

from coreman.core.db import outage
from coreman.core.db.models import RuntimeCall
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import ChatRequest, RelayClient, RelayError
from coreman.core.relay.sse import TextDelta
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import ReverseTransport
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.fakes.fake_relay import DONE, FINISH, _text

READ_TIMEOUT = 60.0
# 比读超时长，但还在 worker 愿意等库恢复的时限内。
OUTAGE = 80.0
assert READ_TIMEOUT < OUTAGE < outage.WAIT_SECONDS


class Database:
    """worker 这边的会话工厂：断开期间一律连不上，恢复后照常；记下用过几次、是不是正在用。"""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self.factory = factory
        self.down, self.busy, self.uses = False, False, 0
        self.refused = asyncio.Event()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[Any]:
        if self.down:
            self.refused.set()
            raise sa_exc.DisconnectionError("connection refused")
        self.busy, self.uses = True, self.uses + 1
        try:
            async with self.factory() as session:
                yield session
        finally:
            self.busy = False


class Turn:
    """正在答的一轮：worker 用平时的客户端读，节点由用例扮演；事件循环的时钟可以往前拨。"""

    def __init__(self, client, headers: dict[str, str], database: Database, relay: RelayClient):
        self.client, self.headers, self.database = client, headers, database
        self.relay = relay
        self.received: list[str] = []
        self.call_id, self.seq, self.ahead = "", 0, 0.0
        self.reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        request = ChatRequest(
            model="demo-model",
            system_prompt="",
            user_content="hello",
            working_dir="/home/ai/projects/demo-bot",
            session_id="session-1",
            backend="claude",
        )
        async for event in self.relay.chat_stream(
            request, total_timeout=3600, read_timeout=READ_TIMEOUT
        ):
            if isinstance(event, TextDelta):
                self.received.append(event.text)

    async def claimed(self) -> None:
        self.call_id = (await poll_command(self.client, self.headers))["id"]

    async def says(self, text: str, *, done: bool = False) -> None:
        """节点送回一段回答。"""
        frame = {
            "seq": self.seq,
            "data": base64.b64encode((text + (FINISH + DONE if done else "")).encode()).decode(),
            "done": done,
        }
        if self.seq == 0:
            frame |= {"status_code": 200, "content_type": "text/event-stream"}
        self.seq += 1
        response = await self.client.post(
            f"/api/runtime/calls/{self.call_id}/frames", headers=self.headers, json=frame
        )
        assert response.status_code == 200, response.text

    async def until(self, condition: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 5
        while not condition():
            if self.reading.done():
                self.reading.result()
            assert time.monotonic() < deadline, f"没等到：{what}"
            await asyncio.sleep(0.005)

    async def read_again(self) -> None:
        """又读过两次库：前一次读完该做的判断都做过了。"""
        seen = self.database.uses
        await self.until(lambda: self.database.uses >= seen + 2, "接着读库")

    async def silence(self, seconds: float) -> None:
        """库好好的，节点一直没动静。拨表时不能正读着库，否则会算成读库用的时间。"""
        await self.until(lambda: not self.database.busy, "读完库、等节点")
        self.ahead += seconds

    async def outage(self) -> None:
        """库断开 OUTAGE 秒后恢复。"""
        self.database.refused.clear()
        self.database.down = True
        await self.until(self.database.refused.is_set, "读库被拒")
        self.database.down = False
        self.ahead += OUTAGE
        await self.read_again()


@pytest.fixture
async def turn(client, db_session, app, db_engine, monkeypatch) -> AsyncIterator[Turn]:
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 0.02)
    monkeypatch.setattr(transport, "UNLISTENED_POLL_SECONDS", 0.02)
    _, body, headers = await enrollment(client, db_session)
    database = Database(make_session_factory(db_engine))
    reverse = ReverseTransport(
        uuid.UUID(body["node_id"]),
        "claude",
        factory=database,  # type: ignore[arg-type]
        cipher=app.state.cipher,
    )
    turn = Turn(client, headers, database, RelayClient(transport=reverse))
    loop = asyncio.get_running_loop()
    clock = loop.time
    monkeypatch.setattr(loop, "time", lambda: clock() + turn.ahead)
    yield turn
    turn.reading.cancel()
    await asyncio.gather(turn.reading, return_exceptions=True)
    await turn.relay.aclose()


async def test_an_answer_goes_on_after_an_outage_longer_than_the_read_timeout(turn):
    await turn.claimed()
    await turn.says(_text("first half"))
    await turn.until(lambda: turn.received == ["first half"], "前半段")
    await turn.outage()
    await turn.says(_text(", second half"), done=True)
    await asyncio.wait_for(turn.reading, 5)
    assert "".join(turn.received) == "first half, second half"


async def test_a_turn_not_yet_answered_survives_the_same_outage(turn):
    """节点已经接下、还没开始回：等回应的时限同样不算库断开的那段。"""
    await turn.claimed()
    await turn.read_again()
    await turn.outage()
    await turn.says(_text("here it is"), done=True)
    await asyncio.wait_for(turn.reading, 5)
    assert turn.received == ["here it is"]


@pytest.mark.parametrize("answering", [True, False], ids=["midway", "not_yet_answered"])
async def test_silence_before_and_after_an_outage_still_adds_up(turn, db_session, answering):
    """只是不算断开的那段，不是从头再等：断开前后加起来没动静够久，就当节点没有响应。"""
    await turn.claimed()
    if answering:
        await turn.says(_text("first half"))
        await turn.until(lambda: turn.received == ["first half"], "前半段")
    else:
        await turn.read_again()
    await turn.silence(40)
    await turn.outage()
    await turn.silence(30)
    with pytest.raises(RelayError, match="60 秒无字节"):
        await asyncio.wait_for(turn.reading, 5)
    status = select(RuntimeCall.status).where(RuntimeCall.id == uuid.UUID(turn.call_id))
    assert await db_session.scalar(status) == "cancelled"
