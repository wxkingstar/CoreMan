"""节点把一轮对话交给本机驱动：驱动久不出字、本机目录坏了、换席位、节点满载时，这一轮都照常答完。"""

import asyncio
import base64
import contextlib
import json
import sys
import time

import httpx
import pytest

from runtime_daemon.agent import Agent
from runtime_daemon.lifecycle import choose_socket_dir, remove_socket_dirs
from tests.unit.runtime_daemon_support import make_daemon

# 真实时间的兜底上限：只在卡住时才等满，机器再忙也够用。
LIMIT = 30
ANSWER = "data: all done\n\n"


async def until(condition, what: str) -> None:
    deadline = time.monotonic() + LIMIT
    while not condition():
        assert time.monotonic() < deadline, f"没等到：{what}"
        await asyncio.sleep(0.005)


def chat(identity: str, provider: str, **fields) -> dict:
    body = {
        "stream": True,
        "session_id": identity,
        "working_dir": "demo-bot",
        "messages": [{"role": "user", "content": "hello"}],
        **fields,
    }
    return {
        "id": identity,
        "provider": provider,
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


class Platform:
    """假平台：记下每一轮收到的响应帧；`waiting` 里的对话按节点报的空位派下去，没有就让它等着。"""

    def __init__(self) -> None:
        self.frames: dict[str, list[dict]] = {}
        self.polls: list[dict] = []
        self.waiting: list[dict] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/api/runtime/poll":
            self.polls.append(body)
            if not (body["slots"] and self.waiting):
                await asyncio.Event().wait()
            data = {"protocol": 2, "commands": [self.waiting.pop(0)], "cancelled": []}
            return httpx.Response(200, json={"code": 0, "data": data})
        identity = request.url.path.removeprefix("/api/runtime/calls/").removesuffix("/frames")
        self.frames.setdefault(identity, []).extend(body["frames"])
        return httpx.Response(200, json={"code": 0, "data": None})

    def reply(self, identity: str) -> str:
        frames = self.frames.get(identity, [])
        return b"".join(base64.b64decode(frame["data"]) for frame in frames).decode()

    def outcome(self, identity: str) -> tuple:
        """这一轮怎么收的场：状态码、有没有送完、出错原因。"""
        frames = self.frames.get(identity) or [{}]
        return frames[0].get("status_code"), frames[-1].get("done"), frames[-1].get("error")


@pytest.fixture
async def platform():
    return Platform()


@pytest.fixture
async def node(tmp_path, platform):
    daemon = make_daemon(tmp_path, release=str(tmp_path / "release"))
    daemon.socket_dir = choose_socket_dir(tmp_path, daemon.config["node_id"])
    daemon.server_protocol = 2
    for provider in ("claude", "codex"):
        daemon.agents[provider] = Agent(
            root=tmp_path / "projects",
            api_url="http://localhost",
            token="x" * 32,
            relay_id=f"relay-{provider}",
            home=tmp_path,
        )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform.handle), base_url="https://coreman.example.com"
    ) as daemon.http:
        yield daemon
        await daemon.cancel_all()
        for late in daemon.late_polls:
            late.cancel()
        await asyncio.gather(*daemon.late_polls, return_exceptions=True)


class Driver:
    """假驱动：开口前安静 `quiet` 秒，调用方等不起就按 httpx 的规矩超时；`gates` 里的会话先不答。"""

    def __init__(self) -> None:
        self.quiet = 0.0
        self.received: list[dict] = []
        self.gates: dict[str, asyncio.Event] = {}

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        data = json.loads(request.content)
        self.received.append(data)
        if request.extensions["timeout"]["read"] <= self.quiet:
            raise httpx.ReadTimeout("no answer in time", request=request)
        if gate := self.gates.get(data["session_id"]):
            await gate.wait()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=ANSWER.encode()
        )


@pytest.fixture
async def driver(monkeypatch):
    driver = Driver()
    # 守护进程经本机 socket 找驱动，这里换成假驱动。
    monkeypatch.setattr(
        httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(driver.handle)
    )
    return driver


async def run(node, command: dict) -> None:
    await asyncio.wait_for(node.execute(command), LIMIT)


