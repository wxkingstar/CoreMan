"""节点与平台之间的控制通道：身份先落盘、走指定代理、平台忙时重试、被拒绝后放慢。"""

import asyncio
import base64
import contextlib
import http.server
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
import requests

import runtime_daemon.daemon as module
from runtime_daemon.daemon import Daemon, RuntimeAgent
from runtime_daemon.lifecycle import FatalConfigError
from tests.unit.runtime_daemon_support import make_daemon

ROOT = Path(__file__).resolve().parents[2]
# 保留域名，永远解析不出来：能收到应答只可能是经代理转过去的。
PLATFORM = "platform.invalid"


@contextlib.contextmanager
def http_server(answer):
    """本机 HTTP 服务，既当平台也当转发代理：answer(方法, 目标, 请求体) 返回状态码、头与内容。"""

    class Handler(http.server.BaseHTTPRequestHandler):
        def reply(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, headers, body = answer(self.command, self.path, json.loads(raw or b"null"))
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_CONNECT = reply  # noqa: N815 - http.server naming

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextlib.contextmanager
def recording_proxy(status=502, headers=None, body=b""):
    seen = []

    def answer(method, target, payload):
        seen.append((method, target))
        return status, headers or {}, body

    with http_server(answer) as url:
        yield url, seen


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """真的跑 prepare()：它改进程环境、占住数据目录的锁，用例结束都还原。"""
    sockets = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(module, "choose_socket_dir", lambda data_dir, node_id: sockets / "run")
    started = []

    def stop(node):
        node.log_rotator.stop()
        if node.lock_file is not None:
            node.lock_file.close()

    def prepare(path):
        node = Daemon(path)
        started.append(node)
        node.prepare()
        return node

    (tmp_path / "empty").mkdir()
    with mock.patch.dict(os.environ, {"PATH": str(tmp_path / "empty")}):
        yield SimpleNamespace(prepare=prepare, stop=stop, started=started)
    for node in started:
        stop(node)
    shutil.rmtree(sockets, ignore_errors=True)


def unregistered(tmp_path, **extra) -> Path:
    """刚装好、还没注册的节点：有安装链接，没有身份。"""
    path = make_daemon(tmp_path, install_token="link.token", **extra).config_path
    config = json.loads(path.read_text())
    for key in ("node_id", "node_token", "backends"):
        config.pop(key)
    path.write_text(json.dumps(config))
    return path


def platform_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://platform.example.com"
    )


async def test_a_restart_after_a_lost_enrollment_answer_keeps_the_identity(
    tmp_path, boot, monkeypatch
):
    """平台已登记、应答丢了：重启后换身份再注册会被拒绝，所以身份要先落盘。"""
    path = unregistered(tmp_path)
    monkeypatch.setattr(module, "FRAME_RETRY_SECONDS", 0.05)
    sent = []

    def lost(request):
        sent.append(json.loads(request.content))
        raise httpx.ReadError("connection reset")

    node = boot.prepare(path)
    async with platform_client(lost) as node.http:
        with pytest.raises(httpx.HTTPError):
            await node.enroll()
    saved = json.loads(path.read_text())
    boot.stop(node)

    def accepted(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"backends": {"claude": {"relay_id": "r"}}}})

    again = boot.prepare(path)
    async with platform_client(accepted) as again.http:
        await again.enroll()
    first, second = ((body["node_id"], body["node_token"]) for body in (sent[0], sent[-1]))
    assert first[0] and len(first[1]) >= 32
    assert second == first
    assert (saved.get("node_id"), saved.get("node_token")) == first


# --- 指定代理 -------------------------------------------------------------------------


