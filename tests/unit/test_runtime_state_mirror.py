"""会话状态镜像：每轮结束把会话的原生文件留一份在工作目录里，换到别的实例后从这里恢复。"""

import json
import os
import uuid

import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.workspace import STATE_DIR


def make_agent(tmp_path, name="a", provider="claude"):
    """一个实例：自己的 home 与驱动会话目录，工作区根目录共用（相当于共享盘上的两台节点）。"""
    root, home = tmp_path / "workspaces", tmp_path / f"home-{name}"
    root.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    return Agent(
        root=root,
        home=home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id=f"relay-{name}",
        provider=provider,
        sessions_dir=tmp_path / f"relay-sessions-{name}",
    )


@pytest.fixture
def agent(tmp_path):
    instance = make_agent(tmp_path)
    (instance.root / "one").mkdir()
    return instance


@pytest.fixture
def codex(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    instance = make_agent(tmp_path, provider="codex")
    (instance.root / "one").mkdir()
    return instance


def claude_session(agent, sid, text='{"type":"user"}\n' * 10):
    project = agent.claude_project_dir("one")
    (project / sid / "subagents").mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text(text)
    (project / sid / "subagents/a.jsonl").write_text("{}\n")
    (agent.sessions_dir / sid).mkdir(parents=True, exist_ok=True)
    (agent.sessions_dir / sid / "claude_usage.json").write_text('{"input": 1}')
    return project / f"{sid}.jsonl"


def codex_session(agent, sid, thread=None, text='{"type":"session_meta"}\n' * 10):
    thread = thread or str(uuid.uuid4())
    rollout = agent.codex_sessions_dir() / f"2026/11/29/rollout-2026-11-29T08-00-00-{thread}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(text)
    (agent.sessions_dir / sid).mkdir(parents=True, exist_ok=True)
    (agent.sessions_dir / sid / "codex_thread.txt").write_text(thread)
    return rollout


def folder_of(agent, sid):
    return agent.root / "one" / STATE_DIR / agent.provider / sid


def test_claude_session_is_mirrored_into_the_working_directory(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    assert state_mirror.mark_open(agent, "one", sid)
    folder = folder_of(agent, sid)
    assert (folder / "turn.open").read_text() == "relay-a"

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    files = folder / "files"
    assert (files / f"project/{sid}.jsonl").read_bytes() == native.read_bytes()
    assert (files / f"project/{sid}/subagents/a.jsonl").read_text() == "{}\n"
    assert (files / f"relay/{sid}/claude_usage.json").read_text() == '{"input": 1}'
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["provider"] == "claude" and manifest["session"] == sid
    assert manifest["writer"] == "relay-a"
    assert {(f["area"], f["path"]): f["size"] for f in manifest["files"]} == {
        ("project", f"{sid}.jsonl"): native.stat().st_size,
        ("project", f"{sid}/subagents/a.jsonl"): 3,
        ("relay", f"{sid}/claude_usage.json"): 12,
    }
    # 镜像落好了：标记撤掉。目录自带忽略规则，不会被提交进员工的仓库。
    assert not (folder / "turn.open").exists()
    assert (agent.root / "one" / STATE_DIR / ".gitignore").read_text() == "*\n"


def test_only_bytes_past_the_mirrored_size_are_copied(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 200_000)
    state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, sid) / f"files/project/{sid}.jsonl"
    # 在镜像开头做个记号：只补新增字节的话，记号还在。
    with copy.open("r+b") as f:
        f.write(b"MARK")
    with native.open("a") as f:
        f.write("b" * 5000)

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    data = copy.read_bytes()
    assert data[:4] == b"MARK" and data[4:200_000] == b"a" * 199_996
    assert data[200_000:] == b"b" * 5000
    manifest = json.loads((folder_of(agent, sid) / "manifest.json").read_text())
    assert manifest["files"][0] == {"area": "project", "path": f"{sid}.jsonl", "size": 205_000}


@pytest.mark.parametrize("damage", ["longer", "different-tail"])
def test_mirror_that_is_not_a_prefix_of_the_source_is_copied_again_in_full(agent, damage):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 100_000)
    state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, sid) / f"files/project/{sid}.jsonl"
    if damage == "longer":
        with copy.open("ab") as f:
            f.write(b"extra")
    else:
        with copy.open("r+b") as f:
            f.seek(99_990)
            f.write(b"XXXXXXXXXX")

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert copy.read_bytes() == native.read_bytes()


