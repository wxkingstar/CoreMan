"""节点操作 session-purge：按会话删掉一次性回合留在本机的对话记录。"""

from __future__ import annotations

import re

import pytest

from runtime_daemon.agent import Agent, OperationError

SID = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
WORK = ".coreman-kb/extract"


def make(tmp_path, provider: str) -> Agent:
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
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


def test_ping_reports_the_capability(tmp_path) -> None:
    assert make(tmp_path, "claude").dispatch({"type": "ping"})["session_purge"] == 1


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
