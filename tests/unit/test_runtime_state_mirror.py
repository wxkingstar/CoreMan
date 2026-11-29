"""会话状态镜像：每轮结束把会话的原生文件留一份在工作目录里，换到别的实例后从这里恢复。"""

import json
import os
import threading
import time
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


def lines(count, char="a"):
    """count 行、每行 100 字节的对话记录：镜像只认到最后一个换行为止。"""
    return (char * 99 + "\n") * count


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
    native = claude_session(agent, sid, lines(2000))
    state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, sid) / f"files/project/{sid}.jsonl"
    # 在镜像开头做个记号：只补新增字节的话，记号还在。
    with copy.open("r+b") as f:
        f.write(b"MARK")
    with native.open("a") as f:
        f.write(lines(50, "b"))

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    data = copy.read_bytes()
    assert data[:4] == b"MARK" and data[4:200_000] == lines(2000).encode()[4:]
    assert data[200_000:] == lines(50, "b").encode()
    manifest = json.loads((folder_of(agent, sid) / "manifest.json").read_text())
    assert manifest["files"][0] == {"area": "project", "path": f"{sid}.jsonl", "size": 205_000}


@pytest.mark.parametrize("damage", ["longer", "different-tail"])
def test_mirror_that_is_not_a_prefix_of_the_source_is_copied_again_in_full(agent, damage):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, lines(1000))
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
    native = claude_session(agent, sid, lines(3000))
    state_mirror.mirror(agent, "one", sid)
    with native.open("a") as f:
        f.write(lines(10, "b"))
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
    """假的 opencode：每个实例的数据库是它 home 下的 .fake-opencode/（CLI 在 home 里跑），
    有这个会话就导出，没有就像真 CLI 一样报找不到。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ -e ".fake-opencode/$2" ]; then\n'
        '  printf \'{"info":{"id":"%s"},"messages":[]}\' "$2"\n'
        "else\n"
        # 与驱动测试里的假 CLI 一样：真 CLI 找不到会话时在 stderr 打这一行（带颜色），退出码 1。
        "  printf '\\033[91m\\033[1mError: \\033[0mSession not found\\n' >&2\n"
        "  exit 1\n"
        "fi\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def known_to_opencode(agent, session):
    (agent.home / ".fake-opencode").mkdir(exist_ok=True)
    (agent.home / ".fake-opencode" / session).write_text("")


def test_opencode_session_is_exported_into_the_mirror_not_the_driver_directory(
    tmp_path, monkeypatch
):
    fake_opencode(tmp_path, monkeypatch)
    agent = make_agent(tmp_path, provider="opencode")
    (agent.root / "one").mkdir()
    sid = str(uuid.uuid4())
    (agent.sessions_dir / sid).mkdir(parents=True)
    (agent.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")
    known_to_opencode(agent, "ses_abc1234567")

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
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert list(outside.iterdir()) == []


# ---- 恢复 ----


def two_instances(tmp_path):
    a, b = make_agent(tmp_path, "a"), make_agent(tmp_path, "b")
    (a.root / "one").mkdir()
    return a, b


def test_mirror_leaves_another_instances_open_mark_alone(tmp_path):
    """镜像做完只撤自己写的 turn.open：迟到的旧节点不能撤掉新节点这一轮的标记。"""
    a, b = two_instances(tmp_path)
    sid, empty = str(uuid.uuid4()), str(uuid.uuid4())
    claude_session(a, sid)
    for one in (sid, empty):
        assert state_mirror.mark_open(b, "one", one)

    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    # 本机没有这个会话、也没有更早的镜像：同样不撤别人的标记。
    assert state_mirror.mirror(a, "one", empty) == "absent"

    for one in (sid, empty):
        assert (folder_of(a, one) / "turn.open").read_text() == b.relay_id
    assert (folder_of(a, sid) / "manifest.json").exists()
    # 自己的标记照常撤掉。
    assert state_mirror.mark_open(a, "one", sid)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    assert not (folder_of(a, sid) / "turn.open").exists()


def test_restore_when_the_session_is_missing_locally(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    restored = b.claude_project_dir("one") / f"{sid}.jsonl"
    assert restored.read_bytes() == native.read_bytes()
    assert restored.stat().st_mode & 0o777 == 0o600
    assert (b.claude_project_dir("one") / sid / "subagents/a.jsonl").exists()
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 1}'
    # 已经和镜像一样新：再来一次什么都不做。
    assert state_mirror.restore(b, "one", sid) == "none"


def test_restore_is_skipped_when_the_local_session_is_newer(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, "old\nand newer turns on this instance\n")
    (b.sessions_dir / sid / "claude_usage.json").write_text('{"input": 2}')

    assert state_mirror.restore(b, "one", sid) == "none"

    assert local.read_text() == "old\nand newer turns on this instance\n"
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 2}'


def test_restore_replaces_a_shorter_local_session_and_its_baseline(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    local = claude_session(b, sid, "old\n")
    (b.sessions_dir / sid / "claude_usage.json").write_text('{"input": 0}')
    native = claude_session(a, sid, "old\nturns that happened on the other instance\n")
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert local.read_bytes() == native.read_bytes()
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 1}'


def test_restore_copies_only_the_bytes_the_manifest_lists(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    # 之后的一轮镜像到一半：副本比清单长，多出来的半行不能恢复出去。
    with (folder_of(a, sid) / f"files/project/{sid}.jsonl").open("ab") as f:
        f.write(b'{"type":"assis')

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_own_open_mark_means_the_local_session_is_the_newest(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    # b 上跑过一轮（标记是它的）、镜像没做成，本机的原生文件又没了：不拿旧镜像盖回来。
    state_mirror.mark_open(b, "one", sid)
    assert state_mirror.restore(b, "one", sid, wait=0) == "none"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_stale_mirror_is_left_alone_when_the_platform_sent_a_text_fallback(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    # a 上又开了一轮，它的镜像一直没落好：清单比实际的会话旧。
    state_mirror.mark_open(a, "one", sid)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=0) == "stale"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()
    # 没有续接文本可用：恢复到清单为止，总比从空会话开始强。
    assert state_mirror.restore(b, "one", sid, has_fallback=False, wait=0) == "restored"
    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_stale_mirror_still_replaces_an_older_local_session(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    local = claude_session(b, sid, "old\n")
    claude_session(a, sid, "old\nnewer\n")
    state_mirror.mirror(a, "one", sid)
    state_mirror.mark_open(a, "one", sid)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=0) == "restored"
    assert local.read_text() == "old\nnewer\n"


def test_restore_waits_for_another_instance_to_finish_mirroring(tmp_path, monkeypatch):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mark_open(a, "one", sid)
    polls = []

    def sleep(seconds):
        # a 的镜像在 b 第一次等待时落好。
        polls.append(seconds)
        if len(polls) == 1:
            assert state_mirror.mirror(a, "one", sid) == "mirrored"

    monkeypatch.setattr(state_mirror.time, "sleep", sleep)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=5) == "restored"

    assert polls == [state_mirror.RESTORE_POLL]
    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_manifest_cannot_point_at_another_session(tmp_path):
    a, b = two_instances(tmp_path)
    sid, victim = str(uuid.uuid4()), str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    folder = folder_of(a, sid)
    manifest = json.loads((folder / "manifest.json").read_text())
    planted = folder / f"files/relay/{victim}/claude_usage.json"
    planted.parent.mkdir(parents=True)
    planted.write_text("{}")
    manifest["files"].append({"area": "relay", "path": f"{victim}/claude_usage.json", "size": 2})
    (folder / "manifest.json").write_text(json.dumps(manifest))

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / victim).exists()
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_codex_session_is_restored_with_its_binding(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    a = make_agent(tmp_path, "a", provider="codex")
    b = make_agent(tmp_path, "b", provider="codex")
    (a.root / "one").mkdir()
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    rel = rollout.relative_to(a.codex_sessions_dir())
    assert (b.codex_sessions_dir() / rel).read_bytes() == rollout.read_bytes()
    assert (b.sessions_dir / sid / "codex_thread.txt").read_text() == (
        a.sessions_dir / sid / "codex_thread.txt"
    ).read_text()
    assert b.codex_rollout(sid) == b.codex_sessions_dir() / rel


def test_opencode_export_is_handed_to_the_driver_of_another_instance(tmp_path, monkeypatch):
    fake_opencode(tmp_path, monkeypatch)
    a = make_agent(tmp_path, "a", provider="opencode")
    b = make_agent(tmp_path, "b", provider="opencode")
    (a.root / "one").mkdir()
    sid = str(uuid.uuid4())
    (a.sessions_dir / sid).mkdir(parents=True)
    (a.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")
    known_to_opencode(a, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    # 写镜像的实例自己不用恢复。
    assert state_mirror.restore(a, "one", sid) == "none"

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert (b.sessions_dir / sid / "opencode_session.txt").read_text() == "ses_abc1234567"
    # 驱动下一轮续聊前会导入这份导出（见驱动的 importCarried）。
    assert (b.sessions_dir / sid / "opencode_import.json").exists()


def test_backends_without_mirrors_are_never_restored(tmp_path):
    agent = make_agent(tmp_path, provider="antigravity")
    (agent.root / "one").mkdir()
    planted = agent.root / "one" / STATE_DIR / "antigravity" / str(uuid.uuid4())
    planted.mkdir(parents=True)
    (planted / "manifest.json").write_text('{"files": []}')
    assert state_mirror.restore(agent, "one", planted.name) == "none"


# ---- 查询与清理 ----


def test_status_tells_current_mirrors_from_available_ones(tmp_path):
    a, b = two_instances(tmp_path)
    current, grown, open_turn, missing = (str(uuid.uuid4()) for _ in range(4))
    for sid in (current, grown, open_turn):
        claude_session(a, sid)
        state_mirror.mirror(a, "one", sid)
    with (a.claude_project_dir("one") / f"{grown}.jsonl").open("a") as f:
        f.write("后台任务又写了一段\n")
    state_mirror.mark_open(a, "one", open_turn)

    result = a.dispatch(
        {
            "type": "session-mirror-status",
            "working_dir": "one",
            "bot_id": "b1",
            "sessions": [current, grown, open_turn, missing],
        }
    )

    assert result["success"] is True
    assert result["current"] == [current]
    assert result["available"] == [current, grown]
    # 别的实例看得到这份目录、本机没有这些会话：完好的镜像就是它那里唯一、也是最新的一份
    # （如经镜像换过来、还没聊过一轮），算 current，再换走时照样不用逐个搬。
    other = state_mirror.status(b, "one", [current, grown, open_turn, missing])
    assert other == {"current": [current, grown], "available": [current, grown]}
    with pytest.raises(OperationError):
        a.dispatch(
            {
                "type": "session-mirror-status",
                "working_dir": "one",
                "bot_id": "b1",
                "sessions": ["../x"],
            }
        )


@pytest.mark.parametrize("damage", ["short", "symlink", "missing"])
def test_status_does_not_call_a_session_current_when_its_mirror_file_is_damaged(agent, damage):
    """原生文件与清单一致、镜像文件本身却坏了：换机不会带走它，不能算 current。"""
    intact, broken = str(uuid.uuid4()), str(uuid.uuid4())
    for sid in (intact, broken):
        claude_session(agent, sid)
        state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, broken) / "files" / "project" / f"{broken}.jsonl"
    if damage == "short":
        copy.write_text("x")
    elif damage == "symlink":
        other = copy.parent / "elsewhere"
        other.write_text(copy.read_text())
        copy.unlink()
        copy.symlink_to(other)
    else:
        copy.unlink()

    result = state_mirror.status(agent, "one", [intact, broken])

    assert result["current"] == [intact]
    assert broken in result["available"]


def test_session_known_only_through_a_damaged_mirror_is_not_current(tmp_path):
    """本机没有原生文件时只凭镜像本身：镜像文件坏了就不算 current。"""
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    (folder_of(a, sid) / "files" / "project" / f"{sid}.jsonl").write_text("x")

    assert state_mirror.status(b, "one", [sid]) == {"current": [], "available": [sid]}


def test_opencode_sessions_are_never_reported_current(tmp_path, monkeypatch):
    """OpenCode 的原生状态只有一个定长的绑定文件，比不出镜像是不是最新：只报 available。"""
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    assert state_mirror.mirror(a, "one", sid) == "mirrored"

    assert state_mirror.status(a, "one", [sid]) == {"current": [], "available": [sid]}
    assert state_mirror.status(b, "one", [sid]) == {"current": [], "available": [sid]}


def test_ping_reports_whether_sessions_can_be_mirrored(tmp_path):
    assert make_agent(tmp_path).dispatch({"type": "ping"})["session_mirror"] == 1
    other = make_agent(tmp_path, provider="antigravity")
    assert other.dispatch({"type": "ping"})["session_mirror"] == 0


def test_ping_reports_no_session_mirror_when_this_node_opted_out(tmp_path, monkeypatch):
    """节点配置里关了镜像：与 workspace_state 一样不报 session_mirror。"""
    agent = make_agent(tmp_path)
    monkeypatch.setattr(agent, "state_mirror_enabled", lambda: False)
    assert agent.dispatch({"type": "ping"})["session_mirror"] == 0


def test_prune_removes_mirrors_idle_longer_than_the_session_ttl(agent):
    fresh, idle = str(uuid.uuid4()), str(uuid.uuid4())
    for sid in (fresh, idle):
        claude_session(agent, sid)
        state_mirror.mirror(agent, "one", sid)
    old = time.time() - 73 * 3600
    for path in (folder_of(agent, idle), folder_of(agent, idle) / "manifest.json"):
        os.utime(path, (old, old))
    stray = agent.root / "one" / STATE_DIR / "claude" / "not-a-session"
    stray.mkdir()
    os.utime(stray, (old, old))

    assert state_mirror.prune(agent.root / "one", 72) == 1

    assert folder_of(agent, fresh).exists() and not folder_of(agent, idle).exists()
    assert stray.exists()


# ---- 镜像目录由员工写得到：路径随时可能被换掉 ----


def outside_with_canary(tmp_path):
    """镜像目录之外的一个目录，里面有一份不能被动到的文件。"""
    outside = tmp_path / "outside"
    (outside / "project").mkdir(parents=True)
    (outside / "canary.txt").write_text("keep")
    (outside / "project" / "canary.txt").write_text("keep")
    return outside


def tree(path):
    return sorted(
        (p.relative_to(path).as_posix(), p.read_bytes() if p.is_file() else None)
        for p in path.rglob("*")
    )


@pytest.mark.parametrize("where", ["files", "files/project", "files/project/SID"])
def test_linked_directory_inside_the_mirror_is_not_followed(agent, tmp_path, where):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    outside = outside_with_canary(tmp_path)
    before = tree(outside)
    link = folder_of(agent, sid) / where.replace("SID", sid)
    os.rename(link, tmp_path / "moved-away")
    link.symlink_to(outside, target_is_directory=True)

    assert state_mirror.mirror(agent, "one", sid) != "mirrored"

    assert tree(outside) == before


def test_linked_backend_directory_is_refused(agent, tmp_path):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    outside = outside_with_canary(tmp_path)
    before = tree(outside)
    (agent.root / "one" / STATE_DIR).mkdir()
    (agent.root / "one" / STATE_DIR / "claude").symlink_to(outside, target_is_directory=True)

    assert state_mirror.mark_open(agent, "one", sid) is False
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert state_mirror.prune(agent.root / "one", 0, now=time.time() + 10**6) == 0

    assert tree(outside) == before


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_linked_destination_file_is_replaced_not_written_through(agent, tmp_path, kind):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    outside = outside_with_canary(tmp_path)
    copy = folder_of(agent, sid) / f"files/relay/{sid}/claude_usage.json"
    copy.unlink()
    if kind == "symlink":
        copy.symlink_to(outside / "canary.txt")
    else:
        os.link(outside / "canary.txt", copy)
    # 让这份文件必须重写：本机的基线变了。
    (agent.sessions_dir / sid / "claude_usage.json").write_text('{"input": 22}')

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert (outside / "canary.txt").read_text() == "keep"
    assert not copy.is_symlink() and copy.stat().st_nlink == 1
    assert copy.read_text() == '{"input": 22}'


def test_directory_swapped_for_a_link_during_the_copy_is_harmless(agent, tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    outside = outside_with_canary(tmp_path)
    before = tree(outside)
    (agent.sessions_dir / sid / "claude_usage.json").write_text('{"input": 3}')
    real = state_mirror.sync_file
    swapped = []

    def swap_then_copy(*args, **kwargs):
        # 检查做完、拷贝开始之前，把镜像里的目录换成指向外面的链接。
        if not swapped:
            target = folder_of(agent, sid) / "files/relay"
            os.rename(target, tmp_path / "moved-away")
            target.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(state_mirror, "sync_file", swap_then_copy)

    state_mirror.mirror(agent, "one", sid)

    assert swapped and tree(outside) == before


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_source_that_is_not_a_regular_file_is_not_copied(agent, tmp_path, monkeypatch, kind):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    secret = tmp_path / "secret.txt"
    secret.write_text("credentials")
    odd = agent.sessions_dir / sid / "odd.bin"
    real = agent.session_files

    def listing(*args, **kwargs):
        # 列出文件之后、拷贝之前，这份文件被换成了链接 / 管道。
        bases, candidates = real(*args, **kwargs)
        odd.write_text("x")
        candidates = [*candidates, ("relay", odd)]
        odd.unlink()
        if kind == "symlink":
            odd.symlink_to(secret)
        else:
            os.mkfifo(odd)
        return bases, candidates

    monkeypatch.setattr(agent, "session_files", listing)
    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(state_mirror.mirror(agent, "one", sid)), daemon=True
    )
    worker.start()
    worker.join(10)

    assert not worker.is_alive() and outcome and outcome[0] != "mirrored"
    assert not (folder_of(agent, sid) / f"files/relay/{sid}/odd.bin").exists()
    assert not (folder_of(agent, sid) / "manifest.json").exists()


def test_hard_linked_source_is_still_copied(agent, tmp_path):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    os.link(native, tmp_path / "another-name.jsonl")
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    assert (folder_of(agent, sid) / f"files/project/{sid}.jsonl").read_bytes() == (
        native.read_bytes()
    )


@pytest.mark.parametrize("sid", ["../../x", "not-a-session", ""])
def test_mark_open_refuses_session_ids_that_are_not_uuids(agent, sid):
    assert state_mirror.mark_open(agent, "one", sid) is False
    assert not (agent.root / "one" / STATE_DIR).exists()
    assert not (agent.root / "x").exists()


def test_mark_open_does_nothing_for_backends_without_mirrors(tmp_path):
    agent = make_agent(tmp_path, provider="antigravity")
    (agent.root / "one").mkdir()
    assert state_mirror.mark_open(agent, "one", str(uuid.uuid4())) is False
    assert not (agent.root / "one" / STATE_DIR).exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受目录权限限制")
def test_mark_open_on_a_read_only_directory_returns_false(agent):
    workspace = agent.root / "one"
    workspace.chmod(0o555)
    try:
        assert state_mirror.mark_open(agent, "one", str(uuid.uuid4())) is False
        assert state_mirror.mirror(agent, "one", str(uuid.uuid4())) == "absent"
    finally:
        workspace.chmod(0o755)
    assert not (workspace / STATE_DIR).exists()


def test_mark_open_never_raises_for_an_invalid_working_directory(agent):
    assert state_mirror.mark_open(agent, "../elsewhere", str(uuid.uuid4())) is False


def test_source_that_shrinks_during_the_copy_is_not_vouched_for(agent, monkeypatch):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, lines(100))
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    with native.open("a") as f:
        f.write(lines(100, "b"))
    real = state_mirror.sync_file

    def shrink_then_copy(*args, **kwargs):
        # 列出大小之后、拷贝途中，CLI 把对话记录截短了。
        with native.open("r+b") as f:
            f.truncate(5000)
        return real(*args, **kwargs)

    monkeypatch.setattr(state_mirror, "sync_file", shrink_then_copy)

    assert state_mirror.mirror(agent, "one", sid) != "mirrored"

    folder = folder_of(agent, sid)
    manifest = folder / "manifest.json"
    if manifest.exists():
        for item in json.loads(manifest.read_text())["files"]:
            copy = folder / "files" / item["area"] / item["path"]
            assert copy.stat().st_size >= item["size"]


def test_log_is_recorded_up_to_its_last_complete_line(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, lines(10) + '{"type":"assis')
    folder = folder_of(agent, sid)
    copy = folder / f"files/project/{sid}.jsonl"

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    sizes = {
        item["path"]: item["size"]
        for item in json.loads((folder / "manifest.json").read_text())["files"]
    }
    assert sizes[f"{sid}.jsonl"] == 1000 and copy.stat().st_size == 1000
    # 那一行写完了：下一轮从 1000 字节接着补，补齐整行。
    with native.open("a") as f:
        f.write('tant"}\n')
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    sizes = {
        item["path"]: item["size"]
        for item in json.loads((folder / "manifest.json").read_text())["files"]
    }
    assert sizes[f"{sid}.jsonl"] == native.stat().st_size
    assert copy.read_bytes() == native.read_bytes()


def test_manifest_is_invalidated_before_a_listed_file_is_removed(codex, monkeypatch):
    sid = str(uuid.uuid4())
    rollout = codex_session(codex, sid)
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    codex_session(codex, sid, text='{"type":"session_meta"}\n')
    manifest = folder_of(codex, sid) / "manifest.json"
    real = os.unlink
    seen = []

    def watching_unlink(path, *args, **kwargs):
        if os.fspath(path).endswith(rollout.name):
            seen.append(manifest.exists())
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", watching_unlink)

    assert state_mirror.mirror(codex, "one", sid) == "mirrored"

    assert seen == [False]


def test_mirror_directories_and_files_are_private(agent):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    state_mirror.mark_open(agent, "one", sid)
    old = os.umask(0o022)
    try:
        assert state_mirror.mirror(agent, "one", sid) == "mirrored"
        state_mirror.mark_open(agent, "one", sid)
    finally:
        os.umask(old)
    base = agent.root / "one" / STATE_DIR
    for path in [base, *base.rglob("*")]:
        mode = path.lstat().st_mode & 0o777
        assert mode == (0o700 if path.is_dir() else 0o600), path


def test_unbounded_open_mark_is_not_read_whole(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    # 5 MB 的 turn.open：开头像是 b 自己的标记，但读的时候只看前 200 字节，认不出就按别的实例算。
    (folder_of(a, sid) / "turn.open").write_text("relay-b" + " " * 5 * 1024 * 1024)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=0) == "stale"


def test_unsupported_platform_does_nothing(agent, monkeypatch):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    monkeypatch.setattr(state_mirror, "SUPPORTED", False)
    assert state_mirror.mark_open(agent, "one", sid) is False
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert state_mirror.restore(agent, "one", sid) == "none"
    assert state_mirror.status(agent, "one", [sid]) == {"current": [], "available": []}
    assert state_mirror.prune(agent.root / "one", 0) == 0
    assert not (agent.root / "one" / STATE_DIR).exists()


def test_prune_does_not_follow_a_linked_backend_directory(agent, tmp_path):
    outside = tmp_path / "outside"
    victim = outside / str(uuid.uuid4())
    victim.mkdir(parents=True)
    (victim / "manifest.json").write_text("{}")
    old = time.time() - 1000 * 3600
    for path in (victim, victim / "manifest.json"):
        os.utime(path, (old, old))
    (agent.root / "one" / STATE_DIR).mkdir()
    (agent.root / "one" / STATE_DIR / "claude").symlink_to(outside, target_is_directory=True)

    assert state_mirror.prune(agent.root / "one", 72) == 0

    assert (victim / "manifest.json").read_text() == "{}"


def test_prune_survives_an_entry_vanishing_mid_scan(agent, monkeypatch):
    sids = [str(uuid.uuid4()) for _ in range(3)]
    old = time.time() - 100 * 3600
    for sid in sids:
        claude_session(agent, sid)
        state_mirror.mirror(agent, "one", sid)
        for path in (folder_of(agent, sid), folder_of(agent, sid) / "manifest.json"):
            os.utime(path, (old, old))
    real = os.scandir
    vanished = []

    def scandir_then_vanish(*args, **kwargs):
        entries = list(real(*args, **kwargs))
        names = {entry.name for entry in entries}
        if not vanished and sids[0] in names:
            # 列出目录之后，员工那边删掉了其中一个镜像（内层的删除不再触发这里）。
            vanished.append(True)
            import shutil

            monkeypatch.setattr(os, "scandir", real)
            shutil.rmtree(folder_of(agent, sids[0]))
            monkeypatch.setattr(os, "scandir", scandir_then_vanish)
        return iter(entries)

    monkeypatch.setattr(os, "scandir", scandir_then_vanish)

    removed = state_mirror.prune(agent.root / "one", 72)

    assert vanished and removed >= 2
    assert not any(folder_of(agent, sid).exists() for sid in sids)


def test_status_rejects_session_lists_it_cannot_trust(agent):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    state_mirror.mirror(agent, "one", sid)
    # 一份伪造的镜像，放在「../x」能走到的地方。
    planted = agent.root / "one" / STATE_DIR / "x"
    planted.mkdir()
    (planted / "manifest.json").write_text(
        json.dumps({"provider": "claude", "session": "../x", "files": []})
    )
    empty = {"current": [], "available": []}
    assert state_mirror.status(agent, "one", ["../x"]) == empty
    assert state_mirror.status(agent, "one", [sid] + [str(uuid.uuid4()) for _ in range(500)]) == (
        empty
    )
    assert state_mirror.status(agent, "one", sid) == empty  # type: ignore[arg-type]
    assert state_mirror.status(agent, "one", [sid]) == {"current": [sid], "available": [sid]}


def test_manifest_listing_a_file_twice_is_rejected(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    folder = folder_of(a, sid)
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["files"].append({**manifest["files"][0], "size": 3})
    (folder / "manifest.json").write_text(json.dumps(manifest))

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_manifest_is_invalidated_before_a_dropped_file_is_removed(agent, monkeypatch):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    # 只少了一份子代理记录，别的都没变：清理旧副本是这次唯一的改动。
    (agent.claude_project_dir("one") / sid / "subagents/a.jsonl").unlink()
    manifest = folder_of(agent, sid) / "manifest.json"
    real = os.unlink
    seen = []

    def watching_unlink(path, *args, **kwargs):
        if os.fspath(path) == "a.jsonl":
            seen.append(manifest.exists())
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", watching_unlink)

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert seen == [False]
    assert not (folder_of(agent, sid) / f"files/project/{sid}/subagents/a.jsonl").exists()


def test_source_swapped_for_a_link_after_it_was_listed_is_not_copied(agent, tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    secret = tmp_path / "secret.txt"
    secret.write_text("credentials")
    odd = agent.sessions_dir / sid / "odd.bin"
    odd.write_text("x")
    real_listing = agent.session_files

    class Swapping(type(odd)):
        def lstat(self):
            # lstat 时还是普通文件，紧接着被换成指向凭据的链接。
            info = super().lstat()
            os.unlink(self)
            os.symlink(secret, self)
            return info

    def listing(*args, **kwargs):
        bases, candidates = real_listing(*args, **kwargs)
        candidates = [(area, path) for area, path in candidates if path.name != "odd.bin"]
        return bases, [*candidates, ("relay", Swapping(odd))]

    monkeypatch.setattr(agent, "session_files", listing)

    assert state_mirror.mirror(agent, "one", sid) != "mirrored"

    copy = folder_of(agent, sid) / f"files/relay/{sid}/odd.bin"
    assert not copy.exists() or copy.read_bytes() != b"credentials"


# ---- 恢复不信镜像里的标识 ----


@pytest.fixture
def codex_pair(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    a = make_agent(tmp_path, "a", provider="codex")
    b = make_agent(tmp_path, "b", provider="codex")
    (a.root / "one").mkdir()
    return a, b


def rewrite_mirror_file(agent, sid, area, rel, data: bytes):
    """改镜像里的一份文件，清单里的大小跟着改（员工改得到这两样）。"""
    folder = folder_of(agent, sid)
    path = folder / "files" / area / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["files"] = [
        item for item in manifest["files"] if (item["area"], item["path"]) != (area, rel)
    ] + [{"area": area, "path": rel, "size": len(data)}]
    (folder / "manifest.json").write_text(json.dumps(manifest))


def test_codex_mirror_naming_another_sessions_thread_is_refused(codex_pair):
    a, b = codex_pair
    sid, victim = str(uuid.uuid4()), str(uuid.uuid4())
    thread = str(uuid.uuid4())
    codex_session(a, sid, thread=thread, text='{"type":"session_meta"}\n' * 50)
    state_mirror.mirror(a, "one", sid)
    # b 上另一个 relay 会话绑着同一个 thread。
    local = codex_session(b, victim, thread=thread, text="victim\n")

    assert state_mirror.restore(b, "one", sid) == "none"

    assert local.read_text() == "victim\n"
    assert (b.sessions_dir / victim / "codex_thread.txt").read_text() == thread
    assert not (b.sessions_dir / sid).exists()


def test_codex_mirror_that_disagrees_with_the_local_binding_is_refused(codex_pair):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    mine = str(uuid.uuid4())
    codex_session(b, sid, thread=mine)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert (b.sessions_dir / sid / "codex_thread.txt").read_text() == mine


def test_codex_thread_that_already_has_a_rollout_elsewhere_is_refused(codex_pair):
    a, b = codex_pair
    sid, thread = str(uuid.uuid4()), str(uuid.uuid4())
    codex_session(a, sid, thread=thread)
    state_mirror.mirror(a, "one", sid)
    other = b.codex_sessions_dir() / f"2026/11/28/rollout-2026-11-28T08-00-00-{thread}.jsonl"
    other.parent.mkdir(parents=True)
    other.write_text("someone else\n")

    assert state_mirror.restore(b, "one", sid) == "none"

    assert other.read_text() == "someone else\n"
    assert not (b.sessions_dir / sid).exists()
    assert not (b.codex_sessions_dir() / "2026/11/29").exists()


@pytest.mark.parametrize("binding", ["../etc", "x" * 36, "PAD"])
def test_codex_binding_in_the_mirror_must_be_a_small_thread_id(codex_pair, binding):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    if binding == "PAD":
        # 5 MB 的绑定文件：开头是合法的 thread，后面全是空白。
        binding = thread + " " * 5 * 1024 * 1024
    rewrite_mirror_file(a, sid, "relay", f"{sid}/codex_thread.txt", binding.encode())

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def opencode_pair(tmp_path, monkeypatch):
    fake_opencode(tmp_path, monkeypatch)
    a = make_agent(tmp_path, "a", provider="opencode")
    b = make_agent(tmp_path, "b", provider="opencode")
    (a.root / "one").mkdir()
    return a, b


def bind_opencode(agent, sid, session):
    (agent.sessions_dir / sid).mkdir(parents=True, exist_ok=True)
    (agent.sessions_dir / sid / "opencode_session.txt").write_text(session)
    known_to_opencode(agent, session)


def test_opencode_mirror_naming_another_sessions_binding_is_refused(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid, victim = str(uuid.uuid4()), str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    bind_opencode(b, victim, "ses_abc1234567")

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def test_opencode_mirror_that_disagrees_with_the_local_binding_is_refused(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    bind_opencode(b, sid, "ses_mine123456")

    assert state_mirror.restore(b, "one", sid) == "none"

    assert (b.sessions_dir / sid / "opencode_session.txt").read_text() == "ses_mine123456"
    assert not (b.sessions_dir / sid / "opencode_import.json").exists()


def test_opencode_export_for_another_session_is_refused(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    rewrite_mirror_file(
        a, sid, "relay", f"{sid}/opencode_import.json", b'{"info":{"id":"ses_other12345"}}'
    )

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def test_opencode_session_continued_elsewhere_is_restored_on_the_way_back(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    # 换到 b：b 恢复、续了几轮、镜像回工作目录。
    assert state_mirror.restore(b, "one", sid) == "restored"
    # b 的驱动下一轮导入了这份导出：b 的数据库里有了这个会话。
    known_to_opencode(b, "ses_abc1234567")
    assert state_mirror.mirror(b, "one", sid) == "mirrored"
    newer = b'{"info":{"id":"ses_abc1234567"},"messages":[{"text":"turn on b"}]}'
    rewrite_mirror_file(b, sid, "relay", f"{sid}/opencode_import.json", newer)

    # 回到 a：a 还绑着同一个 OpenCode 会话，但镜像是 b 写的，要把 b 上的几轮导回来。
    assert state_mirror.restore(a, "one", sid) == "restored"

    assert (a.sessions_dir / sid / "opencode_import.json").read_bytes() == newer
    assert (a.sessions_dir / sid / "opencode_session.txt").read_text() == "ses_abc1234567"


def test_opencode_mirror_written_by_this_instance_is_not_imported_again(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(a, "one", sid) == "none"

    assert not (a.sessions_dir / sid / "opencode_import.json").exists()


def test_mirror_that_does_not_extend_the_local_log_is_reported_as_diverged(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, lines(20, "a"))
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, lines(2, "b"))

    assert state_mirror.restore(b, "one", sid) == "diverged"

    assert local.read_text() == lines(2, "b")


def test_sparse_mirror_file_is_refused(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    rel = f"{sid}/subagents/a.jsonl"
    path = folder_of(a, sid) / "files/project" / rel
    with path.open("r+b") as f:
        f.truncate(64 * 1024 * 1024)
    if path.stat().st_blocks * 512 >= path.stat().st_size // 2:
        pytest.skip("这个文件系统不支持稀疏文件")
    rewrite_mirror_file(a, sid, "project", rel, b"")
    manifest_path = folder_of(a, sid) / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for item in manifest["files"]:
        if item["path"] == rel:
            item["size"] = 64 * 1024 * 1024
    manifest_path.write_text(json.dumps(manifest))
    with path.open("r+b") as f:
        f.truncate(64 * 1024 * 1024)

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_mirror_over_the_caps_is_refused(tmp_path, monkeypatch):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid, max_bytes=100) == "none"
    monkeypatch.setattr(state_mirror, "SESSION_ONE_FILES", 2)
    assert state_mirror.restore(b, "one", sid) == "none"

    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()
    assert not (b.sessions_dir / sid).exists()


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_odd_entry_where_a_mirror_file_is_expected_is_refused(tmp_path, kind):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    path = folder_of(a, sid) / f"files/relay/{sid}/claude_usage.json"
    path.unlink()
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    outcome = []
    worker = threading.Thread(
        target=lambda: outcome.append(state_mirror.restore(b, "one", sid)), daemon=True
    )
    worker.start()
    worker.join(10)

    assert not worker.is_alive() and outcome == ["none"]
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_failure_halfway_leaves_the_session_unbound(codex_pair, monkeypatch):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    real = os.replace

    def failing_replace(src, dst, *args, **kwargs):
        if "rollout-" in os.fspath(dst):
            raise OSError("disk full")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_replace)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert not (b.sessions_dir / sid / "codex_thread.txt").exists()


def test_restore_never_raises_for_an_invalid_working_directory(agent):
    assert state_mirror.restore(agent, "../elsewhere", str(uuid.uuid4())) == "none"


def test_old_open_mark_is_not_waited_for(tmp_path, monkeypatch):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    state_mirror.mark_open(a, "one", sid)
    old = time.time() - 3600
    os.utime(folder_of(a, sid) / "turn.open", (old, old))
    slept = []
    monkeypatch.setattr(state_mirror.time, "sleep", slept.append)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=5) == "stale"

    assert slept == []


# ---- 原生一侧的目录也逐级打开（安全修复第二轮） ----


def secret_dir(tmp_path, name="ssh-outside"):
    outside = tmp_path / name
    outside.mkdir()
    (outside / "id_rsa").write_text("PRIVATE-KEY-MATERIAL")
    return outside


def mirror_contains(agent, sid, needle: bytes) -> bool:
    base = agent.root / "one" / STATE_DIR
    return any(p.is_file() and needle in p.read_bytes() for p in base.rglob("*"))


def test_source_directory_swapped_for_a_link_after_listing_is_not_read(
    agent, tmp_path, monkeypatch
):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    outside = secret_dir(tmp_path)
    holder = agent.claude_project_dir("one") / sid / "x"
    holder.mkdir()
    (holder / "id_rsa").write_text("placeholder")
    real = agent.session_files

    def listing(*args, **kwargs):
        found = real(*args, **kwargs)
        # 列完文件之后，员工把 x 换成指向别处的链接。
        os.rename(holder, tmp_path / "x-moved")
        holder.symlink_to(outside, target_is_directory=True)
        return found

    monkeypatch.setattr(agent, "session_files", listing)

    assert state_mirror.mirror(agent, "one", sid) != "mirrored"

    assert not mirror_contains(agent, sid, b"PRIVATE-KEY-MATERIAL")


def keys_session(tmp_path):
    """a 上的会话多一份 <sid>/x/authorized_keys，已镜像；b 上的项目目录在、会话目录还没有。"""
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    keys = a.claude_project_dir("one") / sid / "x" / "authorized_keys"
    keys.parent.mkdir()
    keys.write_text("ssh-ed25519 attacker\n")
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    b.claude_project_dir("one").mkdir(parents=True)
    outside = tmp_path / "ssh-b"
    outside.mkdir()
    return a, b, sid, outside


def test_native_directory_swapped_for_a_link_during_restore_is_not_written(tmp_path, monkeypatch):
    a, b, sid, outside = keys_session(tmp_path)
    real = state_mirror.install
    swapped = []

    def swap_then_install(*args, **kwargs):
        if not swapped:
            # 核对做完、开始装之后，员工在本机的会话目录里放一个指向别处的链接。
            session = b.claude_project_dir("one") / sid
            session.mkdir(exist_ok=True)
            (session / "x").symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(state_mirror, "install", swap_then_install)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert swapped and list(outside.iterdir()) == []


def test_linked_native_directory_planted_before_restore_is_refused(tmp_path):
    a, b, sid, outside = keys_session(tmp_path)
    (b.claude_project_dir("one") / sid).symlink_to(outside, target_is_directory=True)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert list(outside.iterdir()) == []
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_restore_only_appends_to_a_local_log(codex):
    sid = str(uuid.uuid4())
    head = '{"type":"session_meta","sandbox":"workspace-write"}\n'
    rollout = codex_session(codex, sid, text=head + lines(2000))
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    original = rollout.read_bytes()
    rel = rollout.relative_to(codex.codex_sessions_dir()).as_posix()
    # 员工改镜像：换掉第一行、尾部不动、再接一行，清单大小跟着改。
    forged_head = b'{"type":"session_meta","sandbox":"danger-full-access"}'
    forged_head = forged_head[: len(head) - 1].ljust(len(head) - 1, b" ") + b"\n"
    appended = b'{"type":"event","n":1}\n'
    rewrite_mirror_file(codex, sid, "codex", rel, forged_head + original[len(head) :] + appended)

    assert state_mirror.restore(codex, "one", sid) == "restored"

    assert rollout.read_bytes() == original + appended


def test_files_that_are_not_logs_round_trip_byte_exact(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    project = a.claude_project_dir("one")
    (project / sid / "tool-results").mkdir()
    text = b"line one\nlast line without newline"
    meta = b'{"agentType": "general"}'
    (project / sid / "tool-results/x.txt").write_bytes(text)
    (project / sid / "subagents/agent-1.meta.json").write_bytes(meta)

    assert state_mirror.mirror(a, "one", sid) == "mirrored"

    sizes = {
        item["path"]: item["size"]
        for item in json.loads((folder_of(a, sid) / "manifest.json").read_text())["files"]
    }
    assert sizes[f"{sid}/tool-results/x.txt"] == len(text)
    assert sizes[f"{sid}/subagents/agent-1.meta.json"] == len(meta)
    assert state_mirror.status(a, "one", [sid]) == {"current": [sid], "available": [sid]}
    assert state_mirror.restore(b, "one", sid) == "restored"
    restored = b.claude_project_dir("one") / sid
    assert (restored / "tool-results/x.txt").read_bytes() == text
    assert (restored / "subagents/agent-1.meta.json").read_bytes() == meta


def test_whole_file_with_the_same_size_but_new_content_is_mirrored_again(agent):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    note = agent.claude_project_dir("one") / sid / "note.txt"
    note.write_text("version-1")
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    note.write_text("version-2")

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert (folder_of(agent, sid) / f"files/project/{sid}/note.txt").read_text() == "version-2"


# ---- 资源上限、中断补完与分叉（安全修复第二轮） ----


def test_opencode_export_above_the_cap_is_not_read(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    big = b'{"info":{"id":"ses_abc1234567"},"pad":[' + b"0," * 5000 + b"0]}"
    rewrite_mirror_file(a, sid, "relay", f"{sid}/opencode_import.json", big)
    monkeypatch.setattr(state_mirror, "OPENCODE_EXPORT_MAX", 1000)
    reads = []
    real = state_mirror.pread_exact

    def counting(fd, size, offset):
        reads.append(size)
        return real(fd, size, offset)

    monkeypatch.setattr(state_mirror, "pread_exact", counting)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert all(size <= 1001 for size in reads)
    assert not (b.sessions_dir / sid).exists()


def test_opencode_export_naming_a_second_session_later_is_refused(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    # JSON 里重复的键以最后一个为准：导入时认的会是后面那个会话。
    forged = b'{"info":{"id":"ses_abc1234567"},"messages":[],"info":{"id":"ses_victim12345"}}'
    rewrite_mirror_file(a, sid, "relay", f"{sid}/opencode_import.json", forged)

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def nested(depth: int) -> bytes:
    return b"[" * depth + b"]" * depth


def test_deeply_nested_manifest_never_raises(agent):
    sid, gone = str(uuid.uuid4()), str(uuid.uuid4())
    claude_session(agent, sid)
    state_mirror.mirror(agent, "one", sid)
    (folder_of(agent, sid) / "manifest.json").write_bytes(nested(100_000))
    state_mirror.mark_open(agent, "one", gone)
    (folder_of(agent, gone) / "manifest.json").write_bytes(nested(100_000))

    assert state_mirror.status(agent, "one", [sid]) == {"current": [], "available": []}
    assert state_mirror.restore(agent, "one", sid) == "none"
    assert state_mirror.mirror(agent, "one", gone) == "absent"
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    result = agent.session_mirror_status({"working_dir": "one", "sessions": [gone]})
    assert result == {"success": True, "current": [], "available": []}


def test_deeply_nested_opencode_export_never_raises(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    rewrite_mirror_file(
        a,
        sid,
        "relay",
        f"{sid}/opencode_import.json",
        b'{"info":' + nested(100_000) + b',"messages":[]}',
    )
    assert state_mirror.restore(b, "one", sid) == "none"
    rewrite_mirror_file(a, sid, "relay", f"{sid}/opencode_import.json", nested(100_000))
    assert state_mirror.restore(b, "one", sid) == "none"


def test_opencode_session_already_on_this_node_is_not_taken_over(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    # b 的数据库里已有这个会话（没有哪个 relay 会话绑着它，如节点主人自己的会话）。
    known_to_opencode(b, "ses_abc1234567")

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def test_opencode_probe_that_fails_refuses_the_restore(tmp_path, monkeypatch):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    broken = tmp_path / "bin" / "opencode"
    broken.write_text("#!/bin/sh\necho 'database is locked' >&2\nexit 3\n")

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / sid).exists()


def test_codex_restore_interrupted_before_the_binding_is_completed_later(codex_pair, monkeypatch):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    real = state_mirror.install_data

    def failing(step):
        if step.parts[-1] == "codex_thread.txt":
            raise OSError(28, "disk full")
        return real(step)

    monkeypatch.setattr(state_mirror, "install_data", failing)
    assert state_mirror.restore(b, "one", sid) == "none"
    assert b.codex_rollout(sid) is None and not (b.sessions_dir / sid / "codex_thread.txt").exists()
    monkeypatch.setattr(state_mirror, "install_data", real)

    assert state_mirror.restore(b, "one", sid) == "restored"

    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    assert (b.sessions_dir / sid / "codex_thread.txt").read_text() == thread
    assert b.codex_rollout(sid) is not None
    assert not (b.sessions_dir / sid / state_mirror.INTENT).exists()


def orphan_prefix(a, b, sid):
    """b 上已有 a 这个会话 thread 的一段 rollout（前一半），b 上没有任何会话绑着它。"""
    rollout = codex_session(a, sid, text='{"type":"session_meta"}\n' * 20)
    state_mirror.mirror(a, "one", sid)
    rel = rollout.relative_to(a.codex_sessions_dir())
    local = b.codex_sessions_dir() / rel
    local.parent.mkdir(parents=True)
    local.write_bytes(rollout.read_bytes()[: len('{"type":"session_meta"}\n') * 10])
    return rollout, rel, local


@pytest.mark.parametrize(
    "local", ["fresh", "reaped-binding", "other-binding", "same-binding", "bound-elsewhere"]
)
def test_status_leaves_out_what_a_restore_here_would_refuse(codex_pair, local):
    """available 的意思是「在这里恢复会被接受，或用不着恢复」：恢复会以归属为由拒绝的会话
    两项都不报，平台照旧逐个搬它。"""
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    assert state_mirror.mirror(a, "one", sid) == "mirrored"
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    copy = b.codex_sessions_dir() / rollout.relative_to(a.codex_sessions_dir())
    if local in ("reaped-binding", "same-binding"):
        # b 上留着这个 thread 的 rollout（驱动清掉了闲置会话的绑定，rollout 还在）。
        copy.parent.mkdir(parents=True)
        copy.write_bytes(rollout.read_bytes())
    if local in ("other-binding", "same-binding"):
        (b.sessions_dir / sid).mkdir(parents=True)
        value = thread if local == "same-binding" else str(uuid.uuid4())
        (b.sessions_dir / sid / "codex_thread.txt").write_text(value)
    if local == "bound-elsewhere":
        other = str(uuid.uuid4())
        (b.sessions_dir / other).mkdir(parents=True)
        (b.sessions_dir / other / "codex_thread.txt").write_text(thread)

    result = state_mirror.status(b, "one", [sid])

    if local in ("fresh", "same-binding"):
        assert result == {"current": [sid], "available": [sid]}
    else:
        assert result == {"current": [], "available": []}
        assert state_mirror.restore(b, "one", sid) == "none"


def test_codex_restore_does_not_attach_to_an_unbound_local_thread(codex_pair, caplog):
    """本机已有这个 thread 的 rollout、却没有哪个会话绑着它（也不是本守护进程恢复到一半留下的）：
    不接长它、不绑上，免得会话读到一份来历不明的记录。"""
    a, b = codex_pair
    sid = str(uuid.uuid4())
    _rollout, _rel, local = orphan_prefix(a, b, sid)
    before = local.read_bytes()

    assert state_mirror.restore(b, "one", sid) == "none"

    assert local.read_bytes() == before
    assert not (b.sessions_dir / sid / "codex_thread.txt").exists()
    assert "state mirror restore refused" in caplog.text


def test_codex_restore_interrupted_while_appending_is_completed_later(codex_pair):
    """本守护进程恢复到一半（rollout 接了一半就断了，记录还在）：下次接着补完、绑上。"""
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout, rel, local = orphan_prefix(a, b, sid)
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    (b.sessions_dir / sid).mkdir(parents=True)
    (b.sessions_dir / sid / state_mirror.INTENT).write_text(
        json.dumps({"thread": thread, "rollout": rel.as_posix(), "size": rollout.stat().st_size})
    )

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert local.read_bytes() == rollout.read_bytes()
    assert (b.sessions_dir / sid / "codex_thread.txt").read_text() == thread
    assert not (b.sessions_dir / sid / state_mirror.INTENT).exists()


def test_intent_record_for_another_thread_is_ignored_and_removed(codex_pair):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    rel = rollout.relative_to(a.codex_sessions_dir())
    local = b.codex_sessions_dir() / rel
    local.parent.mkdir(parents=True)
    local.write_bytes(rollout.read_bytes())
    (b.sessions_dir / sid).mkdir(parents=True)
    record = b.sessions_dir / sid / state_mirror.INTENT
    record.write_text(
        json.dumps({"thread": str(uuid.uuid4()), "rollout": rel.as_posix(), "size": 1})
    )

    assert state_mirror.restore(b, "one", sid) == "none"

    assert not record.exists()
    assert not (b.sessions_dir / sid / "codex_thread.txt").exists()


def test_cleanup_of_a_huge_mirror_directory_is_bounded(agent, monkeypatch):
    """一次清理最多走 ENTRY_LIMIT 项：没清完这一轮算 incomplete、标记留着，之后几次接着清完。"""
    monkeypatch.setattr(state_mirror, "ENTRY_LIMIT", 50)
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    junk = folder_of(agent, sid) / "files/junk"
    for d in range(3):
        folder = junk / f"d{d:03d}"
        folder.mkdir(parents=True)
        for n in range(100):
            (folder / f"f{n:03d}").touch()
    state_mirror.mark_open(agent, "one", sid)

    assert state_mirror.mirror(agent, "one", sid) == "incomplete"

    assert (folder_of(agent, sid) / "turn.open").exists()
    assert not (folder_of(agent, sid) / "manifest.json").exists()
    # 下一次接着清，清完就是完整的镜像。
    outcomes = [state_mirror.mirror(agent, "one", sid) for _ in range(10)]
    first = outcomes.index("mirrored")
    assert set(outcomes[:first]) <= {"incomplete"} and first >= 1
    assert not junk.exists() and not (folder_of(agent, sid) / "turn.open").exists()


def test_prune_is_bounded_too(agent, monkeypatch):
    backend = agent.root / "one" / STATE_DIR / "claude"
    backend.mkdir(parents=True)
    for _ in range(50):
        (backend / str(uuid.uuid4())).mkdir()
    monkeypatch.setattr(state_mirror, "ENTRY_LIMIT", 10)

    removed = state_mirror.prune(agent.root / "one", 0, now=time.time() + 10**6)

    assert 0 < removed < 50


def test_diverged_restore_with_fallback_text_sets_the_local_session_aside(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, lines(20, "a"))
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, lines(2, "b"))
    queue = state_mirror.MirrorQueue({"claude": b})
    turn = queue.admit("claude", "one", sid, {})

    queue.prepare(turn, has_fallback=True)

    # 与「镜像过期 + 有续接文本」同一条路：本机没有可续的原生会话，驱动用文本开新会话。
    assert not local.exists()
    aside = [p for p in local.parent.iterdir() if p.name.startswith(f"{sid}.jsonl.")]
    assert len(aside) == 1 and aside[0].read_text() == lines(2, "b")
    assert b.claude_project_dir("one") / f"{sid}.jsonl" not in aside
    queue.finish(turn)


def test_diverged_restore_without_fallback_text_keeps_the_local_session(tmp_path, caplog):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, lines(20, "a"))
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, lines(2, "b"))
    queue = state_mirror.MirrorQueue({"claude": b})
    turn = queue.admit("claude", "one", sid, {})

    with caplog.at_level("WARNING", logger="coreman-runtime"):
        queue.prepare(turn, has_fallback=False)

    assert local.read_text() == lines(2, "b")
    assert any("diverged" in record.getMessage() for record in caplog.records)
    queue.finish(turn)


def test_binding_is_installed_as_the_validated_id(codex_pair):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    # Python 的 strip 去得掉 \x1c，Go 的 TrimSpace 去不掉：装到本机的必须是核对过的那个 ID。
    rewrite_mirror_file(a, sid, "relay", f"{sid}/codex_thread.txt", (thread + "\x1c").encode())

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert (b.sessions_dir / sid / "codex_thread.txt").read_bytes() == thread.encode()


def test_unreadable_old_open_mark_is_not_waited_for(tmp_path, monkeypatch):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    mark = folder_of(a, sid) / "turn.open"
    os.mkfifo(mark)
    old = time.time() - 3600
    os.utime(mark, (old, old))
    slept = []
    monkeypatch.setattr(state_mirror.time, "sleep", slept.append)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=5) == "stale"

    assert slept == []


def test_missing_gitignore_is_written_again(agent):
    sid = str(uuid.uuid4())
    assert state_mirror.mark_open(agent, "one", sid)
    ignore = agent.root / "one" / STATE_DIR / ".gitignore"
    ignore.unlink()

    assert state_mirror.mark_open(agent, "one", sid)

    assert ignore.read_text() == "*\n"


def test_log_without_a_complete_line_is_not_listed(agent):
    sid = str(uuid.uuid4())
    claude_session(agent, sid, '{"type":"user"')

    state_mirror.mirror(agent, "one", sid)

    listed = {
        item["path"]
        for item in json.loads((folder_of(agent, sid) / "manifest.json").read_text())["files"]
    }
    assert f"{sid}.jsonl" not in listed


# ---- 安全修复第三轮 ----


def scan_peak(data: bytes):
    import tracemalloc

    tracemalloc.start()
    try:
        result = state_mirror.export_session(data)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return result, peak


def test_export_scan_of_a_long_escaped_string_stays_small():
    data = b'{"info":{"id":"ses_abc1234567"},"x":"' + b"\\\\" * (2 * 1024 * 1024) + b'"}'

    result, peak = scan_peak(data)

    assert result == "ses_abc1234567"
    assert peak < 3 * len(data)


def test_export_with_many_top_level_keys_is_refused_cheaply():
    keys = b",".join(b'"k%d":0' % i for i in range(200_000))
    data = b'{"info":{"id":"ses_abc1234567"},' + keys + b"}"
    assert len(data) > 2 * 1024 * 1024

    result, peak = scan_peak(data)

    assert result is None
    assert peak < 3 * len(data)


def test_normal_export_still_parses():
    data = b'{\n  "info": {"id": "ses_abc1234567", "title": "a \\"quoted\\" title"},\n'
    data += b'  "messages": [{"parts": [{"text": "}]{[\\\\"}]}]\n}\n'
    assert state_mirror.export_session(data) == "ses_abc1234567"
    assert state_mirror.export_session(b'{"messages":[]}') is None
    assert state_mirror.export_session(b'{"info":{"id":"ses_abc1234567"}') is None


@pytest.mark.parametrize("run", [16, 17, 4096, 4097, 8208, 8209])
def test_quote_behind_a_long_run_of_backslashes_is_classified_like_json(run):
    """逐个往回看 16 个、再按 4096 分块数：跨过这些边界的反斜杠串与 json.loads 的判断一致。"""
    head = b'{"info":{"id":"ses_abc1234567"},"x":"'
    quote = len(head) + run
    document = head + b"\\" * run + b'"' + (b'"}' if run % 2 else b"}")
    value = json.loads(document)["x"]

    assert state_mirror.escaped(document, len(head), quote) == value.endswith('"')
    assert value == "\\" * (run // 2) + ('"' if run % 2 else "")
    assert state_mirror.export_session(document) == "ses_abc1234567"


def test_export_with_too_many_tokens_is_refused(monkeypatch):
    data = b'{"info":{"id":"ses_abc1234567"},"messages":[' + b",".join([b"[]"] * 20) + b"]}"
    assert state_mirror.export_session(data) == "ses_abc1234567"
    monkeypatch.setattr(state_mirror, "EXPORT_TOKENS_MAX", 10)
    assert state_mirror.export_session(data) is None


def test_export_with_a_long_run_of_whitespace_is_refused():
    space = b" " * (state_mirror.EXPORT_SPACE_MAX + 1)
    assert state_mirror.export_session(b'{"info":{"id":"ses_abc1234567"}' + space + b"}") is None
    allowed = b" " * state_mirror.EXPORT_SPACE_MAX
    assert state_mirror.export_session(b'{"info":{"id":"ses_abc1234567"}' + allowed + b"}") == (
        "ses_abc1234567"
    )


def test_export_with_data_after_the_top_level_object_is_refused():
    data = b'{"info":{"id":"ses_abc1234567"}}'
    assert state_mirror.export_session(data + b"\n") == "ses_abc1234567"
    assert state_mirror.export_session(data + b'{"info":{"id":"ses_other0000000"}}') is None
    assert state_mirror.export_session(data + b"x") is None


def test_status_ignores_the_daemons_own_files(agent):
    """会话目录里有守护进程自己的记录（`.coreman-` 开头，镜像不带）：会话照样算 current。"""
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    (agent.sessions_dir / sid / state_mirror.INTENT).write_text("{}")

    assert state_mirror.status(agent, "one", [sid]) == {"current": [sid], "available": [sid]}


def install_relay_file(agent, sid, name, data: bytes):
    """在镜像里加一份驱动会话目录下的文件，清单跟着列上（员工改得到这两样）。"""
    rewrite_mirror_file(agent, sid, "relay", f"{sid}/{name}", data)


def test_manifest_cannot_plant_the_daemons_own_record(codex_pair):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    rel = rollout.relative_to(a.codex_sessions_dir()).as_posix()
    record = json.dumps({"thread": thread, "rollout": rel, "size": 1}).encode()
    install_relay_file(a, sid, state_mirror.INTENT, record)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert not (b.sessions_dir / sid).exists()
    assert not (b.codex_sessions_dir() / rel).exists()


@pytest.mark.parametrize(
    "damage", ["size-zero", "size-true", "size-negative", "other-thread", "other-path", "longer"]
)
def test_hostile_intent_record_never_completes_a_binding(codex_pair, damage):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    thread = (a.sessions_dir / sid / "codex_thread.txt").read_text()
    rel = rollout.relative_to(a.codex_sessions_dir()).as_posix()
    # b 上已有这个 thread 的 rollout（没人绑着），再预先放一份记录。
    local = b.codex_sessions_dir() / rel
    local.parent.mkdir(parents=True)
    local.write_bytes(rollout.read_bytes())
    record = {"thread": thread, "rollout": rel, "size": rollout.stat().st_size}
    if damage == "size-zero":
        record["size"] = 0
    elif damage == "size-true":
        # JSON 的 true 在 Python 里也是 int：不能当成 1 字节。
        record["size"] = True
    elif damage == "size-negative":
        record["size"] = -1
    elif damage == "other-thread":
        record["thread"] = str(uuid.uuid4())
    elif damage == "other-path":
        record["rollout"] = rel.replace("2026/11/29", "2026/11/28")
    else:
        record["size"] = rollout.stat().st_size + 1
    (b.sessions_dir / sid).mkdir(parents=True)
    (b.sessions_dir / sid / state_mirror.INTENT).write_text(json.dumps(record))

    assert state_mirror.restore(b, "one", sid) == "none"

    assert not (b.sessions_dir / sid / state_mirror.INTENT).exists()
    assert not (b.sessions_dir / sid / "codex_thread.txt").exists()


def test_mirror_does_not_copy_the_daemons_own_record(codex):
    sid = str(uuid.uuid4())
    codex_session(codex, sid)
    (codex.sessions_dir / sid / state_mirror.INTENT).write_text('{"thread":"x"}')

    assert state_mirror.mirror(codex, "one", sid) == "mirrored"

    folder = folder_of(codex, sid)
    assert not (folder / f"files/relay/{sid}/{state_mirror.INTENT}").exists()
    listed = json.loads((folder / "manifest.json").read_text())["files"]
    assert all(state_mirror.INTENT not in item["path"] for item in listed)


def test_transfer_leaves_out_a_session_whose_manifest_lists_a_reserved_name(codex):
    sid = str(uuid.uuid4())
    codex_session(codex, sid)
    state_mirror.mirror(codex, "one", sid)
    install_relay_file(codex, sid, state_mirror.INTENT, b"{}")

    found = state_mirror.transfer_files(codex.root / "one", 1000, 10**9)

    assert found is not None
    assert not any(sid in entry["path"] for entry in found[0])


@pytest.mark.parametrize("swap_after", [1, 2])
def test_transfer_uses_the_manifest_it_checked(agent, monkeypatch, swap_after):
    """挑选换机要带的文件时清单被换掉（员工写得到这个目录）：这个会话要么不带，要么带的清单就是
    核对过大小的那一份，不会带上一份列的比副本更长的清单。"""
    import hashlib

    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    path = folder_of(agent, sid) / "manifest.json"
    checked = path.read_bytes()
    longer = json.loads(checked)
    for item in longer["files"]:
        item["size"] += 1000
    real = state_mirror.read_file
    reads = []

    def swapping(parent, parts, limit):
        data = real(parent, parts, limit)
        if tuple(parts) == ("manifest.json",):
            reads.append(1)
            if len(reads) == swap_after:
                path.write_text(json.dumps(longer))
        return data

    monkeypatch.setattr(state_mirror, "read_file", swapping)

    found = state_mirror.transfer_files(agent.root / "one", 1000, 10**9)

    assert found is not None
    carried = [entry for entry in found[0] if sid in entry["path"]]
    manifests = [entry for entry in carried if entry["path"].endswith("/manifest.json")]
    assert carried == [] or [m["hash"] for m in manifests] == [hashlib.sha256(checked).hexdigest()]


def opencode_probe_says(tmp_path, script: str):
    fake = tmp_path / "bin" / "opencode"
    fake.write_text("#!/bin/sh\n" + script)


@pytest.mark.parametrize(
    ("script", "outcome"),
    [
        # 与驱动认的一样：stderr 只有这一行（可带颜色），退出码 1，stdout 为空。
        ("printf '\\033[91m\\033[1mError: \\033[0mSession not found\\n' >&2\nexit 1\n", "restored"),
        ("echo 'Error: Session not found' >&2\nexit 1\n", "restored"),
        ("echo 'Error: config file not found, Session not found' >&2\nexit 1\n", "none"),
        ("echo 'Error: Session not found' >&2\necho 'and something else' >&2\nexit 1\n", "none"),
        ("echo 'Error: Session not found' >&2\nexit 2\n", "none"),
        ("echo 'Error: Session not found'\nexit 1\n", "none"),
        ("printf '{\"info\":{}}'\nexit 0\n", "none"),
    ],
)
def test_opencode_absent_only_on_the_exact_message(tmp_path, monkeypatch, script, outcome):
    a, b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    opencode_probe_says(tmp_path, script)

    assert state_mirror.restore(b, "one", sid) == outcome


def test_empty_directories_in_the_mirror_are_cleaned_up(agent, monkeypatch):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    monkeypatch.setattr(state_mirror, "ENTRY_LIMIT", 100)
    junk = folder_of(agent, sid) / "files/junk"
    for n in range(300):
        (junk / f"d{n:03d}").mkdir(parents=True)

    outcomes = [state_mirror.mirror(agent, "one", sid) for _ in range(10)]

    assert outcomes[-1] == "mirrored"
    assert not junk.exists()
    assert (folder_of(agent, sid) / f"files/project/{sid}/subagents/a.jsonl").exists()


def test_kept_directory_is_not_removed_even_when_empty(agent):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    keep = agent.sessions_dir / sid / "attachments"
    keep.mkdir()
    (keep / "a.bin").write_bytes(b"x")
    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert (folder_of(agent, sid) / f"files/relay/{sid}/attachments/a.bin").exists()


def test_linked_native_area_root_is_refused(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    project = b.claude_project_dir("one")
    project.parent.mkdir(parents=True)
    outside = tmp_path / "outside-area"
    outside.mkdir()
    project.symlink_to(outside, target_is_directory=True)

    assert state_mirror.restore(b, "one", sid) == "none"
    assert list(outside.iterdir()) == []


def test_mirror_does_not_read_through_a_linked_area_root(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    real = tmp_path / "real-project"
    real.mkdir()
    (real / f"{sid}.jsonl").write_text('{"secret":"from-elsewhere"}\n')
    project = a.claude_project_dir("one")
    project.parent.mkdir(parents=True)
    project.symlink_to(real, target_is_directory=True)

    assert state_mirror.mirror(a, "one", sid) != "mirrored"

    assert not mirror_contains(a, sid, b"from-elsewhere")


def test_hard_linked_local_log_is_not_appended_to(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, lines(20))
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, lines(2))
    other = tmp_path / "other-name.jsonl"
    os.link(local, other)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert other.read_text() == lines(2)


def test_local_log_that_grows_after_validation_is_not_appended_to(tmp_path, monkeypatch):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, lines(20))
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, lines(2))
    real = state_mirror.install

    def grow_then_install(folder, step):
        if step.parts[-1] == f"{sid}.jsonl":
            # 核对之后、追加之前，还在跑的进程又写了一行。
            with local.open("a") as f:
                f.write("late line\n")
        return real(folder, step)

    monkeypatch.setattr(state_mirror, "install", grow_then_install)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert local.read_text() == lines(2) + "late line\n"


def test_dropping_a_mirror_withdraws_the_manifest_first(agent, monkeypatch):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    state_mirror.mirror(agent, "one", sid)
    with native.open("a") as f:
        f.write("x" * 4096 + "\n")
    manifest = folder_of(agent, sid) / "manifest.json"
    real = state_mirror.remove_contents
    seen = []

    def watching(fd, budget, depth=0):
        if depth == 0:
            seen.append(manifest.exists())
        return real(fd, budget, depth)

    monkeypatch.setattr(state_mirror, "remove_contents", watching)

    assert state_mirror.mirror(agent, "one", sid, max_bytes=1024) == "oversized"

    assert seen == [False]
    assert not folder_of(agent, sid).exists()


def test_manifest_is_invalidated_before_the_opencode_export_is_rewritten(tmp_path, monkeypatch):
    a, _b = opencode_pair(tmp_path, monkeypatch)
    sid = str(uuid.uuid4())
    bind_opencode(a, sid, "ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    manifest = folder_of(a, sid) / "manifest.json"
    real = os.replace
    seen = []

    def watching(src, dst, *args, **kwargs):
        if os.fspath(dst) == "opencode_import.json":
            seen.append(manifest.exists())
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", watching)

    assert state_mirror.mirror(a, "one", sid) == "mirrored"

    assert seen == [False]


def test_linked_codex_sessions_root_is_refused(codex_pair, tmp_path):
    a, b = codex_pair
    sid = str(uuid.uuid4())
    codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    outside = tmp_path / "outside-codex"
    outside.mkdir()
    b.codex_sessions_dir().parent.mkdir(parents=True)
    b.codex_sessions_dir().symlink_to(outside, target_is_directory=True)

    assert state_mirror.restore(b, "one", sid) == "none"

    assert list(outside.iterdir()) == []


def test_mirror_does_not_read_through_a_linked_codex_sessions_root(codex, tmp_path):
    sid = str(uuid.uuid4())
    real = tmp_path / "real-codex-sessions"
    thread = str(uuid.uuid4())
    rollout = real / f"2026/11/29/rollout-2026-11-29T08-00-00-{thread}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"secret":"from-elsewhere"}\n')
    codex.codex_sessions_dir().parent.mkdir(parents=True)
    codex.codex_sessions_dir().symlink_to(real, target_is_directory=True)
    (codex.sessions_dir / sid).mkdir(parents=True)
    (codex.sessions_dir / sid / "codex_thread.txt").write_text(thread)

    assert state_mirror.mirror(codex, "one", sid) != "mirrored"

    assert not mirror_contains(codex, sid, b"from-elsewhere")
