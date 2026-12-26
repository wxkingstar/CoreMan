"""回答边写边出：驱动说出一段，平台当时就收到一段，不攒到写满一批或整轮答完才送。"""

import asyncio
import base64
import json
import time

import httpx
import pytest

from runtime_daemon.agent import Agent
from runtime_daemon.daemon import FrameBatcher
from tests.unit.runtime_daemon_support import make_daemon

# 真实时间的兜底上限：只在卡住时才等满，机器再忙也够用。
LIMIT = 10


async def until(condition, what: str) -> None:
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < deadline, f"没等到：{what}"
        await asyncio.sleep(0.002)


class Platform:
    """假平台：记下收到的响应帧；`answering` 清掉时收到了也先不回，像网络慢的时候。"""

    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.requests = 0
        self.answering = asyncio.Event()
        self.answering.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/runtime/calls/chat-1/frames"
        self.requests += 1
        await self.answering.wait()
        self.frames += json.loads(request.content)["frames"]
        return httpx.Response(200, json={"code": 0, "data": None})

    @property
    def reply(self) -> str:
        return b"".join(base64.b64decode(frame["data"]) for frame in self.frames).decode()


class Driver:
    """假驱动：`say` 什么就流出什么，None 是答完；`taken` 是守护进程已经收走几段。"""

    def __init__(self) -> None:
        self.pieces: asyncio.Queue[str | None] = asyncio.Queue()
        self.taken = 0

    def say(self, piece: str | None) -> None:
        self.pieces.put_nowait(piece)

    async def stream(self):
        while (piece := await self.pieces.get()) is not None:
            yield piece.encode()
            self.taken += 1

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=self.stream()
        )


@pytest.fixture
async def platform():
    return Platform()


@pytest.fixture
async def driver(monkeypatch):
    driver = Driver()
    # 守护进程经本机 socket 找驱动，这里换成假驱动。
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(driver.handle)
    )
    return driver


@pytest.fixture
async def turn(tmp_path, platform, driver):
    """节点上正在答的一条对话。"""
    daemon = make_daemon(tmp_path)
    daemon.socket_dir = tmp_path
    daemon.server_protocol = 2
    daemon.agents["claude"] = Agent(
        root=tmp_path / "projects",
        api_url="http://localhost",
        token="x" * 32,
        relay_id="relay-claude",
        home=tmp_path,
    )
    body = {
        "stream": True,
        "session_id": "session-1",
        "working_dir": "demo-bot",
        "messages": [{"role": "user", "content": "hello"}],
    }
    command = {
        "id": "chat-1",
        "provider": "claude",
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform.handle), base_url="https://coreman.example.com"
    ) as daemon.http:
        turn = asyncio.create_task(daemon.execute(command))
        yield turn
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


async def test_every_piece_is_shown_while_the_answer_goes_on(platform, driver, turn):
    """AI 说一段、停下来干一会儿活、再说一段：每一段都要及时出现，不能只有第一段及时。"""
    pieces = ["data: looking\n\n", "data: found it\n\n", "data: fixing\n\n", "data: done\n\n"]
    for piece in pieces:
        driver.say(piece)
        await until(lambda piece=piece: piece in platform.reply, f"还没答完时送到 {piece!r}")
    assert not turn.done() and not any(frame.get("done") for frame in platform.frames)
    driver.say(None)
    done, _ = await asyncio.wait({turn}, timeout=LIMIT)
    assert done, "驱动答完了，这一轮却没有收场"
    assert platform.reply.endswith("".join(pieces))
    assert [frame["seq"] for frame in platform.frames] == list(range(len(platform.frames)))
    assert platform.frames[-1]["done"] is True


async def test_a_piece_written_while_the_last_batch_is_on_its_way_is_not_left_behind(
    platform, driver, turn
):
    """上一批还没送完时又说了一句，然后很久不再出字：这一句也要自己送出去，不等下一句来带。"""
    platform.answering.clear()
    driver.say("data: first\n\n")
    await until(lambda: platform.requests == 1, "第一批发出")
    driver.say("data: second\n\n")
    await until(lambda: driver.taken == 2, "守护进程收下第二句")
    platform.answering.set()
    await until(lambda: "second" in platform.reply, "第二句送到")
    assert not turn.done()


async def test_the_beginning_is_shown_while_the_words_never_pause(platform, driver, turn):
    """AI 一口气不停地写：开头的字也按时出现，不会因为后面一直有字就跟着往后拖。"""
    # 拖多久由这个时限定；它变长了，边写边出就成了一顿一顿。
    assert FrameBatcher.MAX_DELAY <= 0.2
    # 总共说的字远不够写满一批，说完要好几秒：只能是到点送出的。
    for _ in range(400):
        driver.say(".")
        await asyncio.sleep(0.005)
        if "." in platform.reply:
            break
    assert "." in platform.reply, "一直在写，却一个字也没送到"
    assert not turn.done()
