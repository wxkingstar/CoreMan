"""节点量工作目录的占用与换机体量、找出换走之后留下的旧副本（runtime_daemon/usage.py）。"""

from __future__ import annotations

import json
import os
import time

import pytest

from runtime_daemon import usage, workspace, worktree
from runtime_daemon.agent import Agent


def write(path, size=1):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def layout(root):
    write(root / workspace.MARKER)
    write(root / "src" / "app.py", 100)
    write(root / ".git" / "objects" / "pack", 4000)
    write(root / "node_modules" / "pkg" / "index.js", 3000)
    write(root / "node_modules" / "pkg" / "dist" / "x.js", 10)
    write(root / "dist" / "bundle.js", 2000)
    write(root / "tmp" / "scratch.txt", 500)
    write(root / "sub" / "tmp" / "kept.txt", 7)
    write(root / ".coreman-memory" / "note.md", 50)
    write(root / ".coreman-worktrees" / "s1" / "src" / "app.py", 100)
    write(root / ".coreman-worktrees" / "s1" / "node_modules" / "big.js", 9000)
    write(root / ".coreman-worktrees" / "s2" / "a.txt", 1)
    write(root / ".coreman-worktrees" / ".trash" / "old.txt", 1)


def test_measure_counts_what_a_switch_carries_and_ignores_the_rest(tmp_path):
    layout(tmp_path)
    found = usage.measure(tmp_path)
    # 换机带走：源码、.git、构建产物（dist 不在换机的排除表里）、顶层和子目录里的 tmp；不带依赖、
    # 平台目录（记忆、会话 worktree）和所有权标记。
    assert found["transfer_files"] == 5
    assert found["transfer_bytes"] == 100 + 4000 + 2000 + 500 + 7
    assert found["files"] == 13 and found["partial"] is False
    assert found["disk"]["total"] > 0 and found["disk"]["free"] > 0
    assert sum(found["parts"].values()) == found["bytes"]


def test_parts_follow_the_first_classifying_directory(tmp_path):
    layout(tmp_path)
    parts = usage.measure(tmp_path)["parts"]
    assert set(parts) == set(usage.PARTS)
    # 每一类至少占着自己文件的那几块。
    for name in usage.PARTS:
        assert parts[name] > 0, name
    # worktree 里的依赖算在 worktree 头上，不算依赖。
    assert parts["worktrees"] > parts["deps"]


def test_stale_worktrees_are_listed_largest_first(tmp_path):
    layout(tmp_path)
    old = time.time() - 20 * 86400
    for name in ("s1", "s2"):
        os.utime(tmp_path / ".coreman-worktrees" / name, (old, old))
    trees = usage.measure(tmp_path)["worktrees"]
    assert trees["count"] == 2 and trees["stale"] == 2
    assert [item["name"] for item in trees["items"]] == ["s1", "s2"]
    assert trees["items"][0]["idle_days"] == 20
    assert trees["stale_bytes"] == sum(item["bytes"] for item in trees["items"])


def test_recently_used_worktrees_are_not_stale(tmp_path):
    layout(tmp_path)
    trees = usage.measure(tmp_path)["worktrees"]
    assert trees["count"] == 2 and trees["stale"] == 0 and trees["items"] == []


def test_measure_stops_at_the_budget(tmp_path):
    layout(tmp_path)
    found = usage.measure(tmp_path, usage.Budget(3, 60))
    assert found["partial"] is True and found["files"] <= 3


def mark(directory, bot):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / workspace.MARKER).write_text(json.dumps({"bot_id": bot}))


def test_strays_are_marked_directories_not_assigned_here(tmp_path):
    mark(tmp_path / "mine", "b1")
    mark(tmp_path / "left", "b2")
    write(tmp_path / "left" / "data.bin", 5000)
    (tmp_path / "unmarked").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "left")
    found = usage.strays(tmp_path, {tmp_path / "mine"})
    assert [(item["working_dir"], item["bot_id"]) for item in found] == [
        (str(tmp_path / "left"), "b2")
    ]
    assert found[0]["bytes"] >= 4096


def test_stray_size_is_unknown_when_over_budget(tmp_path, monkeypatch):
    mark(tmp_path / "left", "b2")
    for n in range(5):
        write(tmp_path / "left" / f"f{n}")
    monkeypatch.setattr(usage, "STRAY_LIMIT", 2)
    assert usage.strays(tmp_path, set())[0]["bytes"] is None


@pytest.fixture
def agent(tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
    )


def test_agent_reports_usage_then_strays(agent, monkeypatch):
    mark(agent.root / "one", "b1")
    write(agent.root / "one" / "a.txt", 10)
    mark(agent.root / "left", "b2")
    sent = []
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: ["one", "gone"])
    monkeypatch.setattr(agent, "report", lambda endpoint, body: sent.append((endpoint, body)))

    agent.report_usage()

    assert [endpoint for endpoint, _ in sent] == ["workspaces/usage", "workspaces/usage"]
    (item,) = sent[0][1]["workspaces"]
    assert item["working_dir"] == "one" and item["transfer_files"] == 1
    (stray,) = sent[1][1]["strays"]
    assert (stray["working_dir"], stray["bot_id"]) == (str(agent.root / "left"), "b2")
    assert set(sent[1][1]) == {"strays"}


def test_agent_survives_a_platform_without_the_endpoint(agent, monkeypatch, capsys):
    from runtime_daemon.agent import OperationError

    mark(agent.root / "one", "b1")
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: ["one"])

    def refuse(endpoint, body):
        raise OperationError("上报失败（HTTP 404）")

    monkeypatch.setattr(agent, "report", refuse)
    agent.report_usage()
    assert "workspace_usage_report_failed" in capsys.readouterr().out


def test_last_used_mark_wins_over_directory_time(tmp_path):
    """闲置时间按使用记号算（换机会刷新目录时间）；这里没有 Git 元数据，退回目录时间。"""
    tree = tmp_path / ".coreman-worktrees" / "s1"
    write(tree / "a.txt")
    old = time.time() - 30 * 86400
    os.utime(tree, (old, old))
    assert abs(worktree.last_used(tree) - old) < 2
