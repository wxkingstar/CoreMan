"""守护进程的主循环：对着本机起的假平台跑完整的 run()，看平台收到了什么、节点上留下了什么。"""

import asyncio
import base64
import collections
import contextlib
import fcntl
import http.server
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon import sandbox
from tests.unit.runtime_daemon_support import make_daemon

# 假驱动：对话先回一段，然后一直流着；对面断开时在会话目录里留个记号。
DRIVER = """
import argparse, http.server, json, os, socketserver, time
parser = argparse.ArgumentParser()
for flag in ("--socket", "--parent-pid", "--sessions-dir", "--log-file"):
    parser.add_argument(flag)
args = parser.parse_args()

class Handler(http.server.BaseHTTPRequestHandler):
    def reply(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # 还停在后台阶段的会话由用例写进这个文件。
        live = os.path.join(args.sessions_dir, "live.json")
        sessions = json.load(open(live)) if os.path.exists(live) else []
        self.reply(
            {"data": [{"id": "demo-model"}], "sessions": sessions, "live_sessions": True}
        )

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(b"data: working on it\\n\\n")
            while True:
                self.wfile.flush()
                time.sleep(0.02)
                self.wfile.write(b": keepalive\\n\\n")
        except OSError:
            open(os.path.join(args.sessions_dir, body["session_id"] + ".stopped"), "w").close()

    def log_message(self, *args):
        pass

class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

Server(args.socket, Handler).serve_forever()
"""
DROPPED = 0
IDLE = {"commands": [], "cancelled": [], "protocol": 2}


class Platform:
    """假平台：记下收到的每个请求；领取依次用 `polls` 里排好的回答，用完了就回「没有活」。

    排的是数字就回那个状态码（DROPPED 是不回答直接断开）；带 `hold`（threading.Event）的等它
    置位才回，像真的长轮询。
    """

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, dict]] = []
        self.polls: collections.deque = collections.deque()
        self.outage: tuple[int, dict] | None = None
        self.refused = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server naming
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, headers, data = outer.answer(self.path)
                outer.requests.append((self.path, body, dict(self.headers)))
                if status == DROPPED:
                    return
                raw = json.dumps({"code": 0 if status == 200 else status, "data": data}).encode()
                with contextlib.suppress(OSError):
                    self.send_response(status)
                    for name, value in {**headers, "Content-Length": str(len(raw))}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def answer(self, path: str) -> tuple[int, dict, dict]:
        if path == "/api/runtime/enroll":
            return 200, {}, {"backends": {"claude": {"relay_id": "relay-claude"}}}
        if path != "/api/runtime/poll":
            return 200, {}, {}
        if self.outage is not None:
            self.refused += 1
            time.sleep(0.005)
            return (*self.outage, {})
        if self.polls:
            reply = self.polls.popleft()
            if isinstance(reply, int):
                return reply, {}, {}
            if hold := reply.get("hold"):
                hold.wait(10)
            return 200, {}, {**IDLE, **reply, "hold": None}
        time.sleep(0.005)
        return 200, {}, IDLE

    def bodies(self, name: str) -> list[dict]:
        return [body for path, body, _ in list(self.requests) if path == "/api/runtime/" + name]

    def output(self, call: str) -> str:
        frames = [f for body in self.bodies(f"calls/{call}/frames") for f in body["frames"]]
        return b"".join(base64.b64decode(frame["data"]) for frame in frames).decode()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class Clock:
    """守护进程看到的时钟：可以往前拨，不用真的等。"""

    def __init__(self) -> None:
        self.ahead = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    def __getattr__(self, name):
        return getattr(time, name)


