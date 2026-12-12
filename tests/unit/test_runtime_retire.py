"""员工换走之后留在节点上的旧副本：瘦身与删除（runtime_daemon/retire.py）。"""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from runtime_daemon import retire, workspace
from runtime_daemon.agent import Agent, OperationError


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


def call(agent, stage, **kw):
    return agent.dispatch(
        {"type": "workspace-retire", "working_dir": "one", "bot_id": "b1", "stage": stage, **kw}
    )


def git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def make_repo(repo):
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    write(repo / "src" / "app.py", "print(1)\n")
    write(repo / "README.md", "# demo\n")
    write(repo / ".env.example", "KEY=\n")
    write(repo / ".gitignore", "node_modules/\n.env\noutputs/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")


def mark(directory, bot="b1", **extra):
    (directory / workspace.MARKER).write_text(json.dumps({"bot_id": bot, **extra}))


def settle(agent, seconds=5.0):
    """等后台线程把移走的内容删完。"""
    folder = agent.root / retire.RETIRED_DIR
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not folder.exists() or not any(folder.iterdir()):
            return
        time.sleep(0.02)
    raise AssertionError("moved entries were not removed")


def names(directory):
    return sorted(
        str(p.relative_to(directory))
        for p in directory.rglob("*")
        if ".git" not in p.relative_to(directory).parts and not p.is_dir()
    )


def test_slim_keeps_the_clean_checkout_and_credentials(agent):
    one = agent.root / "one"
    make_repo(one)
    mark(one)
    write(one / ".env", "SECRET=1\n")
    write(one / "apps" / "web" / ".env.local", "SECRET=2\n")
    write(one / ".ssh" / "config", "Host x\n")
    write(one / "node_modules" / "pkg" / "index.js")
    write(one / "node_modules" / "pkg" / ".env", "never looked at\n")
    write(one / "outputs" / "report.pdf")
    write(one / "tmp" / "scratch.txt")
    write(one / "notes.txt", "untracked\n")
    write(one / ".coreman-worktrees" / "s1" / "src" / "app.py")
    write(one / ".coreman-worktrees" / "s1" / ".env", "copy\n")
    write(one / ".coreman" / "t1" / ".git" / "HEAD", "ref: refs/heads/main\n")

    result = call(agent, "slim")

    assert result["done"] is True and result["existed"] is True and result["moved"] >= 6
    assert names(one) == [
        ".coreman-workspace.json",
        ".env",
        ".env.example",
        ".gitignore",
        ".ssh/config",
        "README.md",
        "apps/web/.env.local",
        "src/app.py",
    ]
    # 留下的是一份干净的检出：历史在，被跟踪的文件一个没少。
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=one,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout.strip() == ""
    settle(agent)
    # 再来一次没有东西可移。
    assert call(agent, "slim")["moved"] == 0


def test_slim_of_a_multi_repo_workspace_keeps_each_repo(agent):
    one = agent.root / "one"
    one.mkdir()
    mark(one)
    make_repo(one / "repos" / "api")
    write(one / "repos" / "api" / "node_modules" / "x.js")
    write(one / "repos" / "scratch" / "big.bin")
    write(one / "plan.md")

    assert call(agent, "slim")["done"] is True

    assert (one / "repos" / "api" / ".git").is_dir()
    assert (one / "repos" / "api" / "src" / "app.py").is_file()
    assert not (one / "repos" / "api" / "node_modules").exists()
    assert not (one / "repos" / "scratch").exists()
    assert not (one / "plan.md").exists()


def test_remove_takes_the_whole_directory(agent):
    one = agent.root / "one"
    make_repo(one)
    mark(one)
    write(one / ".env", "SECRET=1\n")

    assert call(agent, "remove") == {"success": True, "done": True, "existed": True}

    assert not one.exists()
    settle(agent)
    assert call(agent, "remove") == {"success": True, "done": True, "existed": False}


@pytest.mark.parametrize("stage", ["slim", "remove"])
def test_other_bots_and_unmarked_directories_are_left_alone(agent, stage):
    one = agent.root / "one"
    write(one / "file.txt")
    assert call(agent, stage) == {"success": True, "done": False, "reason": "not_owned"}
    mark(one, bot="someone-else")
    assert call(agent, stage) == {"success": True, "done": False, "reason": "not_owned"}
    assert (one / "file.txt").exists()
    assert not (agent.root / retire.RETIRED_DIR).exists()


@pytest.mark.parametrize("stage", ["slim", "remove"])
def test_half_synced_directory_is_left_alone(agent, stage):
    one = agent.root / "one"
    write(one / "file.txt")
    mark(one, syncing=True)
    assert call(agent, stage) == {"success": True, "done": False, "reason": "syncing"}
    assert (one / "file.txt").exists()


def test_slim_does_nothing_when_git_cannot_be_trusted(agent):
    one = agent.root / "one"
    make_repo(one)
    mark(one)
    write(one / "outputs" / "report.pdf")
    with open(one / ".git" / "config", "a") as handle:
        handle.write('[filter "x"]\n\tclean = run-something\n')

    assert call(agent, "slim") == {"success": True, "done": False, "reason": "git_unreadable"}
    assert (one / "outputs" / "report.pdf").exists()


def test_slim_does_nothing_when_the_listing_is_over_budget(agent, monkeypatch):
    one = agent.root / "one"
    one.mkdir()
    mark(one)
    for n in range(5):
        write(one / f"f{n}.txt")
    monkeypatch.setattr(retire, "WALK_LIMIT", 3)

    assert call(agent, "slim") == {"success": True, "done": False, "reason": "too_large"}
    assert len(list(one.iterdir())) == 6


def test_read_only_directories_are_moved_out(agent):
    one = agent.root / "one"
    one.mkdir()
    mark(one)
    write(one / "gomod" / "pkg" / "a.go")
    os.chmod(one / "gomod", 0o555)
    try:
        assert call(agent, "slim")["done"] is True
        assert not (one / "gomod").exists()
        settle(agent)
    finally:
        leftover = one / "gomod"
        if leftover.exists():
            os.chmod(leftover, 0o755)


def test_a_workspace_named_like_the_retired_directory_is_never_used(agent):
    """普通实例上 `.coreman-retired` 可能就是某个员工的工作目录：带标记就不往里放东西。"""
    squatter = agent.root / retire.RETIRED_DIR
    squatter.mkdir()
    mark(squatter, bot="b9")
    one = agent.root / "one"
    write(one / "file.txt")
    mark(one)
    with pytest.raises(OperationError):
        call(agent, "remove")
    assert (one / "file.txt").exists()


def test_assistant_only_instances_refuse(agent):
    agent.assistant_only = True
    with pytest.raises(OperationError):
        call(agent, "remove")


def test_ping_reports_the_capability(agent):
    assert agent.dispatch({"type": "ping"})["workspace_retire"] == 1
