"""守护进程本机状态：写盘失败、强制关停、让位退出与自定义 CLI 路径。"""

import asyncio
import fcntl
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon import lifecycle
from runtime_daemon.daemon import Daemon
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_daemon_live import FakeDrivers, daemon, session, sleeping_process

__all__ = ["daemon"]

IDLE = {"commands": [], "cancelled": [], "protocol": 2}


@pytest.fixture
def disk(monkeypatch):
    """disk["full"] 为真时，点名的文件写不进去；和真的磁盘满一样报 OSError。"""
    state = {"full": False, "files": {"state.json"}}
    write = module.atomic_write

    def limited(path, content, **kwargs):
        if state["full"] and path.name in state["files"]:
            raise OSError(28, "No space left on device")
        write(path, content, **kwargs)

    monkeypatch.setattr(module, "atomic_write", limited)
    return state


def runnable(node, monkeypatch, tmp_path, api, execute=None):
    """让 run() 只剩领取、心跳与关停。"""

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(node, "prepare", lambda: None)
    node.socket_dir = tmp_path
    monkeypatch.setattr(node, "socket_path", lambda *args: tmp_path / "none.sock")
    monkeypatch.setattr(node, "discover", nothing)
    monkeypatch.setattr(node, "api", api)
    monkeypatch.setattr(node, "execute", execute or nothing)


async def test_a_full_disk_does_not_stop_heartbeats_or_claims(tmp_path, monkeypatch, disk, caplog):
    node = make_daemon(tmp_path)
    disk["full"] = True
    beats, executed = asyncio.Queue(), asyncio.Event()
    claimed = False

    async def api(path, body, *, retry=False, budget=None):
        nonlocal claimed
        if path == "/api/runtime/heartbeat":
            beats.put_nowait(body)
            return {}
        if "wait" not in body or not beats.qsize():
            await asyncio.sleep(0)
            return IDLE
        if claimed:
            await node.stopping.wait()
            return IDLE
        claimed = True
        return {**IDLE, "commands": [{"id": "call-1"}]}

    async def execute(command):
        executed.set()

    monkeypatch.setattr(module, "HEARTBEAT_SECONDS", 0)
    runnable(node, monkeypatch, tmp_path, api, execute)
    with caplog.at_level(logging.WARNING, logger=module.LOG.name):
        running = asyncio.create_task(node.run())
        await asyncio.wait_for(executed.wait(), 5)
        for _ in range(beats.qsize() + 3):
            await asyncio.wait_for(beats.get(), 5)
        assert not running.done()
        assert len([r for r in caplog.records if "State file not written" in r.message]) == 1
        disk["full"] = False
        for _ in range(beats.qsize() + 3):
            await asyncio.wait_for(beats.get(), 5)
        assert json.loads((tmp_path / "state.json").read_text())["online"] is True
        node.stopping.set()
        await asyncio.wait_for(running, 5)


def test_a_failed_write_leaves_no_temporary_file(tmp_path, monkeypatch):
    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError):
        module.atomic_write(tmp_path / "state.json", "{}")
    assert list(tmp_path.iterdir()) == []


def test_backends_that_could_not_be_saved_are_added_again_later(tmp_path, disk):
    node = make_daemon(tmp_path)
    disk.update(full=True, files={"config.json"})
    node.add_backends({"opencode": {"relay_id": "relay-o"}})
    disk["full"] = False
    assert "opencode" not in json.loads(node.config_path.read_text())["backends"]
    node.add_backends({"opencode": {"relay_id": "relay-o"}})
    saved = json.loads(node.config_path.read_text())["backends"]
    assert saved["opencode"] == {"relay_id": "relay-o"}


