"""守护进程代员工做的节点操作：平台取消时子进程要真的停下，浏览器文件只进出员工自己的目录。"""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime_daemon import browser_files
from runtime_daemon.daemon import RuntimeAgent
from runtime_daemon.workspace import MARKER
from tests.unit.runtime_daemon_support import make_daemon


@pytest.fixture
def daemon(tmp_path):
    return make_daemon(tmp_path.resolve())


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def test_cancelled_operation_stops_git_before_the_lock_is_released(
    daemon, tmp_path, monkeypatch
):
    """平台取消克隆：Git 进程先结束、操作锁放开，这次操作才算收尾，之后不再发任何结果。"""
    pid_file = tmp_path / "git.pid"
    git = tmp_path / "bin" / "git"
    git.parent.mkdir()
    # 停得慢一点的 Git：收到停止信号后还要收拾一会儿。
    git.write_text(
        "#!/bin/sh\n"
        "trap 'sleep 0.3; exit 143' TERM\n"
        f'echo $$ > "{pid_file}.tmp" && mv "{pid_file}.tmp" "{pid_file}"\n'
        "while :; do sleep 0.05; done\n"
    )
    git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{git.parent}:/usr/bin:/bin")
    agent = daemon.agents["claude"] = RuntimeAgent(daemon, "claude", "relay-claude")
    sent = []

    async def send_frames(identity, frames):
        sent.extend(frames)

    daemon.send_frames = send_frames
    body = {
        "type": "pull",
        "git_url": "https://github.com/example/demo.git",
        "working_dir": "demo-bot",
    }
    call = asyncio.create_task(
        daemon.execute(
            {
                "id": "call-1",
                "provider": "claude",
                "method": "POST",
                "path": "/",
                "body": base64.b64encode(json.dumps(body).encode()).decode(),
            }
        )
    )
    pid = 0
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists():
            assert not call.done() and time.monotonic() < deadline, "克隆没有开始"
            await asyncio.sleep(0.01)
        pid = int(pid_file.read_text())
        assert agent.lock.locked() and "call-1" in daemon.operations
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert not alive(pid)
        # 锁已经放开，下一个操作马上能做。
        assert agent.lock.acquire(blocking=False)
        agent.lock.release()
        assert sent == [] and "call-1" not in daemon.operations
    finally:
        if pid and alive(pid):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pid, signal.SIGKILL)


CONTENT = b"quarterly,42\n"
OWNER, OTHER = "bot-1", "bot-2"


def workspace(daemon, name: str, owner: str | None) -> Path:
    folder = Path(daemon.config["workspace_root"]) / name
    folder.mkdir()
    if owner is not None:
        (folder / MARKER).write_text(json.dumps({"bot_id": owner}))
    return folder


def files(agent, folder: Path, action: str, path: str = "report.csv", **params) -> dict:
    return agent.dispatch(
        {
            "type": "workspace-personal",
            "bot_id": OWNER,
            "working_dir": str(folder),
            "path": path,
            "action": action,
            **params,
        }
    )


def test_browser_files_move_in_and_out_of_the_bots_own_directory(daemon):
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    folder = workspace(daemon, "demo-bot", OWNER)
    assert files(agent, folder, "check") == {"success": True}
    upload = {"transfer_id": "t1"}
    assert files(agent, folder, "start", size=len(CONTENT), **upload)["success"]
    data = base64.b64encode(CONTENT).decode()
    assert files(agent, folder, "write", offset=0, data=data, **upload)["success"]
    digest = hashlib.sha256(CONTENT).hexdigest()
    assert files(agent, folder, "finish", sha256=digest, **upload)["success"]
    assert (folder / "report.csv").read_bytes() == CONTENT

    found = files(agent, folder, "inspect")
    assert (found["success"], found["size"], found["sha256"]) == (True, len(CONTENT), digest)
    block = files(agent, folder, "read", version=found["version"], offset=0, length=len(CONTENT))
    assert base64.b64decode(block["data"]) == CONTENT


def test_an_upload_left_unfinished_is_cleared_by_later_requests(daemon, monkeypatch):
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    folder = workspace(daemon, "demo-bot", OWNER)
    ahead = 0
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + ahead)
    monkeypatch.setattr(browser_files, "time", clock)
    before = sorted(folder.iterdir())
    assert files(agent, folder, "start", size=len(CONTENT), transfer_id="t1")["success"]
    assert len(list(folder.iterdir())) == len(before) + 1
    # 浏览器中途关掉，没人来收尾：过期后临时文件不能一直留在员工的目录里。
    ahead = 3601
    assert files(agent, folder, "check", path="other.csv")["success"]
    assert sorted(folder.iterdir()) == before


@pytest.mark.parametrize("owner", [None, OTHER])
def test_browser_files_stay_out_of_directories_not_marked_as_the_bots(daemon, owner):
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    folder = workspace(daemon, "shared", owner)
    (folder / "report.csv").write_bytes(CONTENT)
    before = sorted(folder.iterdir())
    assert files(agent, folder, "inspect") == {"success": False}
    assert files(agent, folder, "check", path="new.csv") == {"success": False}
    start = files(agent, folder, "start", path="new.csv", size=4, transfer_id="t1")
    assert start == {"success": False}
    assert sorted(folder.iterdir()) == before and not agent.private_files.pending


def test_browser_files_cannot_reach_a_neighbouring_directory(daemon):
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    own = workspace(daemon, "demo-bot", OWNER)
    other = workspace(daemon, "other-bot", OTHER)
    (other / "report.csv").write_bytes(CONTENT)
    (own / "link").symlink_to(other)
    for path in ("../other-bot/report.csv", str(other / "report.csv"), "link/report.csv"):
        assert files(agent, own, "inspect", path=path) == {"success": False}, path


def test_assistant_only_nodes_do_not_serve_ordinary_bots_files(tmp_path):
    daemon = make_daemon(tmp_path.resolve(), assistant_only=True)
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    folder = workspace(daemon, "demo-bot", OWNER)
    (folder / "report.csv").write_bytes(CONTENT)
    assert files(agent, folder, "inspect") == {"success": False}