def test_session_that_does_not_exist_locally_leaves_no_files(agent):
    sid = str(uuid.uuid4())
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (agent.root / "one" / STATE_DIR).exists()
    # 开过轮但没留下原生会话（如这一轮在 CLI 建会话之前就失败了）：标记不留着。
    state_mirror.mark_open(agent, "one", sid)
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (folder_of(agent, sid) / "turn.open").exists()


def test_oversized_session_is_not_mirrored_and_its_old_mirror_is_removed(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    state_mirror.mirror(agent, "one", sid)
    assert folder_of(agent, sid).exists()
    with native.open("a") as f:
        f.write("x" * 4096)
    assert state_mirror.mirror(agent, "one", sid, max_bytes=1024) == "oversized"
    assert not folder_of(agent, sid).exists()


def test_mirror_that_runs_out_of_time_keeps_the_mark_and_resumes_later(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 300_000)
    state_mirror.mirror(agent, "one", sid)
    with native.open("a") as f:
        f.write("b" * 1000)
    state_mirror.mark_open(agent, "one", sid)
    folder = folder_of(agent, sid)
    copy = folder / f"files/project/{sid}.jsonl"

    with pytest.raises(state_mirror.Expired):
        state_mirror.mirror(agent, "one", sid, seconds=-1)

    # 没做完：清单还是上一次的（只认 300000 字节），标记留着，别的实例据此知道镜像不是最新的。
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["files"][0]["size"] == 300_000 and copy.stat().st_size == 300_000
    assert (folder / "turn.open").exists()

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    assert copy.read_bytes() == native.read_bytes()
    assert not (folder / "turn.open").exists()


def test_codex_rollout_and_binding_are_mirrored_and_a_replaced_thread_is_dropped(codex):
    sid = str(uuid.uuid4())
    rollout = codex_session(codex, sid)
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    files = folder_of(codex, sid) / "files"
    rel = rollout.relative_to(codex.codex_sessions_dir()).as_posix()
    assert (files / "codex" / rel).read_bytes() == rollout.read_bytes()
    assert (files / f"relay/{sid}/codex_thread.txt").exists()
    # 会话改绑了新的 thread：镜像里原来那份 rollout 不再留着。
    newer = codex_session(codex, sid, text='{"type":"session_meta"}\n')
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    assert not (files / "codex" / rel).exists()
    assert (files / "codex" / newer.relative_to(codex.codex_sessions_dir())).exists()


def fake_opencode(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text('#!/bin/sh\nprintf \'{"info":{"id":"%s"},"messages":[]}\' "$2"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_opencode_session_is_exported_into_the_mirror_not_the_driver_directory(
    tmp_path, monkeypatch
):
    fake_opencode(tmp_path, monkeypatch)
    agent = make_agent(tmp_path, provider="opencode")
    (agent.root / "one").mkdir()
    sid = str(uuid.uuid4())
    (agent.sessions_dir / sid).mkdir(parents=True)
    (agent.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    files = folder_of(agent, sid) / "files/relay" / sid
    assert json.loads((files / "opencode_import.json").read_text())["info"]["id"] == (
        "ses_abc1234567"
    )
    assert (files / "opencode_session.txt").read_text() == "ses_abc1234567"
    # 驱动的会话目录里不多出导出文件：否则驱动下一轮会白白导入一次。
    assert not (agent.sessions_dir / sid / "opencode_import.json").exists()


def test_antigravity_sessions_are_never_mirrored(tmp_path):
    agent = make_agent(tmp_path, provider="antigravity")
    (agent.root / "one").mkdir()
    sid = str(uuid.uuid4())
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (agent.root / "one" / STATE_DIR).exists()


def test_linked_state_directory_is_refused(agent, tmp_path):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    outside = tmp_path / "outside"
    outside.mkdir()
    (agent.root / "one" / STATE_DIR).symlink_to(outside)
    assert state_mirror.mark_open(agent, "one", sid) is False
    with pytest.raises(OperationError):
        state_mirror.mirror(agent, "one", sid)
    assert list(outside.iterdir()) == []