async def test_the_daemon_reaches_the_platform_through_the_configured_proxy(
    tmp_path, boot, monkeypatch
):
    # 连不上时要重试 90 秒才放弃：代理没生效的话别等那么久。
    monkeypatch.setattr(module, "FRAME_RETRY_SECONDS", 2)
    rejected = json.dumps({"message": "安装链接已过期"}).encode()
    with recording_proxy(410, {"Content-Type": "application/json"}, rejected) as (proxy, seen):
        path = unregistered(tmp_path, api_url=f"http://{PLATFORM}", control_proxy=proxy)
        node = Daemon(path)
        boot.started.append(node)
        with pytest.raises(FatalConfigError, match="安装链接已过期"):
            await node.run()
    assert seen[0] == ("POST", f"http://{PLATFORM}/api/runtime/enroll")


@pytest.mark.parametrize(
    "scheme,expected",
    [
        ("http", ("POST", f"http://{PLATFORM}/api/infra/health")),
        ("https", ("CONNECT", f"{PLATFORM}:443")),
    ],
)
def test_reports_go_through_the_configured_proxy(tmp_path, scheme, expected):
    """健康、额度这些上报由各实例自己发，走的是另一个客户端。"""
    with recording_proxy(200 if scheme == "http" else 502, body=b'{"code": 0}') as (proxy, seen):
        daemon = make_daemon(tmp_path, api_url=f"{scheme}://{PLATFORM}", control_proxy=proxy)
        agent = RuntimeAgent(daemon, "claude", "relay-claude")
        if scheme == "http":
            assert agent.report("health", {"status": "healthy"}) == {"code": 0}
        else:
            with pytest.raises(requests.RequestException):
                agent.report("health", {"status": "healthy"})
    assert seen == [expected]


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_the_installer_downloads_through_the_configured_proxy(tmp_path, scheme):
    bindir, home = tmp_path / "bin", tmp_path / "home"
    bindir.mkdir()
    home.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    status = 200 if scheme == "http" else 502
    with recording_proxy(status, {"X-SHA256": "0" * 64}, b"not a bundle") as (proxy, seen):
        config = {
            "api_url": f"{scheme}://{PLATFORM}",
            "install_token": "link.token",
            "workspace_root": str((tmp_path / "projects").resolve()),
            "control_proxy": proxy,
        }
        script = tmp_path / "install.sh"
        encoded = base64.b64encode(json.dumps(config).encode()).decode()
        script.write_text(
            (ROOT / "runtime_daemon/install.sh").read_text().replace("__COREMAN_CONFIG__", encoded)
        )
        env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}
        result = subprocess.run(
            ["sh", str(script)], env=env, capture_output=True, text=True, timeout=60
        )
    assert result.returncode != 0
    if scheme == "http":
        # 内容经代理拿到了：停在下一步的校验，而不是下载。
        assert "安装包大小或校验值无效" in result.stderr
        machine = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), "arm64")
        bundle = f"{platform.system().lower()}/{machine}/bundle"
        assert seen == [("GET", f"http://{PLATFORM}/api/runtime/install/link.token/{bundle}")]
    else:
        assert "安装包下载失败" in result.stderr
        assert seen == [("CONNECT", f"{PLATFORM}:443")]


# --- 平台忙、断线时的重试 ----------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    """可控时钟：等待不真睡，只把钟往前拨，并记下每次等了多久。"""
    state = SimpleNamespace(now=1000.0, waits=[])

    async def sleep(seconds):
        state.waits.append(seconds)
        state.now += seconds

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    return state


def scripted(node, steps):
    """平台按 steps 逐次作答，最后一步一直重复；返回收到的请求体。"""
    received = []

    def handle(request):
        step = steps[min(len(received), len(steps) - 1)]
        received.append(json.loads(request.content))
        if isinstance(step, Exception):
            raise step
        status, headers = step
        return httpx.Response(status, headers=headers, json={"data": {"stored": len(received)}})

    node.http = platform_client(handle)
    return received


