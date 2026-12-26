"""守护进程本机状态：写盘失败、强制关停、让位退出与自定义 CLI 路径。"""

import asyncio
import fcntl
import json
import logging
import os

import pytest

import runtime_daemon.daemon as module
from runtime_daemon import lifecycle
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_daemon_live import daemon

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
