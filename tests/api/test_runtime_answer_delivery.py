"""节点上的回答原样交到 worker 手里：驱动报错带着原来的状态码，长回答不会半路被当成没人要，
积压的内容读完才算完。"""

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from coreman.api.routers import runtime_protocol
from coreman.core.db import outage
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import ChatRequest, LiveConflictError, RelayClient, RelayError
from coreman.core.relay.sse import TextDelta
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import ReverseTransport
from runtime_daemon.agent import Agent
from runtime_daemon.daemon import Daemon
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.fakes.fake_relay import DONE, FINISH, _text
from tests.unit.runtime_daemon_support import make_daemon

SSE = {"status_code": 200, "content_type": "text/event-stream"}
# 真实时间的兜底上限：只在卡住时才等满，机器再忙也够用。
LIMIT = 15


def frame(seq: int, text: str = "", **extra: Any) -> dict[str, Any]:
    return {"seq": seq, "data": base64.b64encode(text.encode()).decode(), **extra}


class Worker:
    """员工收到一条消息：经真实的反向通道问节点，`received` 随到随记。"""

    def __init__(self, app, db_engine, node_id: str) -> None:
        self.app, self.node_id = app, uuid.UUID(node_id)
        self.sessions = make_session_factory(db_engine)
        self.received: list[str] = []
        self.reads = 0

    def factory(self):
        """每读一次库开一个会话：数一数，用例好知道 worker 又读过了。"""
        self.reads += 1
        return self.sessions()

    def relay(self) -> RelayClient:
        return RelayClient(
            transport=ReverseTransport(
                self.node_id, "claude", factory=self.factory, cipher=self.app.state.cipher
            )
        )

    async def ask(self, working_dir: str = "/home/ai/projects/demo-bot") -> str:
        request = ChatRequest(
            model="demo-model",
            system_prompt="",
            user_content="hello",
            working_dir=working_dir,
            session_id="session-1",
            backend="claude",
        )
        relay = self.relay()
        try:
            async for event in relay.chat_stream(request, total_timeout=3600):
                if isinstance(event, TextDelta):
                    self.received.append(event.text)
        finally:
            await relay.aclose()
        return "".join(self.received)


class Node:
    """节点这一侧由用例扮演：照协议领取命令、回传响应帧。"""

    def __init__(self, client, headers: dict[str, str]) -> None:
        self.client, self.headers = client, headers

    async def push(self, call: str, *frames: dict[str, Any]) -> None:
        response = await self.client.post(
            f"/api/runtime/calls/{call}/frames",
            headers=self.headers,
            json={"frames": list(frames)},
        )
        assert response.status_code == 200, response.text

    async def told_to_stop(self, call: str) -> bool:
        """报告这条还在跑，看平台要不要它停下。"""
        response = await self.client.post(
            "/api/runtime/poll", headers=self.headers, json={"running": [call], "slots": 0}
        )
        assert response.status_code == 200, response.text
        return call in response.json()["data"]["cancelled"]


@pytest.fixture
async def headers(client, db_session) -> dict[str, str]:
    _, _, headers = await enrollment(client, db_session)
    return headers


@pytest.fixture
def worker(app, db_engine, headers) -> Worker:
    return Worker(app, db_engine, headers["X-Runtime-ID"])


@pytest.fixture
async def asking(worker) -> AsyncIterator[Callable[..., asyncio.Task[str]]]:
    """在后台问一条；用例出错时也不留下还在等的请求。"""
    tasks: list[asyncio.Task[str]] = []

    def start(**kwargs: Any) -> asyncio.Task[str]:
        tasks.append(asyncio.create_task(worker.ask(**kwargs)))
        return tasks[-1]

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < deadline, f"没等到：{what}"
        await asyncio.sleep(0.005)


# ---- 驱动报错 ----


