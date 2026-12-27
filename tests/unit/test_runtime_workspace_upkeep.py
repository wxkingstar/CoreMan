"""节点照看员工目录：定时清理真的清到每一处、交付物说明写不进去时原件不动、每轮对话刷新使用时间。"""

import errno
import json
import os
import threading
import time
import uuid
from pathlib import Path

import pytest

from runtime_daemon import archive, nodecache, scratch, session_state, state_mirror
from runtime_daemon.agent import Agent
from runtime_daemon.workspace import MARKER, STATE_DIR
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_archive import MB, FakePlatform, deliverable
from tests.unit.test_runtime_daemon_state_mirror import FakeDriver, chat, make_agent
from tests.unit.test_runtime_daemon_state_mirror import run as run_turn

DAY = 86400


def age(path, days):
    """path 连同里面的东西都是 days 天前动过的。"""
    stamp = time.time() - days * DAY
    for item in [*path.rglob("*"), path]:
        os.utime(item, (stamp, stamp))


@pytest.fixture
def agent(tmp_path, monkeypatch):
    # 节点级清理按系统临时目录里的锁文件串行，各用例用自己的一份。
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("GOCACHE", str(tmp_path / "go-build"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    root, data_dir = tmp_path / "workspaces", tmp_path / "data"
    (root / "one").mkdir(parents=True)
    data_dir.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://platform.example.com",
        token="t" * 32,
        relay_id="relay-1",
        data_dir=data_dir,
    )


def leftovers(agent, days):
    """一位员工留在节点上的东西：临时区的草稿、会话状态副本、中断的换机暂存目录、两种原生会话记录。"""
    workspace = agent.workspace("one")
    draft = scratch.directory(agent.data_dir, workspace) / f"draft-{days}"
    draft.mkdir(parents=True)
    (draft / "a.bin").write_bytes(b"x")
    root = session_state.directory(agent.data_dir, workspace, create=True)
    copy = root / STATE_DIR / "claude" / str(uuid.uuid4())
    # 用节点自己的办法建目录：权限不对的它不认。
    os.close(state_mirror.open_session(root, "claude", copy.name, create=True))
    (copy / state_mirror.MANIFEST).write_text("{}")
    stage = agent.root / f".coreman-transfer-{days}"
    stage.mkdir()
    (stage / "pack").write_bytes(b"x")
    # 原生会话记录按开头写的启动目录认人。
    claude = agent.claude_project_dir("one") / f"{uuid.uuid4()}.jsonl"
    codex = agent.codex_sessions_dir() / f"2030/01/{days:02}" / f"rollout-{uuid.uuid4()}.jsonl"
    for record in (claude, codex):
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({"cwd": str(workspace)}) + "\n")
    items = (draft, copy, stage, claude, codex)
    for path in items:
        age(path, days)
    return items


def one_round(agent, monkeypatch):
    """定时任务的线程走一圈，只真的做节点清理这一项。"""

    def start(name, function):
        if name == "node-cleanup":
            function()
        agent.stop.set()

    monkeypatch.setattr(agent, "start_background", start)
    running = set(threading.enumerate())
    agent.start_schedules()
    for thread in set(threading.enumerate()) - running:
        thread.join(30)
        assert not thread.is_alive()


def test_scheduled_cleanup_reaches_every_kind_of_leftover(agent, monkeypatch):
    old, recent = leftovers(agent, 30), leftovers(agent, 0)
    one_round(agent, monkeypatch)
    assert [path.exists() for path in old] == [False] * 5
    assert [path.exists() for path in recent] == [True] * 5


def test_cleanup_without_a_data_directory_still_sweeps_the_node(agent):
    """没有数据目录的实例没有临时区和会话副本可清，换机残留照样要清。"""
    draft, copy, *node_level = leftovers(agent, 30)
    agent.data_dir = None
    agent.clean_node()
    assert draft.exists() and copy.exists()
    assert [path.exists() for path in node_level] == [False] * 3


def test_assistant_only_instance_leaves_the_node_alone(agent):
    old = leftovers(agent, 30)
    agent.assistant_only = True
    agent.clean_node()
    assert [path.exists() for path in old] == [True] * 5


def snapshot(path):
    """一个文件或目录里每个文件的内容。"""
    paths = [path] if path.is_file() else [p for p in sorted(path.rglob("*")) if p.is_file()]
    return {p.name: p.read_bytes() for p in paths}


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_original_stays_when_the_note_cannot_be_written(agent, monkeypatch, kind):
    """内容已经传上去、说明文件却写不进去（磁盘满）：原件不动，平台那份作废，腾出空间后再来。"""
    platform = FakePlatform()
    agent.http = platform
    first, second = agent.root / "one", agent.root / "two"
    kept = first / "outputs" / "report"
    if kind == "directory":
        deliverable(first, "outputs/report")
    else:
        kept.parent.mkdir()
        kept.write_bytes(b"v" * 2 * MB)
        age(kept, 8)
    content = snapshot(kept)
    moved = deliverable(second, "outputs/report")
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: [str(first), str(second)])
    write = archive.write_atomic

    def full_disk(path, text):
        if path.is_relative_to(first):
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, text)

    monkeypatch.setattr(archive, "write_atomic", full_disk)
    agent.archive_deliverables()

    assert snapshot(kept) == content
    assert not list(first.rglob("*.archived.md"))
    assert len(platform.aborted) == 1 and len(platform.objects) == 1
    # 锁已经还回去：别的员工的照常转存，换机也不会被挡住。
    assert not moved.exists() and (second / "outputs/report.archived.md").exists()
    assert not agent.lock.locked()

    monkeypatch.setattr(archive, "write_atomic", write)
    # 失败过的隔一天才再试，按那时候算。
    later = time.time() + archive.RETRY_SECONDS + 60
    assert archive.run(agent, first, str(first), archive.Round(), later) == 1
    assert not kept.exists() and (first / "outputs/report.archived.md").exists()
    assert len(platform.objects) == 2


@pytest.fixture
def daemon(tmp_path):
    instance = make_daemon(tmp_path)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    return instance


async def test_every_turn_marks_the_directory_as_used(daemon, monkeypatch):
    """员工换走又回来聊过：旧副本清理认得出这个目录还在用，不会按以前登记的离开时间删掉它。"""
    folder = Path(daemon.config["workspace_root"]) / "one"
    marker = folder / MARKER
    marker.write_text(json.dumps({"bot_id": "b1", "origin": "platform"}))
    (folder / "new.md").write_text("回来之后写的")
    left_at = time.time() - 10 * DAY
    os.utime(marker, (left_at, left_at))
    FakeDriver(monkeypatch)

    await run_turn(daemon, chat(str(uuid.uuid4())))

    assert time.time() - marker.stat().st_mtime < 60
    assert json.loads(marker.read_text()) == {"bot_id": "b1", "origin": "platform"}
    retire = {"type": "workspace-retire", "working_dir": "one", "bot_id": "b1", "stage": "remove"}
    answer = daemon.agents["claude"].dispatch({**retire, "left_at": left_at})
    assert answer == {"success": True, "done": False, "reason": "used_since"}
    assert (folder / "new.md").exists()


async def test_turn_in_a_directory_without_a_marker_does_not_create_one(daemon, monkeypatch):
    """没有标记的是接管来的现成目录：不能因为聊过一轮就变成平台可以清理的。"""
    folder = Path(daemon.config["workspace_root"]) / "one"
    driver = FakeDriver(monkeypatch)
    await run_turn(daemon, chat(str(uuid.uuid4())))
    assert len(driver.bodies) == 1 and not (folder / MARKER).exists()