async def test_the_node_stays_when_it_cannot_record_that_it_is_leaving(daemon, disk):
    disk["full"] = True
    with (daemon.data_dir / lifecycle.SWITCH_LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert not await daemon.leave_for_switch()
        assert not daemon.leaving
        disk["full"] = False
        assert await daemon.leave_for_switch()
    assert json.loads((daemon.data_dir / "state.json").read_text())["leaving"] is True


# ---- 强制关停 ----


async def test_shutdown_reports_running_conversations_once_the_driver_is_gone(
    tmp_path, monkeypatch
):
    node = make_daemon(tmp_path)
    process = node.drivers["claude"] = sleeping_process()
    told = []

    async def api(path, body, **_kwargs):
        told.append((sorted(body["abandoned"]), process.poll()))
        return IDLE

    monkeypatch.setattr(node, "api", api)
    node.tasks["chat"] = asyncio.create_task(asyncio.sleep(60))
    node.tasks["finished"] = asyncio.create_task(asyncio.sleep(0))
    await node.tasks["finished"]
    try:
        await asyncio.wait_for(node.stop_work(), 10)
    finally:
        process.kill()
        process.wait()
    assert told == [(["chat"], -signal.SIGTERM)]


async def test_a_full_node_reports_its_conversations_before_the_long_poll_returns(
    tmp_path, monkeypatch
):
    """满载的节点停机时有一轮长轮询还没回来：不等它，先停工作、告诉平台。"""
    node = make_daemon(tmp_path, max_concurrent=1)
    working, polled, answered, told = (asyncio.Event() for _ in range(4))
    returned = []

    async def api(path, body, *, retry=False, budget=None):
        if path != "/api/runtime/poll":
            return {}
        if "abandoned" in body and "wait" not in body:
            returned.extend(body["abandoned"])
            told.set()
            return IDLE
        if not working.is_set():
            return {**IDLE, "commands": [{"id": "call-1"}]}
        polled.set()
        await answered.wait()
        return {**IDLE, "commands": [{"id": "late"}]}

    async def execute(command):
        working.set()
        await asyncio.Event().wait()

    runnable(node, monkeypatch, tmp_path, api, execute)
    running = asyncio.create_task(node.run())
    await asyncio.wait_for(polled.wait(), 5)
    node.stopping.set()
    try:
        await asyncio.wait_for(told.wait(), 3)
        assert returned == ["call-1"]
    finally:
        answered.set()
        await asyncio.wait_for(running, 10)
    assert returned == ["call-1", "late"] and not node.tasks
    # 长轮询最后才返回，本机记录仍要是离线。
    assert json.loads((tmp_path / "state.json").read_text())["online"] is False


# ---- 并发上限 ----


async def test_a_node_reports_no_more_free_slots_than_an_older_platform_accepts(tmp_path):
    node = make_daemon(tmp_path, max_concurrent=40)
    asked = []

    async def api(path, body, *, retry=False, budget=None):
        asked.append(body["slots"])
        return IDLE

    node.api = api
    await node.poll_once()
    assert asked == [32]


async def test_a_node_reports_only_models_an_older_platform_accepts(tmp_path, monkeypatch):
    node = make_daemon(tmp_path)
    models = ["x" * 151, "", *(f"m-{n}" for n in range(101))]

    def driver(request):
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": name} for name in models]})
        return httpx.Response(200, json={"capabilities": {}})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_kw: httpx.MockTransport(driver))
    monkeypatch.setattr(module, "cli_status", lambda *_args: {"installed": True, "login": "ready"})
    monkeypatch.setattr(module, "RuntimeAgent", lambda *_args: type("Fake", (), {})())
    monkeypatch.setattr(node, "start_driver", lambda provider: None)
    monkeypatch.setattr(node, "socket_path", lambda *_args: tmp_path / "none.sock")
    await node.discover()
    assert node.capabilities["claude"]["models"] == [f"m-{n}" for n in range(100)]


# ---- 让位与自定义 CLI 路径 ----


async def test_leave_waits_until_the_session_table_was_read_after_the_last_turn(
    daemon, monkeypatch
):
    drivers = FakeDrivers(monkeypatch, {"claude.sock": []})
    daemon.drivers["claude"] = sleeping_process()
    await daemon.refresh_live(force=True)
    # 随后一轮对话结束，会话进入后台阶段，但下一次读表恰好没读到。
    daemon.live_table.call_ended[0] = time.monotonic()
    drivers.lists["claude.sock"] = httpx.ConnectError("busy")
    with (daemon.data_dir / lifecycle.SWITCH_LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert not await daemon.leave_for_switch()
        drivers.lists["claude.sock"] = [session("s-1")]
        assert not await daemon.leave_for_switch()
        drivers.lists["claude.sock"] = []
        assert await daemon.leave_for_switch()


def test_clearing_a_custom_cli_path_goes_back_to_the_system_one(tmp_path, monkeypatch):
    sockets = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(module, "choose_socket_dir", lambda data_dir, node_id: sockets / "run")
    system, custom = tmp_path / "system/claude", tmp_path / "custom/claude"
    for path in (system, custom):
        path.parent.mkdir()
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
    config_path = make_daemon(tmp_path / "data", path=str(system.parent)).config_path
    config = json.loads(config_path.read_text())
    found = []
    monkeypatch.setattr(os, "environ", os.environ.copy())
    try:
        for claude_path in (str(custom), ""):
            config_path.write_text(json.dumps({**config, "claude_path": claude_path}))
            node = Daemon(config_path)
            node.prepare()
            node.log_rotator.stop()
            node.lock_file.close()
            found.append(Path(shutil.which("claude", path=os.environ["PATH"])).resolve())
    finally:
        shutil.rmtree(sockets, ignore_errors=True)
    assert found == [custom.resolve(), system.resolve()]


# ---- 读 Codex 额度 ----

FAKE_CODEX = """#!{python}
import json, os, sys, time
for line in sys.stdin:
    if json.loads(line).get("id") == 3:
        break
if {answers}:
    print(json.dumps({{"id": 3, "error": {{"code": -32600}}}}), flush=True)
    sys.stdin.read()
    time.sleep(60)
"""


@pytest.fixture
def codex(tmp_path, monkeypatch, daemon):
    def install(answers):
        script = tmp_path / "bin" / "codex"
        script.parent.mkdir()
        script.write_text(FAKE_CODEX.format(python=sys.executable, answers=answers))
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")
        return daemon.agents["codex"]

    return install


def test_codex_error_answer_fails_at_once(codex):
    agent = codex(answers=True)
    started = time.monotonic()
    with pytest.raises(module.OperationError, match="Codex 未返回额度数据"):
        agent.codex_limits()
    assert time.monotonic() - started < 10


def test_codex_that_just_exited_is_an_unanswered_read(codex, monkeypatch):
    agent = codex(answers=False)
    poll = subprocess.Popen.poll

    def before_reaping(self):
        """刚好在它退出的那一刻问：还没收尸，说还在跑。"""
        monkeypatch.setattr(subprocess.Popen, "poll", poll)
        return None

    def zombie(pid, number):
        raise PermissionError(1, "Operation not permitted")  # macOS 对只剩僵尸的进程组这样报

    monkeypatch.setattr(subprocess.Popen, "poll", before_reaping)
    monkeypatch.setattr(os, "killpg", zombie)
    with pytest.raises(module.OperationError, match="Codex 未返回额度数据"):
        agent.codex_limits()