class Runtime:
    def __init__(self, directory: Path, monkeypatch) -> None:
        self.platform = Platform()
        self.clock = Clock()
        self.installed = {"claude"}
        self.pauses: list[float] = []
        self.checked: list[str] = []
        self.stuck: threading.Event | None = None  # 设了它，查 CLI 状态就一直卡着
        self.git_pid = directory / "git.pid"
        release = directory / "release"
        driver = release / "runtime_daemon/bin/runtime-claude"
        driver.parent.mkdir(parents=True)
        driver.write_text("#!" + sys.executable + "\n" + DRIVER)
        # 一直做不完的克隆：节点操作要等它结束才有结果。
        git = directory / "bin" / "git"
        git.parent.mkdir()
        temp = f"{self.git_pid}.tmp"
        git.write_text(
            f'#!/bin/sh\necho $$ > "{temp}" && mv "{temp}" "{self.git_pid}"\nexec sleep 60\n'
        )
        for path in (driver, git):
            path.chmod(0o700)
        self.daemon = make_daemon(
            directory, api_url=self.platform.url, release=str(release), max_concurrent=4
        )
        # pytest 的目录超过 macOS 对 socket 路径的长度上限。
        self.short = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
        monkeypatch.setattr(module, "choose_socket_dir", lambda *args: self.short / "run")
        monkeypatch.setattr(module, "cli_status", self.cli_status)
        monkeypatch.setattr(module, "time", self.clock)
        # prepare 会改 PATH，用例结束后还原。
        monkeypatch.setenv("PATH", f"{git.parent}:/usr/bin:/bin")
        wait = self.daemon.pause

        async def pause(seconds):
            self.pauses.append(seconds)
            await wait(min(seconds, 0.02))

        monkeypatch.setattr(self.daemon, "pause", pause)
        self.running: asyncio.Task | None = None

    def cli_status(self, provider, env=None) -> dict:
        self.checked.append(provider)
        if self.stuck is not None:
            self.stuck.wait(20)
        installed = provider in self.installed
        return {
            "installed": installed,
            "version": "test",
            "login": "ready" if installed else "unknown",
            "health": "unknown",
            "models": [],
            "detail": "",
        }

    def start(self) -> None:
        self.running = asyncio.create_task(self.daemon.run())

    async def until(self, condition, what: str) -> None:
        deadline = time.monotonic() + 10
        while not condition():
            assert not self.running.done(), f"主循环提前退出，没等到：{what}"
            assert time.monotonic() < deadline, f"没等到：{what}"
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        self.daemon.stopping.set()
        await asyncio.wait({self.running}, timeout=15)
        assert self.running.done(), "主循环没有退出"
        self.running.result()

    def state(self) -> dict:
        return json.loads((self.daemon.data_dir / "state.json").read_text())

    def git_running(self) -> bool:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            os.kill(int(self.git_pid.read_text()), 0)
            return True
        return False

    async def clean_up(self) -> None:
        daemon = self.daemon
        daemon.stopping.set()
        if self.running is not None:
            self.running.cancel()
            await asyncio.gather(self.running, return_exceptions=True)
        await daemon.cancel_all()
        if self.git_running():
            os.killpg(int(self.git_pid.read_text()), signal.SIGKILL)
        for process in daemon.drivers.values():
            if process.poll() is None:
                process.kill()
                process.wait()
        daemon.log_rotator.stop()
        if daemon.lock_file is not None:
            daemon.lock_file.close()
        self.platform.close()
        shutil.rmtree(self.short, ignore_errors=True)


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    runtime = Runtime(tmp_path.resolve(), monkeypatch)
    yield runtime
    await runtime.clean_up()


