"""手上的回答不因平台一时没动静而断：领取挂得久、网络抖一下、平台重启，都照常答完并送全。"""

import asyncio
import base64
import json
import time
from collections import deque
from types import SimpleNamespace

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon.agent import Agent
from tests.unit.runtime_daemon_support import make_daemon

CALL = "chat-1"
# 真实时间的兜底上限：只在卡住时才等满，机器再忙也够用。
LIMIT = 15


class Clock:
    """守护进程看到的时间：等待不真睡，只把钟往前拨。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class Platform:
    """假平台：先派一条对话，之后的领取按 `hold` 挂着再回「没有活」；`down_until` 之前连不上。"""

    def __init__(self, clock: Clock, protocol: int) -> None:
        self.clock, self.protocol = clock, protocol
        self.queued: deque[dict] = deque([chat()])
        self.polls: list[dict] = []
        self.frames: list[dict] = []
        self.down_until, self.refused = 0.0, 0
        self.hold = None

    def unreachable(self) -> httpx.Response:
        """重启中的平台：连接被拒，或入口替它回 502、503。"""
        self.refused += 1
        if self.refused % 3 == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(502 if self.refused % 3 == 2 else 503)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if self.clock.now < self.down_until:
            return self.unreachable()
        body = json.loads(request.content)
        if request.url.path != "/api/runtime/poll":
            assert request.url.path == f"/api/runtime/calls/{CALL}/frames"
            if "frames" in body and self.protocol < 2:
                return httpx.Response(422)
            self.frames += body.get("frames", [body])
            return httpx.Response(200, json={"code": 0, "data": None})
        self.polls.append(body)
        commands = [self.queued.popleft()] if self.queued else []
        if not commands:
            await self.hold(request)
        data = {"commands": commands, "cancelled": [], "protocol": self.protocol}
        return httpx.Response(200, json={"code": 0, "data": data})

    @property
    def reply(self) -> str:
        return b"".join(base64.b64decode(frame["data"]) for frame in self.frames).decode()

    def assert_whole(self, *parts: str) -> None:
        """回答一字不少、按序号接得上、正常收尾。"""
        assert [text for text in parts if text not in self.reply] == []
        assert [frame["seq"] for frame in self.frames] == list(range(len(self.frames)))
        assert not any(frame.get("error") for frame in self.frames)
        assert self.frames[-1].get("done") is True


def chat() -> dict:
    body = {
        "stream": True,
        "session_id": "session-1",
        "working_dir": "demo-bot",
        "messages": [{"role": "user", "content": "hello"}],
    }
    return {
        "id": CALL,
        "provider": "claude",
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


async def until(condition, what: str) -> None:
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < deadline, f"没等到：{what}"
        await asyncio.sleep(0.002)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    fake_time = SimpleNamespace(**{**vars(time), "monotonic": clock.monotonic})
    fake_asyncio = SimpleNamespace(**{**vars(asyncio), "sleep": clock.sleep})
    monkeypatch.setattr(module, "time", fake_time)
    monkeypatch.setattr(module, "asyncio", fake_asyncio)
    return clock


@pytest.fixture
def protocol() -> int:
    return 2


@pytest.fixture
async def more(monkeypatch) -> asyncio.Event:
    """假驱动：答完前半段就等着，置位后才答后半段。"""
    more = asyncio.Event()

    async def answer():
        yield b"data: first half\n\n"
        await more.wait()
        yield b"data: second half\n\n"

    def respond(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=answer())

    # 守护进程经本机 socket 找驱动，这里换成假驱动。
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return more


@pytest.fixture
async def platform(clock, protocol):
    return Platform(clock, protocol)


@pytest.fixture
async def node(tmp_path, platform, more):
    """刚领到一条对话、已经把前半段回答送回平台的节点。"""
    daemon = make_daemon(tmp_path)
    daemon.socket_dir = tmp_path
    daemon.agents["claude"] = Agent(
        root=tmp_path / "projects",
        api_url="http://localhost",
        token="x" * 32,
        relay_id="relay-claude",
        home=tmp_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform.handle), base_url="https://coreman.example.com"
    ) as daemon.http:
        # 主循环开始领取前先给一段租约，之后全靠每次领取成功来续。
        daemon.control_deadline = platform.clock.now + module.CONTROL_LEASE_SECONDS
        await daemon.poll_once()
        await until(lambda: "first half" in platform.reply, "前半段回答")
        yield daemon
        await daemon.cancel_all()


async def finish(node, more: asyncio.Event) -> None:
    """让驱动答完，等这一轮收场（成不成由用例看平台收到了什么）。"""
    turn = node.tasks.get(CALL)
    assert turn is not None, "回答途中被节点自己停掉了"
    more.set()
    done, _ = await asyncio.wait({turn}, timeout=LIMIT)
    assert done, "这一轮一直没有收场"


# ---- 控制租约 ----


async def check_lease(node) -> None:
    """让看护核对一次租约：它一开始就核对，过期的当场停下手上的回答。"""
    watcher = asyncio.create_task(node.watch_control_lease())
    await asyncio.sleep(0)
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)


@pytest.mark.parametrize(
    "outage,slow",
    [(0, False), (0, True), (10, False)],
    ids=["nothing-to-claim", "answered-at-the-last-moment", "short-disconnection"],
)
async def test_running_answers_outlast_a_quiet_spell(node, platform, clock, more, outage, slow):
    """没有新活时一次领取要挂二十来秒才有回音，网络还可能抖一下：这些都不算和平台失联，
    控制租约要比它们长，否则稍长一点的回答全被节点自己停掉。"""

    async def hold(request):
        limit = request.extensions["timeout"]["read"]  # 这次请求最多肯等多久
        clock.now += limit if slow else platform.polls[-1]["wait"]
        await check_lease(node)

    platform.hold = hold
    platform.down_until = clock.now + outage
    while len(platform.polls) < 3:
        try:
            await node.poll_once()
        except httpx.HTTPError:
            clock.now += 2  # 主循环领取失败后歇这么久再来
            await check_lease(node)
    assert (platform.refused > 0) == (outage > 0)
    await finish(node, more)
    platform.assert_whole("first half", "second half")
    assert [body["abandoned"] for body in platform.polls] == [[]] * 3


# ---- 上报回答 ----


@pytest.mark.parametrize("protocol", [2, 1], ids=["batched", "older-platform"])
async def test_answers_written_while_the_platform_restarts_are_delivered(
    node, platform, clock, more
):
    """平台重启、数据库断开的一分多钟里答完的内容，等它回来接着送；不重试、或早早放弃的话，
    在答的消息一起断。"""
    platform.down_until = clock.now + 80
    await finish(node, more)
    platform.assert_whole("first half", "second half")
    assert platform.refused >= 3  # 三种连不上的样子都遇到过