async def test_a_driver_quiet_for_most_of_two_minutes_is_waited_for(node, platform, driver):
    """驱动每二三十秒发一行保活，节点等到 120 秒才当它断了：漏掉几行保活也不能掐断这一轮。"""
    driver.quiet = 110
    await run(node, chat("chat-1", "claude"))
    assert platform.outcome("chat-1") == (200, True, None)
    assert platform.reply("chat-1").endswith(ANSWER)


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_memory_folder_trouble_does_not_stop_the_chat(
    node, platform, driver, tmp_path, provider
):
    """记忆目录建不成（系统报错，不是我们自己的检查）：照常答，设置原样交给驱动。"""
    # Claude 的数据目录被一个文件占着：建目录时系统报错，用 root 跑也一样。
    (tmp_path / ".claude").write_text("not a directory")
    settings = json.dumps({"model": "demo"})
    await run(node, chat("chat-1", provider, settings=settings))
    assert platform.outcome("chat-1") == (200, True, None)
    assert platform.reply("chat-1").endswith(ANSWER)
    assert [data["settings"] for data in driver.received] == [settings]


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_scratch_folder_trouble_does_not_stop_the_chat(
    node, platform, driver, tmp_path, provider
):
    """临时区建不出来：照常答，员工自己的环境变量还在，只是没有专用的临时目录。"""
    (tmp_path / "scratch").write_text("not a directory")
    env = {"COREMAN_BOT_KEY": "demo-bot"}
    await run(node, chat("chat-1", provider, env_vars=env))
    assert platform.outcome("chat-1") == (200, True, None)
    assert platform.reply("chat-1").endswith(ANSWER)
    assert [data["env_vars"] for data in driver.received] == [env]


async def test_a_full_node_takes_the_next_chat_as_soon_as_one_ends(node, platform, driver):
    """节点满载时领取请求一直挂着：答完一轮就马上再去领，不等挂着的那次返回。"""
    node.config["max_concurrent"] = 1
    driver.gates["chat-1"] = asyncio.Event()
    platform.waiting = [chat("chat-1", "codex"), chat("chat-2", "codex")]

    async def keep_polling():
        while True:
            await node.poll_once()

    polling = asyncio.create_task(keep_polling())
    try:
        await until(lambda: len(platform.polls) == 2 and driver.received, "满载后又去领")
        assert [poll["slots"] for poll in platform.polls] == [1, 0]
        driver.gates["chat-1"].set()
        await until(lambda: platform.outcome("chat-2")[1], "第二轮答完")
    finally:
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)
    assert platform.reply("chat-1").endswith(ANSWER) and platform.reply("chat-2").endswith(ANSWER)


# 真的进程、真的 socket：先说半句，等到 `go` 文件出现再说完。被叫停就当场断掉，和真驱动一样。
DRIVER_PROGRAM = """
import os, signal, sys, time
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingUnixStreamServer

signal.signal(signal.SIGUSR1, signal.SIG_IGN)
go = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "go")

class Handler(BaseHTTPRequestHandler):
    def answer(self, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()

    def do_GET(self):
        self.answer("application/json")
        self.wfile.write(b'{"sessions": []}')

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.answer("text/event-stream")
        self.wfile.write(b"data: half\\n\\n")
        while not os.path.exists(go):
            time.sleep(0.01)
        self.wfile.write(b"data: all done\\n\\n")

    def log_message(self, *args): ...

ThreadingUnixStreamServer.daemon_threads = True
ThreadingUnixStreamServer(sys.argv[sys.argv.index("--socket") + 1], Handler).serve_forever()
"""


@pytest.fixture
async def drivers(node, tmp_path):
    """安装包里的驱动程序换成上面这个；用例结束时不留进程。"""
    folder = tmp_path / "release/runtime_daemon/bin"
    folder.mkdir(parents=True)
    for provider in ("claude", "codex"):
        path = folder / f"runtime-{provider}"
        path.write_text(f"#!{sys.executable} -IS\n{DRIVER_PROGRAM}")
        path.chmod(0o700)
    started = []
    yield folder, started
    for process in {*started, *node.drivers.values(), *(p for _, _, p in node.retired)}:
        process.kill()
        process.wait()
    remove_socket_dirs(tmp_path, node.config["node_id"])


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_changing_seats_lets_the_running_answer_finish(node, platform, drivers, provider):
    """答到一半换席位：旧驱动把这一轮答完才停，用户收到完整的回答。"""
    folder, started = drivers
    node.start_driver(provider)
    old = node.drivers[provider]
    started.append(old)

    async def listening() -> bool:
        with contextlib.suppress(OSError):
            _, writer = await asyncio.open_unix_connection(str(node.socket_path(provider)))
            writer.close()
            return True
        return False

    deadline = time.monotonic() + LIMIT
    while not await listening():
        assert old.poll() is None and time.monotonic() < deadline, "驱动没起来"
        await asyncio.sleep(0.005)

    turn = asyncio.create_task(node.execute(chat("chat-1", provider)))
    try:
        await until(lambda: "half" in platform.reply("chat-1"), "答出前半句")
        node.rotate_driver(provider)
        assert node.drivers[provider] is not old
        (folder / "go").touch()
        await asyncio.wait_for(turn, LIMIT)
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
    assert platform.outcome("chat-1") == (200, True, None)
    assert platform.reply("chat-1").endswith("data: half\n\n" + ANSWER)
    # 主循环每次领取前都会读一遍后台会话；读过以后旧驱动没有牵挂，就该停下。
    await node.refresh_live(force=True)
    await until(lambda: old.poll() is not None, "旧驱动停下")