def command(identity: str, path: str, body: dict) -> dict:
    return {
        "id": identity,
        "provider": "claude",
        "method": "POST",
        "path": path,
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


def chat(identity: str) -> dict:
    return command(
        identity,
        "/v1/chat/completions",
        {
            "stream": True,
            "session_id": "session-of-" + identity,
            "working_dir": "demo-bot",
            "messages": [{"role": "user", "content": "hello"}],
        },
    )


def clone(identity: str) -> dict:
    return command(
        identity,
        "/",
        {
            "type": "pull",
            "git_url": "https://github.com/example/demo.git",
            "working_dir": "cloned-bot",
        },
    )


async def test_run_from_enrolment_to_a_clean_shutdown(runtime):
    daemon, platform = runtime.daemon, runtime.platform
    daemon.config.pop("backends")
    daemon.config["install_token"] = "link.token"
    # 刚连上就遇到平台重启、令牌暂时不认、连接被断开：都不能让主循环退出。
    platform.polls.extend([502, 401, DROPPED, {"commands": [chat("chat-1"), clone("clone-1")]}])
    runtime.start()
    await runtime.until(lambda: "working on it" in platform.output("chat-1"), "对话的回复")
    await runtime.until(runtime.git_running, "克隆开始")
    await runtime.until(lambda: platform.bodies("heartbeat"), "心跳")
    assert runtime.state()["online"] is True

    path, body, _ = platform.requests[0]
    assert path == "/api/runtime/enroll" and body["install_token"] == "link.token"
    assert len(platform.bodies("enroll")) == 1
    for _, _, headers in list(platform.requests):
        assert headers["X-Runtime-ID"] == daemon.config["node_id"]
        assert headers["Authorization"] == "Bearer " + daemon.config["node_token"]
    # 发现先于第一次心跳：平台一开始看到的就是装了什么、有哪些模型。
    beat = platform.bodies("heartbeat")[0]
    assert beat["claude"]["installed"] and beat["claude"]["models"] == ["demo-model"]
    assert beat["codex"]["installed"] is False
    first = platform.bodies("poll")[0]
    assert (first["running"], first["slots"], first["abandoned"]) == ([], 4, [])

    driver, socket_file = daemon.drivers["claude"], daemon.socket_path("claude")
    assert driver.poll() is None and socket_file.is_socket()
    await runtime.stop()
    # 停机收尾：操作交还给平台，子进程和驱动都不留下，本机状态写成离线。
    handed_back = [body for body in platform.bodies("poll") if body["slots"] == 0]
    assert handed_back[-2:] == [
        {"abandoned": [identity], "slots": 0} for identity in ("clone-1", "chat-1")
    ]
    assert not runtime.git_running()
    assert driver.poll() is not None and not socket_file.exists()
    assert runtime.state()["online"] is False


async def test_rejected_polls_back_off_until_one_succeeds(runtime):
    """令牌被停用时越等越久（到上限为止），恢复后重新从头算；别的错误固定等 2 秒。"""
    runtime.installed.clear()
    # 协议 1 的旧平台不会长轮询，隔半秒再问。
    platform = runtime.platform
    platform.polls.extend([401, 403, 401, 401, 401, 401, 401, {"protocol": 1}, 500, 401])
    runtime.start()
    await runtime.until(lambda: len(platform.bodies("poll")) > 10, "恢复后的领取")
    await runtime.stop()
    waits = [seconds for seconds in runtime.pauses if seconds != module.HEARTBEAT_SECONDS]
    assert waits == [2, 4, 8, 16, 32, 60, 60, module.LEGACY_POLL_INTERVAL, 2, 2]


async def test_silent_platform_ends_running_work_after_the_control_lease(runtime):
    platform = runtime.platform
    platform.polls.append({"commands": [clone("clone-1")]})
    runtime.start()
    await runtime.until(runtime.git_running, "克隆开始")
    platform.outage = (502, {})
    # 又来问第二次，说明最后一次成功的领取早已处理完，不会再续租约。
    await runtime.until(lambda: platform.refused >= 2, "平台连不上")
    runtime.clock.ahead += module.CONTROL_LEASE_SECONDS + 20
    # 平台多半已经当这台节点掉线：停下在做的，并如实告诉平台没做完。
    await runtime.until(
        lambda: "clone-1" in platform.bodies("poll")[-1]["abandoned"], "交还没做完的操作"
    )
    await runtime.until(lambda: not runtime.git_running(), "克隆停下")


async def test_database_outage_keeps_running_work_past_the_control_lease(runtime):
    daemon, platform = runtime.daemon, runtime.platform
    platform.polls.append({"commands": [clone("clone-1")]})
    runtime.start()
    await runtime.until(runtime.git_running, "克隆开始")
    platform.outage = (503, {module.UNAVAILABLE_HEADER: "database"})
    # 又来问第二次，说明第一次的回答已经处理完。
    await runtime.until(lambda: platform.refused >= 2, "平台回库不可用")
    runtime.clock.ahead += module.CONTROL_LEASE_SECONDS + 20
    check = asyncio.create_task(daemon.watch_control_lease())
    await asyncio.sleep(0)  # 它一开始就核对一次租约
    check.cancel()
    assert not daemon.lease_lost and runtime.git_running()
    # 库一直不恢复，到更长的那个上限还是要停。
    runtime.clock.ahead += module.CONTROL_DB_OUTAGE_SECONDS
    await runtime.until(
        lambda: "clone-1" in platform.bodies("poll")[-1]["abandoned"], "交还没做完的操作"
    )


async def test_shutdown_returns_what_a_superseded_poll_had_claimed(runtime):
    """满载时槽位一空就另起一轮，上一轮可能已经领到活：停机要等它回来，把领到的交还。"""
    daemon, platform = runtime.daemon, runtime.platform
    daemon.config["max_concurrent"] = 1
    answered = threading.Event()
    late = command("late-1", "/live/close", {"session_id": "s-1", "reason": "user"})
    platform.polls.append({"commands": [chat("chat-1")]})
    platform.polls.append({"hold": answered, "commands": [late]})
    runtime.start()
    try:
        await runtime.until(lambda: "working on it" in platform.output("chat-1"), "对话的回复")
        await runtime.until(lambda: not platform.polls, "满载后的那一轮领取")
        daemon.slots_freed.set()
        await runtime.until(lambda: len(platform.bodies("poll")) >= 2, "另起的一轮领取")
        daemon.stopping.set()
        # 那一轮还没回来，不能先走：走了，平台就以为 late-1 在这台节点上跑着。
        done, _ = await asyncio.wait({runtime.running}, timeout=0.3)
        assert not done
    finally:
        answered.set()
    await runtime.stop()
    assert ["late-1"] in [body.get("abandoned") for body in platform.bodies("poll")]


async def test_a_cli_installed_later_is_found_within_a_minute(runtime):
    runtime.installed.clear()
    runtime.start()
    platform = runtime.platform
    await runtime.until(lambda: platform.bodies("heartbeat"), "心跳")
    assert platform.bodies("heartbeat")[0]["claude"]["installed"] is False
    runtime.installed.add("claude")
    runtime.clock.ahead += 61
    await runtime.until(
        lambda: platform.bodies("heartbeat")[-1]["claude"].get("models") == ["demo-model"],
        "心跳报出新装的后端",
    )
    # 一分钟才查一次：每轮领取都去查，节点会不停地起各家 CLI。
    await runtime.until(runtime.daemon.discovery_task.done, "这次发现做完")
    checked, polls = len(runtime.checked), len(platform.bodies("poll"))
    await runtime.until(lambda: len(platform.bodies("poll")) > polls + 5, "又领取了几轮")
    assert len(runtime.checked) == checked
    await runtime.stop()


async def test_shutdown_does_not_wait_for_a_cli_check_that_hangs(runtime):
    runtime.installed.clear()
    runtime.start()
    await runtime.until(lambda: runtime.platform.bodies("poll"), "领取")
    checked = len(runtime.checked)
    runtime.stuck = threading.Event()
    try:
        runtime.clock.ahead += 61
        await runtime.until(lambda: len(runtime.checked) > checked, "重新发现")
        runtime.daemon.stopping.set()
        done, _ = await asyncio.wait({runtime.running}, timeout=5)
        assert done, "被卡住的 CLI 检查拖住了停机"
    finally:
        runtime.stuck.set()


async def test_shutdown_also_stops_the_driver_a_seat_change_left_running(runtime):
    """换席位后，旧驱动为还在后台的会话留着；停机时它和它的 socket 也不能留下。"""
    daemon = runtime.daemon
    runtime.start()
    await runtime.until(lambda: runtime.platform.bodies("poll"), "领取")
    old, old_socket = daemon.drivers["claude"], daemon.socket_path("claude")
    session = {"session_id": "s-1", "owner": "u1", "deadline": 0, "busy": False, "tasks": []}
    (daemon.data_dir / "sessions/claude/live.json").write_text(json.dumps([session]))
    await daemon.refresh_live(force=True)
    daemon.rotate_driver("claude")
    new = daemon.drivers["claude"]
    assert new is not old and old.poll() is None and old_socket.is_socket()
    await runtime.stop()
    assert old.poll() is not None and new.poll() is not None
    assert not old_socket.exists() and not daemon.socket_path("claude").exists()


async def test_assistant_node_offers_the_sandbox_once_its_self_test_passes(runtime, monkeypatch):
    runtime.daemon.assistant_only = True
    # 真的自检要 Linux 上的沙箱。
    passed = sandbox.SelfTestResult({"claude": True, "codex": False})
    monkeypatch.setattr(sandbox, "self_test", lambda inputs: passed)
    runtime.start()
    platform = runtime.platform
    await runtime.until(lambda: platform.bodies("heartbeat"), "心跳")
    assert platform.bodies("heartbeat")[0]["claude"][sandbox.CAPABILITY] is False
    await runtime.until(lambda: runtime.daemon.assistant.ready["claude"], "自检")
    runtime.clock.ahead += 61
    await runtime.until(
        lambda: platform.bodies("heartbeat")[-1]["claude"][sandbox.CAPABILITY] is True,
        "心跳报出沙箱能力",
    )
    await runtime.stop()


async def test_preview_tunnel_runs_as_long_as_the_daemon(runtime):
    class Preview:
        """开发环境预览的隧道进程。"""

        running = False

        def write_command(self, *args):
            pass

        def start(self):
            self.running = True

        def stop(self):
            self.running = False

        def capability(self):
            return self.running

    preview = runtime.daemon.dev_preview = Preview()
    runtime.installed.clear()
    runtime.start()
    platform = runtime.platform
    await runtime.until(lambda: platform.bodies("heartbeat"), "心跳")
    runtime.clock.ahead += 61
    await runtime.until(
        lambda: platform.bodies("heartbeat")[-1]["claude"].get("dev_preview_v1") is True,
        "心跳报出预览能力",
    )
    await runtime.stop()
    assert preview.running is False


async def test_idle_daemon_leaves_by_itself_for_a_waiting_release(runtime, monkeypatch):
    data_dir = runtime.daemon.data_dir
    # 安排过切换，但等着切换的后台进程不在了：补起一个。
    new_release = data_dir / "release-new"
    new_release.mkdir()
    (data_dir / "prepared.json").write_text(json.dumps({"release": str(new_release)}))
    (data_dir / "switch.json").write_text("{}")
    spawned = []
    monkeypatch.setattr(
        module.install_service, "spawn_waiter", lambda *args: spawned.append(args[1])
    )
    runtime.start()
    await runtime.until(lambda: spawned == [new_release], "补起等待切换的进程")
    await runtime.until(lambda: runtime.platform.bodies("poll"), "领取")
    driver = runtime.daemon.drivers["claude"]
    with (data_dir / "switch.lock").open("a") as waiter:
        fcntl.flock(waiter, fcntl.LOCK_EX)
        await asyncio.wait({runtime.running}, timeout=10)
        assert runtime.running.done(), "有人等着切换，空闲的节点没有让位"
    runtime.running.result()
    assert driver.poll() is not None
    state = runtime.state()
    assert state["leaving"] is True and state["online"] is False


async def test_a_call_the_platform_cancelled_is_stopped_on_the_node(runtime):
    """用户点了停止：节点上那条对话要真的断开，别的对话接着跑，空出来的槽位马上能用。"""
    platform = runtime.platform
    platform.polls.append({"commands": [chat("chat-1"), chat("chat-2")]})
    runtime.start()
    for call in ("chat-1", "chat-2"):
        await runtime.until(
            lambda call=call: "working on it" in platform.output(call), f"{call} 的回复"
        )
    sessions = runtime.daemon.data_dir / "sessions/claude"
    platform.polls.append({"cancelled": ["finished-long-ago", "chat-1"]})
    await runtime.until((sessions / "session-of-chat-1.stopped").exists, "驱动那头断开")
    await runtime.until(
        lambda: (
            (platform.bodies("poll")[-1]["running"], platform.bodies("poll")[-1]["slots"])
            == (["chat-2"], 3)
        ),
        "槽位空出来",
    )
    assert not (sessions / "session-of-chat-2.stopped").exists()


async def test_a_cancelled_call_still_winding_down_keeps_its_slot(tmp_path):
    """停下来要一点时间：这期间不再报它在跑（平台已收尾），但槽位还占着，不能多领。"""
    daemon = make_daemon(tmp_path, max_concurrent=4)
    winding_down, finished = asyncio.Event(), asyncio.Event()
    replies = [
        {"commands": [{"id": "slow"}, {"id": "other"}]},
        {"cancelled": ["slow"]},
    ]
    bodies = []

    async def execute(claimed):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if claimed["id"] == "slow":
                winding_down.set()
                await finished.wait()
            raise

    async def api(path, body, *, retry=False, budget=None):
        bodies.append((body["running"], body["slots"]))
        await asyncio.sleep(0)
        return {**IDLE, **(replies.pop(0) if replies else {})}

    daemon.execute, daemon.api = execute, api
    try:
        await daemon.poll_once()
        await asyncio.sleep(0)
        await daemon.poll_once()
        await asyncio.wait_for(winding_down.wait(), 5)
        await daemon.poll_once()
        slow = daemon.tasks["slow"]
        finished.set()
        await asyncio.wait({slow}, timeout=5)
        await daemon.poll_once()
    finally:
        finished.set()
        await daemon.cancel_all()
    assert bodies == [([], 4), (["slow", "other"], 2), (["other"], 2), (["other"], 3)]


@pytest.mark.parametrize(("count", "sizes"), [(32, [32]), (70, [32, 32, 6])])
async def test_large_results_are_sent_in_batches_in_order(tmp_path, count, sizes):
    daemon = make_daemon(tmp_path)
    frames = [{"seq": seq, "data": "eA=="} for seq in range(count)]
    received = []

    def answer(request):
        assert request.url.path == "/api/runtime/calls/call-1/frames"
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0, "data": {}})

    daemon.server_protocol = 2
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://coreman.example"
    ) as daemon.http:
        await daemon.send_frames("call-1", frames)
    # 每批都在平台的上限以内，拼起来一帧不少、顺序不变，也没有再逐帧重发一遍。
    assert [len(body["frames"]) for body in received] == sizes
    assert [frame for body in received for frame in body["frames"]] == frames
    assert daemon.server_protocol == 2


async def test_a_batch_the_platform_could_not_take_is_sent_again(tmp_path, monkeypatch):
    """平台重启的那一下：没收下的那批要重发，后面的批次接着发，不能缺一截。"""
    daemon = make_daemon(tmp_path)
    frames = [{"seq": seq, "data": "eA=="} for seq in range(40)]
    statuses = collections.deque([200, 503, 200])
    accepted = []

    def answer(request):
        status = statuses.popleft()
        if status == 200:
            accepted.extend(json.loads(request.content)["frames"])
        return httpx.Response(status, json={"code": 0, "data": {}})

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(module.asyncio, "sleep", no_wait)
    daemon.server_protocol = 2
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://coreman.example"
    ) as daemon.http:
        await daemon.send_frames("call-1", frames)
    assert accepted == frames and not statuses