@pytest.fixture
async def daemon(app, headers, tmp_path: Path) -> AsyncIterator[Daemon]:
    """真的守护进程，直接对着真的平台接口领取和回传。"""
    daemon = make_daemon(tmp_path, node_id=headers["X-Runtime-ID"])
    daemon.socket_dir = tmp_path
    daemon.agents["claude"] = Agent(
        root=tmp_path / "projects",
        api_url="http://localhost",
        token="x" * 32,
        relay_id="relay-claude",
        home=tmp_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as daemon.http:
        yield daemon
        await daemon.cancel_all()


@pytest.mark.parametrize(
    "status,error,kind,shown",
    [
        (400, {"code": 400, "message": "messages array is required"}, RelayError, "HTTP 400: {}"),
        (409, {"code": "live_busy"}, LiveConflictError, "live_conflict: live_busy"),
        (500, {"code": 500, "message": "Empty response"}, RelayError, "HTTP 500: {}"),
    ],
    ids=["bad-request", "session-busy", "driver-failed"],
)
async def test_a_driver_refusal_reaches_the_worker_with_its_status(
    daemon, asking, tmp_path, monkeypatch, status, error, kind, shown
):
    """驱动没接这一轮：worker 要看到原来的状态码和原因，而不是把错误体当成一段空回答。"""
    body = json.dumps({"error": error})

    def refuse(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(status, text=body, headers={"content-type": "application/json"})

    # 守护进程经本机 socket 找驱动，这里换成假驱动。
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(refuse))
    turn = asking(working_dir=str(tmp_path / "projects" / "demo-bot"))
    assert (await asyncio.wait_for(daemon.poll_once(), LIMIT))["commands"], "节点没领到这条消息"
    with pytest.raises(RelayError) as refused:
        await asyncio.wait_for(turn, LIMIT)
    assert (type(refused.value), str(refused.value)) == (kind, shown.format(body))


@pytest.mark.parametrize(
    "path,status,send",
    [
        ("/steer", 409, lambda relay: relay.steer("session-1", "steer-1", "one more thing")),
        (
            "/live/close",
            404,
            lambda relay: relay.live_control(
                "close", {"session_id": "session-1", "reason": "user"}
            ),
        ),
    ],
    ids=["steer-not-taken", "background-session-gone"],
)
async def test_a_driver_that_did_not_act_is_not_reported_as_done(
    daemon, worker, monkeypatch, path, status, send
):
    """补的一句话那一轮没收、要结束的后台会话已经不在：worker 要知道没生效，不能当成办好了。"""

    def refuse(request: httpx.Request) -> httpx.Response:
        assert request.url.path == path
        return httpx.Response(status, json={"error": {"code": "not_taken"}})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(refuse))
    # 这个会话在当前驱动上有一轮在跑，插话才会转给驱动。
    daemon.task_info["turn"] = {
        "provider": "claude",
        "session_id": "session-1",
        "driver_gen": daemon.driver_gen["claude"],
    }
    relay = worker.relay()
    asked = asyncio.create_task(send(relay))
    try:
        assert (await asyncio.wait_for(daemon.poll_once(), LIMIT))["commands"], "节点没领到"
        assert await asyncio.wait_for(asked, LIMIT) is False
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)
        await relay.aclose()


# ---- 长回答 ----


async def test_an_answer_running_for_minutes_is_never_taken_for_abandoned(
    client, headers, worker, asking, monkeypatch
):
    """worker 一直在读，平台就不能把这条当成没人等：迟迟没有响应头、答到一半很久没有新内容，
    或者数据库断了一阵、节点比 worker 先读到库，都一样。"""
    clock = {"now": transport.now()}
    monkeypatch.setattr(transport, "now", lambda: clock["now"])
    # 节点来领取时，总当作数据库刚断过一阵：worker 这段时间续不上租。
    behind = timedelta(seconds=outage.WAIT_SECONDS)
    monkeypatch.setattr(runtime_protocol, "now", lambda: clock["now"] + behind)
    # 没有通知时 worker 隔这么久读一次：调短，不真等。
    for name in ("UNLISTENED_POLL_SECONDS", "FALLBACK_POLL_SECONDS"):
        monkeypatch.setattr(transport, name, 0.01)
    node, turn = Node(client, headers), asking()
    call = (await poll_command(client, headers))["id"]

    async def a_quiet_minute(when: str) -> None:
        for _ in range(12):
            clock["now"] += timedelta(seconds=5)
            # 第一次可能在拨钟之前就开始了；第三次开始时，第二次已经读完。
            enough = worker.reads + 3
            await until(lambda n=enough: worker.reads >= n or turn.done(), "worker 继续读")
            assert not await node.told_to_stop(call), f"{when}就被要求停下"

    await a_quiet_minute("还没有响应头")
    await node.push(call, frame(0, _text("first;"), **SSE))
    await until(lambda: worker.received == ["first;"] or turn.done(), "前半段回答")
    await a_quiet_minute("答到一半没有新内容")
    await node.push(call, frame(1, _text("last") + FINISH + DONE, done=True))
    assert await asyncio.wait_for(turn, LIMIT) == "first;last"


async def test_a_backlog_is_read_to_the_end_after_the_node_is_done(client, headers, worker, asking):
    """节点答得比 worker 读得快：收尾时还压着一批没读走的，一次读不完也要全部读到。"""
    node, turn = Node(client, headers), asking()
    call = (await poll_command(client, headers))["id"]
    pieces = [f"{index};" for index in range(runtime_protocol.MAX_BATCH_FRAMES)]
    frames = [frame(index, _text(piece)) for index, piece in enumerate(pieces)]
    # 响应头和收尾在同一批里：worker 开始读的时候，这条已是「完成」，内容一片都还没读。
    frames[0] |= SSE
    frames[-1] = frame(len(pieces) - 1, _text(pieces[-1]) + FINISH + DONE, done=True)
    await node.push(call, *frames)
    await asyncio.wait({turn}, timeout=LIMIT)
    assert worker.received == pieces
    assert turn.done() and turn.exception() is None