async def test_frames_survive_a_platform_rollout(tmp_path, clock):
    node = make_daemon(tmp_path)
    steps = [
        httpx.ConnectError("refused"),
        (502, {}),
        (503, {}),
        (504, {}),
        httpx.ReadError("connection reset"),
        (429, {"retry-after": "7"}),
        (429, {"retry-after": "soon"}),
        (200, {}),
    ]
    received = scripted(node, steps)
    frame = {"seq": 3, "data": "aGk="}
    async with node.http:
        result = await node.api("/api/runtime/calls/c1/frames", {"frames": [frame]}, retry=True)
    assert result == {"stored": len(steps)}
    assert received == [{"frames": [frame]}] * len(steps)
    # 逐次翻倍到 4 秒；平台说了等多久就等多久，说得看不懂按自己的节奏。
    assert clock.waits == [0.5, 1.0, 2.0, 4.0, 4.0, 7.0, 4.0]


@pytest.mark.parametrize("protocol", [1, 2])
async def test_reply_frames_are_resent_until_accepted(tmp_path, clock, protocol):
    """员工正在回的内容：新旧两种回帧方式都要一直送到平台收下为止。"""
    node = make_daemon(tmp_path)
    node.server_protocol = protocol
    received = scripted(node, [httpx.ConnectError("refused"), (503, {}), (200, {})])
    frame = {"seq": 1, "data": "aGk="}
    async with node.http:
        await node.send_frames("c1", [frame])
    assert received == [frame if protocol == 1 else {"frames": [frame]}] * 3


@pytest.mark.parametrize("failure", [httpx.ConnectError("refused"), (503, {})])
async def test_frames_are_given_up_at_the_deadline(tmp_path, clock, failure):
    node = make_daemon(tmp_path)
    scripted(node, [failure])
    async with node.http:
        with pytest.raises(httpx.ReadTimeout):
            await node.api("/api/runtime/calls/c1/frames", {"frames": []}, retry=True)
    assert sum(clock.waits) == module.FRAME_RETRY_SECONDS


@pytest.mark.parametrize(
    "failure,retry,error",
    [
        # 领取与心跳有自己的循环，不在这里重试。
        (httpx.ConnectError("refused"), False, httpx.ConnectError),
        ((503, {}), False, httpx.HTTPStatusError),
        # 平台明确拒绝的帧，重发也没用。
        ((422, {}), True, httpx.HTTPStatusError),
    ],
)
async def test_other_failures_are_reported_at_once(tmp_path, clock, failure, retry, error):
    node = make_daemon(tmp_path)
    received = scripted(node, [failure, (200, {})])
    async with node.http:
        with pytest.raises(error):
            await node.api("/api/runtime/poll", {"slots": 1}, retry=retry)
    assert len(received) == 1 and clock.waits == []


# --- 节点被停用或令牌作废 -----------------------------------------------------------------


@pytest.mark.parametrize("status,delay", [(401, 60.0), (403, 60.0), (500, 10.0)])
async def test_a_rejected_node_slows_its_heartbeats(tmp_path, status, delay):
    node = make_daemon(tmp_path)
    scripted(node, [(status, {})])
    pauses = []

    async def pause(seconds):
        pauses.append(seconds)
        node.stopping.set()

    node.pause = pause
    async with node.http:
        await node.heartbeat_loop()
    assert pauses == [delay]


async def test_a_rejected_node_polls_less_and_less_often(tmp_path, boot):
    answers = [403] * 7 + [200, 401]

    def answer(method, target, body):
        if not target.endswith("/poll"):
            return 200, {}, b'{"data": {}}'
        status = answers.pop(0)
        idle = {"commands": [], "cancelled": [], "protocol": 2}
        return status, {}, json.dumps({"data": idle, "message": "node disabled"}).encode()

    with http_server(answer) as url:
        node = Daemon(make_daemon(tmp_path, api_url=url).config_path)
        boot.started.append(node)
        waits, main, real_pause = [], asyncio.current_task(), node.pause

        async def pause(seconds):
            if asyncio.current_task() is not main:  # 心跳照常等
                return await real_pause(seconds)
            waits.append(seconds)
            if not answers:
                node.stopping.set()

        node.pause = pause
        await asyncio.wait_for(node.run(), 30)
    # 翻倍到 60 秒封顶；中间领取成功过一次，再被拒绝时从头算。
    assert waits == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 2.0]
