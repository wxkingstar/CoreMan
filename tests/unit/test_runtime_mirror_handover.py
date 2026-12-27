"""会话镜像换到别的实例：开发模式与各后端恢复到哪里、旧的怎么让开、什么时候才算镜像好了。"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path

import pytest

from runtime_daemon import state_mirror
from tests.unit import test_runtime_state_mirror as samples
from tests.unit.test_runtime_state_mirror import (
    bind_opencode,
    codex_session,
    folder_of,
    lines,
    opencode_pair,
    two_instances,
)

codex_pair, agent = samples.codex_pair, samples.agent


@pytest.fixture
def instances():
    """看得见同一份工作目录的两个实例。临时目录要短：worktree 的路径加上它就可能超过 Claude
    按路径起目录名的上限。"""
    folder = Path(tempfile.mkdtemp(prefix="cm-")).resolve()
    yield two_instances(folder)
    shutil.rmtree(folder, ignore_errors=True)


def worktree_session(agent, sid, text):
    """开发模式的一个会话：CLI 在会话自己的 worktree 里跑，对话记录放在那个路径对应的目录。"""
    project = agent.worktree_project_dir("one", sid)
    (project / sid / "subagents").mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text(text)
    (project / sid / "subagents" / "a.jsonl").write_text("{}\n")
    return project / f"{sid}.jsonl"


# ---- 开发模式的会话 ----


def test_dev_mode_session_is_restored_where_its_worktree_expects_it(instances):
    a, b = instances
    sid = str(uuid.uuid4())
    native = worktree_session(a, sid, lines(20))
    assert state_mirror.mirror(a, "one", sid) == "mirrored"

    assert state_mirror.restore(b, "one", sid) == "restored"

    project = b.worktree_project_dir("one", sid)
    assert (project / f"{sid}.jsonl").read_bytes() == native.read_bytes()
    assert (project / sid / "subagents" / "a.jsonl").read_text() == "{}\n"
    # 别处没有多出一份：CLI 只看这一个目录。
    assert list(project.parent.iterdir()) == [project]

    # 在那边续了几句再换回来：接在原来那份后面。
    with (project / f"{sid}.jsonl").open("a") as f:
        f.write(lines(5, "b"))
    assert state_mirror.mirror(b, "one", sid) == "mirrored"
    assert state_mirror.restore(a, "one", sid) == "restored"
    assert native.read_text() == lines(20) + lines(5, "b")


# ---- 两边各续了几轮，又有续接文本 ----


def start_with_fallback(agent, sid):
    queue = state_mirror.MirrorQueue({agent.provider: agent})
    turn = queue.admit(agent.provider, "one", sid, {})
    queue.prepare(turn, has_fallback=True)
    assert turn.marked
    return turn


def set_aside_copy(native):
    [aside] = native.parent.glob(f"{native.name}.diverged-*")
    return aside.read_text()


def test_diverged_codex_session_is_set_aside_for_the_text_continuation(codex_pair):
    a, b = codex_pair
    sid, thread = str(uuid.uuid4()), str(uuid.uuid4())
    codex_session(a, sid, thread, lines(20, "a"))
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    local = codex_session(b, sid, thread, lines(2, "b"))

    start_with_fallback(b, sid)

    # Codex 按线程号找记录：找不到了才会用续接文本开新的，而不是接着漏了几轮的旧记录聊。
    assert not local.exists() and b.codex_rollout(sid) is None
    assert set_aside_copy(local) == lines(2, "b")


def test_diverged_dev_mode_session_is_set_aside_for_the_text_continuation(instances):
    a, b = instances
    sid = str(uuid.uuid4())
    worktree_session(a, sid, lines(20, "a"))
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    local = worktree_session(b, sid, lines(2, "b"))

    start_with_fallback(b, sid)

    assert not local.exists()
    assert set_aside_copy(local) == lines(2, "b")


# ---- OpenCode 导不出来 ----

SESSION = "ses_abc1234567"
BROKEN = {
    # 写到一半出错：已经吐出来的半截不算数。
    "fails": "printf '{\"info\":'; exit 3",
    "says-something-else": "echo nothing to export",
    "hangs": "exec sleep 30",
}


@pytest.mark.parametrize("how", BROKEN)
def test_opencode_session_that_cannot_be_exported_leaves_no_valid_mirror(
    tmp_path, monkeypatch, how
):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, SESSION)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    folder = folder_of(a, sid)
    state_mirror.mark_open(a, "one", sid)
    cli = tmp_path / "bin" / "opencode"
    working = cli.read_text()
    cli.write_text(f"#!/bin/sh\n{BROKEN[how]}\n")
    with monkeypatch.context() as patched:
        if how == "hangs":
            run = subprocess.run
            # 不真等镜像的时限。
            patched.setattr(subprocess, "run", lambda *x, **kw: run(*x, **{**kw, "timeout": 0.2}))
        assert state_mirror.mirror(a, "one", sid) == "incomplete"

    # 清单作废、标记还在：别的实例不会把上一次的（或空的）当成最新的拿走。
    assert not (folder / "manifest.json").exists()
    assert (folder / "turn.open").read_text() == "relay-a"
    assert state_mirror.restore(b, "one", sid, wait=0) == "none"
    assert not (b.sessions_dir / sid / "opencode_import.json").exists()

    cli.write_text(working)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()


def test_opencode_export_over_the_size_limit_drops_the_mirror(tmp_path, monkeypatch):
    a, _b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, SESSION)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    folder = folder_of(a, sid)
    sizes = {
        Path(item["path"]).name: item["size"]
        for item in json.loads((folder / "manifest.json").read_text())["files"]
    }
    total = sizes["opencode_session.txt"] + sizes["opencode_import.json"]

    # 上限算的是整个会话：导出本身没超，加上绑定文件超了一个字节。
    assert state_mirror.mirror(a, "one", sid, max_bytes=total - 1) == "oversized"
    assert not folder.exists()
    assert state_mirror.mirror(a, "one", sid, max_bytes=total) == "mirrored"


# ---- 同一会话两轮重叠 ----


class Mirrors:
    """记下每次真去做镜像的会话；blocked 的那个会话停在开头等放行。"""

    def __init__(self, monkeypatch, blocked=None):
        self.runs: list[str] = []
        self.started, self.release = threading.Event(), threading.Event()
        real = state_mirror.mirror

        def mirror(agent, working_dir, sid, **kwargs):
            self.runs.append(sid)
            if sid == blocked:
                self.started.set()
                self.release.wait(5)
            return real(agent, working_dir, sid, **kwargs)

        monkeypatch.setattr(state_mirror, "mirror", mirror)


def start_turn(queue, agent, sid, text, working_dir="one"):
    """开一轮，CLI 往对话记录里写 text。"""
    turn = queue.admit("claude", working_dir, sid, {"ttl_hours": 72})
    queue.prepare(turn)
    assert turn.marked
    write(agent, sid, text, working_dir)
    return turn


def write(agent, sid, text, working_dir="one"):
    path = agent.claude_project_dir(working_dir) / f"{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(text)


def let_worker_catch_up(queue, agent):
    """镜像一个个按顺序做：排在最后的另一个工作目录做完了，之前排上的就都处理过了。"""
    queue.finish(start_turn(queue, agent, str(uuid.uuid4()), "x\n", "two"))
    assert queue.wait_idle("two", 5)


@pytest.fixture
def busy_agent(agent):
    (agent.root / "two").mkdir()
    return agent


@pytest.mark.parametrize("ends_first", ["earlier", "later"])
def test_overlapping_turns_are_mirrored_once_after_the_last_one(
    busy_agent, monkeypatch, ends_first
):
    mirrors, queue = Mirrors(monkeypatch), state_mirror.MirrorQueue({"claude": busy_agent})
    sid = str(uuid.uuid4())
    folder = folder_of(busy_agent, sid)
    earlier = start_turn(queue, busy_agent, sid, "earlier\n")
    later = start_turn(queue, busy_agent, sid, "later\n")
    done, running = (earlier, later) if ends_first == "earlier" else (later, earlier)

    queue.finish(done)
    let_worker_catch_up(queue, busy_agent)
    # 还有一轮在往里写：不做镜像，别的实例看得到标记。
    assert sid not in mirrors.runs
    assert (folder / "turn.open").exists() and not (folder / "manifest.json").exists()

    write(busy_agent, sid, "tail\n")
    queue.finish(running)
    assert queue.wait_idle("one", 5)
    assert mirrors.runs.count(sid) == 1
    copy = folder / "files" / "project" / f"{sid}.jsonl"
    assert copy.read_text() == "earlier\nlater\ntail\n"
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()


def test_queued_mirror_gives_way_to_a_turn_that_started_meanwhile(busy_agent, monkeypatch):
    slow, sid = str(uuid.uuid4()), str(uuid.uuid4())
    mirrors = Mirrors(monkeypatch, blocked=slow)
    queue = state_mirror.MirrorQueue({"claude": busy_agent})
    folder = folder_of(busy_agent, sid)
    queue.finish(start_turn(queue, busy_agent, slow, "x\n", "two"))
    assert mirrors.started.wait(5)
    # 排在一个慢的后面还没轮到，下一轮就开始了。
    queue.finish(start_turn(queue, busy_agent, sid, "first\n"))
    second = start_turn(queue, busy_agent, sid, "second\n")
    mirrors.release.set()
    let_worker_catch_up(queue, busy_agent)
    assert sid not in mirrors.runs
    assert (folder / "turn.open").exists() and not (folder / "manifest.json").exists()

    queue.finish(second)
    assert queue.wait_idle("one", 5)
    assert mirrors.runs.count(sid) == 1
    copy = folder / "files" / "project" / f"{sid}.jsonl"
    assert copy.read_text() == "first\nsecond\n"
    assert not os.path.lexists(folder / "turn.open")
