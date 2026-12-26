"""守护进程本机状态：写盘失败、强制关停、让位退出与自定义 CLI 路径。"""

import asyncio
import fcntl
import json
import logging
import os
import signal

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon import lifecycle
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_daemon_live import daemon, sleeping_process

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
