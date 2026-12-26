"""节点与平台之间的来往：断网后心跳接着报，满载时一有空位就领下一条，控制租约跟着每次领取往后延。"""

import asyncio
import base64
import json
import time
from collections import defaultdict, deque

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon.agent import Agent
from tests.unit.runtime_daemon_support import make_daemon


class Clock:
    """守护进程看到的时钟：只有用例拨它才走。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class Platform:
    """假平台：节点报有空位才派排着的消息；没得派就把领取挂着，像真的长轮询，
    置位 `answer_idle` 后改成马上回「没有活」，`push` 让挂着的那次带着内容回来。"""

    def __init__(self) -> None:
        self.queued: deque[dict] = deque()
        self.polls: list[dict] = []
        self.frames: dict[str, list[dict]] = defaultdict(list)
        self.answer_idle = asyncio.Event()
        self.pushed: dict = {}

    def push(self, **data) -> None:
        self.pushed = data
        self.answer_idle.set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path != "/api/runtime/poll":
            self.frames[request.url.path.split("/")[-2]] += body["frames"]
            return httpx.Response(200, json={"code": 0, "data": {}})
        self.polls.append(body)
        commands = []
        if body["slots"] and self.queued:
            commands.append(self.queued.popleft())
        else:
            await self.answer_idle.wait()
        data = {"commands": commands, "cancelled": [], "protocol": 2}
        if self.pushed:
            data |= self.pushed
            self.pushed = {}
            self.answer_idle.clear()
        return httpx.Response(200, json={"code": 0, "data": data})

    def finished(self, call: str) -> bool:
        return any(frame.get("done") for frame in self.frames[call])

    def reply(self, call: str) -> str:
        return b"".join(base64.b64decode(f["data"]) for f in self.frames[call]).decode()


class Driver:
    """假驱动：收到的对话先挂着，用例给出结局才答完（或断开）。"""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.endings: dict[str, asyncio.Future] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        session = json.loads(request.content)["session_id"]
        self.endings[session] = asyncio.get_running_loop().create_future()
        self.started.append(session)
        ending = await self.endings[session]
        if isinstance(ending, Exception):
            raise ending
        return httpx.Response(200, text=ending, headers={"content-type": "text/event-stream"})


def chat(call: str, provider: str = "claude") -> dict:
    body = {
        "stream": True,
        "session_id": call,
        "working_dir": "demo-bot",
        "messages": [{"role": "user", "content": "hello"}],
    }
    return {
        "id": call,
        "provider": provider,
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


def steer(call: str) -> dict:
    """给一个不在本机跑的会话补一句话：不占槽位，当场就结束。"""
    body = base64.b64encode(json.dumps({"session_id": "elsewhere"}).encode()).decode()
    return {"id": call, "provider": "claude", "method": "POST", "path": "/steer", "body": body}


async def until(condition, what: str) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, f"没等到：{what}"
        await asyncio.sleep(0.002)


@pytest.fixture
def driver(monkeypatch):
    driver = Driver()
    # 守护进程经本机 socket 找驱动，这里换成假驱动。
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(driver.handle)
    )
    return driver


@pytest.fixture
async def platform():
    return Platform()


@pytest.fixture
async def node(tmp_path, platform, driver):
    daemon = make_daemon(tmp_path, max_concurrent=2)
    daemon.socket_dir = tmp_path
    for provider in ("claude", "codex"):
        daemon.agents[provider] = Agent(
            root=tmp_path / "projects",
            api_url="http://localhost",
            token="x" * 32,
            relay_id=f"relay-{provider}",
            home=tmp_path,
        )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform.handle), base_url="https://coreman.example"
    ) as daemon.http:
        yield daemon
        platform.answer_idle.set()
        await asyncio.gather(*daemon.late_polls, return_exceptions=True)
        await daemon.cancel_all()


# ---- 心跳 ----


@pytest.mark.parametrize(
    "hiccup",
    [
        httpx.ConnectError("network is unreachable"),
        httpx.ReadTimeout("no answer"),
        httpx.Response(502, text="bad gateway"),
        httpx.Response(200, text="<html>gateway</html>"),
        httpx.Response(200, json={"code": 0}),
    ],
    ids=["disconnected", "timed-out", "gateway-error", "gateway-page", "no-data"],
)
async def test_heartbeats_go_on_after_a_failed_one(tmp_path, hiccup):
    """断一次网就不再报的话，节点从此一直显示离线，要人工重启。"""
    daemon = make_daemon(tmp_path)
    beats, pauses = [], []

    async def answer(request):
        assert request.url.path == "/api/runtime/heartbeat"
        beats.append(json.loads(request.content)["version"])
        if len(beats) == 1:
            if isinstance(hiccup, Exception):
                raise hiccup
            return hiccup
        return httpx.Response(200, json={"code": 0, "data": {}})

    async def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            daemon.stopping.set()

    daemon.pause = pause
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://coreman.example"
    ) as daemon.http:
        await asyncio.wait_for(daemon.heartbeat_loop(), 5)
    assert len(beats) == 2 and pauses == [module.HEARTBEAT_SECONDS] * 2
    assert json.loads((daemon.data_dir / "state.json").read_text())["online"] is True


# ---- 满载时的领取 ----


@pytest.fixture
async def start_claiming(node):
    """并发上限为 1 的节点，调用后像主循环那样一轮接一轮地领取。"""
    node.config["max_concurrent"] = 1

    async def claim():
        while True:
            await node.poll_once()

    tasks = []
    yield lambda: tasks.append(asyncio.create_task(claim()))
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def settle() -> None:
    """让出足够多轮：节点要是在空转，早就又问过平台了。"""
    for _ in range(200):
        await asyncio.sleep(0)


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize(
    "ending", ["data: [DONE]\n\n", httpx.ReadError("driver died")], ids=["answered", "failed"]
)
async def test_full_node_takes_the_next_message_once_a_turn_ends(
    platform, driver, start_claiming, provider, ending
):
    """满载时排着的消息等前一条一结束就开始，不等挂着的那次领取到点；重新占满后也不空转。"""
    platform.queued.extend([chat("first", provider), chat("second", provider)])
    start_claiming()
    await until(lambda: driver.started == ["first"], "第一条开始")
    await until(lambda: len(platform.polls) == 2, "满载后挂着的领取")
    driver.endings["first"].set_result(ending)
    await until(lambda: driver.started == ["first", "second"], "第一条结束后开始第二条")
    await until(lambda: len(platform.polls) >= 4, "重新占满后挂着的领取")
    # 上一次的「有空位」已经用掉：这次领取要一直挂着，不能立刻又问一遍。
    await settle()
    assert [body["slots"] for body in platform.polls] == [1, 0, 1, 0]
    assert [body["running"] for body in platform.polls] == [[], ["first"], [], ["second"]]


async def test_full_node_takes_the_next_message_once_a_turn_is_stopped(
    platform, driver, start_claiming
):
    """用户点了停止，空出来的位置同样马上给排着的下一条。"""
    platform.queued.extend([chat("first"), chat("second")])
    start_claiming()
    await until(lambda: driver.started == ["first"], "第一条开始")
    await until(lambda: len(platform.polls) == 2, "满载后挂着的领取")
    platform.push(cancelled=["first"])
    await until(lambda: driver.started == ["first", "second"], "第一条停下后开始第二条")


async def test_full_node_does_not_spin_when_a_slotless_call_ends(platform, driver, start_claiming):
    """满载时补的一句话也会报「结束」，但没有空出位置：最多再问一次，之后照样挂着等。"""
    platform.queued.append(chat("first"))
    start_claiming()
    await until(lambda: driver.started == ["first"], "对话开始")
    await until(lambda: len(platform.polls) == 2, "满载后挂着的领取")
    platform.push(commands=[steer("aside")])
    await until(lambda: platform.finished("aside"), "补的那句话有了结果")
    await settle()
    # 第三次是上一轮带着那句话回来后接着领，第四次由它结束引起。
    assert [body["slots"] for body in platform.polls[:3]] == [1, 0, 0]
    assert len(platform.polls) <= 4 and not platform.polls[-1]["slots"]


# ---- 控制租约 ----


@pytest.fixture
async def answering(node, platform, driver, monkeypatch):
    """启动两分钟、领取一直成功、手上有一条对话的节点；返回时钟，此刻刚领取成功。"""
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)
    platform.answer_idle.set()
    # 与 run() 启动时一样：租约先从启动那一刻算。
    node.control_ok_at = clock.now
    node.control_deadline = clock.now + module.CONTROL_LEASE_SECONDS
    platform.queued.append(chat("chat-1"))
    for _ in range(4):
        clock.now += 30
        await node.poll_once()
    await until(lambda: driver.started == ["chat-1"], "对话开始")
    return clock


async def check_lease(node) -> None:
    """让看护核对一次租约：它一开始就核对，过期的当场停下手上的请求。"""
    watcher = asyncio.create_task(node.watch_control_lease())
    await asyncio.sleep(0)
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)


async def test_running_turns_outlive_the_first_lease_while_polls_succeed(
    node, platform, driver, answering
):
    """启动早就超过一个租约，但领取一直成功：回答要照常做完，不能被节点自己取消。"""
    # 一次领取最多等「长轮询时长 + 15 秒」，没有活的时候租约也得撑过去。
    answering.now += module.POLL_WAIT_SECONDS + 15
    await check_lease(node)
    assert not node.lease_lost and not node.abandoned
    answering.now += module.CONTROL_LEASE_SECONDS - module.POLL_WAIT_SECONDS - 16
    await check_lease(node)
    assert not node.lease_lost and not node.abandoned
    driver.endings["chat-1"].set_result("data: all done\n\n")
    await until(lambda: platform.finished("chat-1"), "回答送回平台")
    assert "all done" in platform.reply("chat-1")
    assert not any(frame.get("error") for frame in platform.frames["chat-1"])


async def test_running_turns_are_given_up_a_lease_after_the_last_good_poll(
    node, platform, answering
):
    """租约从最后一次领取成功起算：平台真的联系不上了，手上的请求停下并如实交还。

    之前遇到过库不可用、放宽过也一样：恢复后的第一次成功就换回平常的租约。"""
    node.hold_control_lease()
    await node.poll_once()
    turn = node.tasks["chat-1"]
    answering.now += module.CONTROL_LEASE_SECONDS
    await check_lease(node)
    assert turn.cancelled()
    await node.poll_once()
    assert platform.polls[-1]["abandoned"] == ["chat-1"] and platform.polls[-1]["running"] == []


async def test_database_outage_grace_counts_from_the_last_good_poll(node, answering):
    """平台报库暂时不可用时放宽的上限，同样从最后一次领取成功起算，不是从启动起算。"""
    turn = node.tasks["chat-1"]
    answering.now += module.CONTROL_DB_OUTAGE_SECONDS - 1
    node.hold_control_lease()
    await check_lease(node)
    assert not turn.done() and not node.abandoned
    answering.now += 1
    await check_lease(node)
    assert turn.cancelled()
