"""节点操作 session-purge：按会话删掉一次性回合留在本机的对话记录。"""

from __future__ import annotations

import os
import re

import pytest

from runtime_daemon import seats
from runtime_daemon.agent import Agent, OperationError

SID = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
WORK = ".coreman-kb/extract"


def make(tmp_path, provider: str) -> Agent:
    root = tmp_path / "workspaces"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    return Agent(
        root=root,
        home=home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
        provider=provider,
        sessions_dir=tmp_path / "relay-sessions",
    )


def touch(path, text: str = "{}\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def use_opencode_generation(monkeypatch, generation: int) -> None:
    monkeypatch.setitem(seats._opencode_generation, "value", generation)
    monkeypatch.setitem(seats._opencode_generation, "at", float("inf"))


def fake_opencode(tmp_path, monkeypatch):
    """假的 opencode CLI：记下参数；找不到绑定的会话和不认识的错误分别按真 CLI 的样子失败。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$FAKE_LOG"\n'
        'case "$3" in\n'
        '  ses_gone0000000) printf "Session not found: %s\\n" "$3" >&2; exit 1 ;;\n'
        '  ses_bad000000000) echo "Error: database is locked" >&2; exit 2 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    log = tmp_path / "opencode.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    return log


def test_ping_reports_the_capability(tmp_path) -> None:
    assert make(tmp_path, "claude").dispatch({"type": "ping"})["session_purge"] == 1


def test_ping_reports_session_purge_for_opencode_2_only(tmp_path, monkeypatch) -> None:
    agent = make(tmp_path, "opencode")
    use_opencode_generation(monkeypatch, 1)
    assert agent.dispatch({"type": "ping"})["session_purge"] == 0
    use_opencode_generation(monkeypatch, 2)
    assert agent.dispatch({"type": "ping"})["session_purge"] == 1


def test_claude_removes_only_the_named_session(tmp_path) -> None:
    agent = make(tmp_path, "claude")
    project = agent.claude_project_dir(WORK)
    assert re.fullmatch(r"[A-Za-z0-9-]+", project.name)
    mine = touch(project / f"{SID}.jsonl")
    sub = touch(project / SID / "subagents" / "a.jsonl")
    kept = touch(project / f"{OTHER}.jsonl")
    relay_log = touch(agent.sessions_dir / f"{SID}.jsonl")
    relay_dir = touch(agent.sessions_dir / SID / "usage.json")
    relay_kept = touch(agent.sessions_dir / f"{OTHER}.jsonl")

    result = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert result == {"success": True, "removed": 4}
    assert not mine.exists() and not sub.exists() and not relay_log.exists()
    assert not relay_dir.parent.exists()
    assert kept.exists() and relay_kept.exists()
    # 记录已经不在：不算错。
    again = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})
    assert again == {"success": True, "removed": 0}


def test_codex_removes_the_rollout_bound_to_the_session(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    agent = make(tmp_path, "codex")
    sessions = agent.codex_sessions_dir()
    rollout = touch(sessions / "2026/11/29" / f"rollout-2026-11-29T02-00-00-{THREAD}.jsonl")
    kept = touch(sessions / "2026/11/29" / f"rollout-2026-11-29T02-00-01-{OTHER}.jsonl")
    touch(agent.sessions_dir / SID / "codex_thread.txt", THREAD)

    result = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert result == {"success": True, "removed": 2}
    assert not rollout.exists() and kept.exists()
    assert not (agent.sessions_dir / SID).exists()


def test_opencode_2_deletes_the_bound_session_and_relay_directory(tmp_path, monkeypatch) -> None:
    log = fake_opencode(tmp_path, monkeypatch)
    use_opencode_generation(monkeypatch, 2)
    agent = make(tmp_path, "opencode")
    marker = touch(agent.sessions_dir / SID / "opencode_session.txt", "ses_abc1234567")
    staged = touch(agent.sessions_dir / SID / "system_prompt.txt")
    kept = touch(agent.sessions_dir / OTHER / "opencode_session.txt", "ses_keep0000000")

    result = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert result == {"success": True, "removed": 2}
    assert log.read_text().splitlines() == ["session delete ses_abc1234567 --standalone"]
    assert not marker.parent.exists() and not staged.exists()
    assert kept.exists()


def test_opencode_missing_session_is_not_an_error(tmp_path, monkeypatch) -> None:
    log = fake_opencode(tmp_path, monkeypatch)
    use_opencode_generation(monkeypatch, 2)
    agent = make(tmp_path, "opencode")
    touch(agent.sessions_dir / SID / "opencode_session.txt", "ses_gone0000000")

    result = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert result == {"success": True, "removed": 1}
    assert log.read_text().splitlines() == ["session delete ses_gone0000000 --standalone"]
    assert not (agent.sessions_dir / SID).exists()


def test_opencode_without_a_binding_does_not_call_the_cli(tmp_path, monkeypatch) -> None:
    log = fake_opencode(tmp_path, monkeypatch)
    use_opencode_generation(monkeypatch, 2)
    agent = make(tmp_path, "opencode")
    touch(agent.sessions_dir / SID / "usage.json")

    result = agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert result == {"success": True, "removed": 1}
    assert not log.exists()
    assert not (agent.sessions_dir / SID).exists()


def test_opencode_delete_failure_raises_and_keeps_the_relay_directory(
    tmp_path, monkeypatch
) -> None:
    fake_opencode(tmp_path, monkeypatch)
    use_opencode_generation(monkeypatch, 2)
    agent = make(tmp_path, "opencode")
    touch(agent.sessions_dir / SID / "opencode_session.txt", "ses_bad000000000")

    with pytest.raises(OperationError, match="删除会话记录失败"):
        agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})
    assert (agent.sessions_dir / SID).exists()


def test_opencode_1_refuses_to_purge(tmp_path, monkeypatch) -> None:
    log = fake_opencode(tmp_path, monkeypatch)
    use_opencode_generation(monkeypatch, 1)
    agent = make(tmp_path, "opencode")
    touch(agent.sessions_dir / SID / "opencode_session.txt", "ses_abc1234567")

    with pytest.raises(OperationError, match="不支持删除会话记录"):
        agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})
    assert (agent.sessions_dir / SID).exists() and not log.exists()


def test_opencode_missing_cli_raises_purge_error(tmp_path, monkeypatch) -> None:
    use_opencode_generation(monkeypatch, 2)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    agent = make(tmp_path, "opencode")
    touch(agent.sessions_dir / SID / "opencode_session.txt", "ses_abc1234567")

    with pytest.raises(OperationError, match="删除会话记录失败"):
        agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})


def test_a_link_is_removed_without_following_it(tmp_path) -> None:
    agent = make(tmp_path, "claude")
    outside = touch(tmp_path / "outside" / "keep.txt")
    project = agent.claude_project_dir(WORK)
    project.mkdir(parents=True)
    (project / SID).symlink_to(outside.parent, target_is_directory=True)

    agent.dispatch({"type": "session-purge", "working_dir": WORK, "sessions": [SID]})

    assert not (project / SID).exists() and outside.exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"working_dir": WORK, "sessions": []},
        {"working_dir": WORK, "sessions": ["../x"]},
        {"working_dir": WORK, "sessions": [SID] * 51},
        {"working_dir": WORK, "sessions": SID},
        {"working_dir": "../outside", "sessions": [SID]},
        {"sessions": [SID]},
    ],
)
def test_bad_requests_are_refused(tmp_path, payload) -> None:
    with pytest.raises(OperationError):
        make(tmp_path, "claude").dispatch({"type": "session-purge", **payload})
