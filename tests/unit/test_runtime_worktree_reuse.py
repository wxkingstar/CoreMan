"""同一主任务的会话之间移交 worktree：接手、不接手的情形、原会话重建、清理（真实 git 仓库）。"""

import asyncio
import json
import os
import time

import pytest

from runtime_daemon import parking, worktree
from runtime_daemon.daemon import Daemon
from tests.unit.test_runtime_worktree import git, identity, push_upstream, remote, repo, workspace

__all__ = ["identity", "remote", "repo", "workspace"]

GROUP = "T-7"


@pytest.fixture(autouse=True)
def no_processes(monkeypatch):
    monkeypatch.setattr(parking, "working_directories", lambda: {"/"})


def ensure(repo, session, busy=(), group=GROUP):
    return worktree.ensure(repo, session, group, lambda: set(busy))


def used(repo, session, *, commit=True, group=GROUP):
    """一个做完一轮的会话：提交过一次、装过依赖、构建过。"""
    with open(repo / ".git" / "info" / "exclude", "a") as handle:
        handle.write("node_modules/\n.next/\n.venv/\n.env\n")
    tree = ensure(repo, session, group=group)
    if commit:
        (tree / f"{session}.txt").write_text(session)
        git(tree, "add", ".")
        git(tree, "commit", "-q", "-m", session)
    for name in ("node_modules/pkg", ".next", ".venv"):
        (tree / name).mkdir(parents=True)
        (tree / name / "file").write_text(session)
    return tree


def trees(repo):
    return sorted(p.name for p in (repo / worktree.DIRECTORY).iterdir() if p.name[0] != ".")


def test_a_sibling_session_takes_over_the_tree_with_its_dependencies(repo, remote):
    first = used(repo, "a")
    head = git(first, "rev-parse", "HEAD")
    push_upstream(remote, "two\n")
    second = ensure(repo, "b")
    # 只有一份，依赖还在；代码和新建的一样停在最新主干上，看不到上一个会话的提交和构建产物。
    assert trees(repo) == ["b"] and second == repo / worktree.DIRECTORY / "b"
    assert (second / "node_modules/pkg/file").read_text() == "a"
    assert (second / "README.md").read_text() == "two\n" and not (second / "a.txt").exists()
    assert not (second / ".next").exists() and not (second / ".venv").exists()
    assert git(second, "branch", "--show-current") == worktree.BRANCH_PREFIX + "b"
    assert git(second, "status", "--porcelain") == ""
    # 上一个会话的提交留在它的分支上，新会话可以直接切过去接着做。
    git(second, "switch", "-q", worktree.BRANCH_PREFIX + "a")
    assert git(second, "rev-parse", "HEAD") == head
    # 再来一轮还是同一个目录，不会又去接手别人的。
    assert ensure(repo, "b") == second and trees(repo) == ["b"]


def test_the_earlier_session_is_rebuilt_where_it_stopped(repo):
    first = used(repo, "a")
    (first / ".env").write_text("A=1\n")
    git(first, "switch", "-q", "-c", "fix/login")
    (first / "more.txt").write_text("more")
    git(first, "add", ".")
    git(first, "commit", "-q", "-m", "more")
    head = git(first, "rev-parse", "HEAD")
    second = ensure(repo, "b")
    # 原会话的本地配置不给别的会话用。
    assert not (second / ".env").exists()
    # 又被叫起，b 还在跑：在原路径重建，分支、提交和本地配置都在，b 的不动。
    assert ensure(repo, "a", busy=["b"]) == first
    assert git(first, "branch", "--show-current") == "fix/login"
    assert git(first, "rev-parse", "HEAD") == head and (first / ".env").read_text() == "A=1\n"
    assert trees(repo) == ["a", "b"] and worktree.handed(repo) == []


def test_the_earlier_session_comes_back_after_its_branch_was_deleted_or_taken(repo):
    first = used(repo, "a")
    head = git(first, "rev-parse", "HEAD")
    second = ensure(repo, "b")
    git(repo, "branch", "-D", worktree.BRANCH_PREFIX + "a")
    assert git(ensure(repo, "a", busy=["b"]), "rev-parse", "HEAD") == head
    assert git(first, "branch", "--show-current") == worktree.BRANCH_PREFIX + "a"
    # 分支正被接着做的会话检出着：停在它的最新提交上，不抢分支。
    used(repo, "c", group="T-8")
    taken = worktree.ensure(repo, "d", "T-8", set)
    git(taken, "switch", "-q", worktree.BRANCH_PREFIX + "c")
    (taken / "d.txt").write_text("d")
    git(taken, "add", ".")
    git(taken, "commit", "-q", "-m", "d")
    again = ensure(repo, "c", busy=["d"], group="T-8")
    assert git(again, "branch", "--show-current") == ""
    assert git(again, "rev-parse", "HEAD") == git(taken, "rev-parse", "HEAD")
    assert second.is_dir()


def test_a_resumed_session_can_take_over_too_and_returns_to_its_own_branch(repo):
    first = used(repo, "a")
    head = git(first, "rev-parse", "HEAD")
    second = ensure(repo, "b")
    git(second, "switch", "-q", worktree.BRANCH_PREFIX + "a")
    # b 停在 a 的分支上、已经空闲：a 回来时接手这一份（依赖还在），分支归它。
    assert ensure(repo, "a") == first and trees(repo) == ["a"]
    assert git(first, "branch", "--show-current") == worktree.BRANCH_PREFIX + "a"
    assert git(first, "rev-parse", "HEAD") == head and (first / "node_modules").is_dir()
    assert [ref.split("/")[3] for ref, _, _ in worktree.handed(repo)] == ["b"]


def test_a_detached_session_is_rebuilt_at_its_commit(repo):
    first = used(repo, "a")
    git(first, "switch", "-q", "--detach")
    (first / "loose.txt").write_text("x")
    git(first, "add", ".")
    git(first, "commit", "-q", "-m", "loose")
    head = git(first, "rev-parse", "HEAD")
    ensure(repo, "b")
    git(repo, "gc", "-q", "--prune=now")
    assert git(ensure(repo, "a", busy=["b"]), "rev-parse", "HEAD") == head
    assert git(first, "branch", "--show-current") == ""


@pytest.mark.parametrize(
    "case",
    ["running", "unknown", "changed", "untracked", "process", "other", "none", "parked", "nested"],
)
def test_a_tree_that_may_still_be_needed_is_left_alone(repo, monkeypatch, case):
    first = used(repo, "a")
    kept = (first / "a.txt").read_text()
    busy, group = set(), GROUP
    if case == "running":
        busy = {"a"}
    elif case == "unknown":
        busy = None
    elif case == "changed":
        (first / "README.md").write_text("edited\n")
    elif case == "untracked":
        (first / "notes.txt").write_text("n")
    elif case == "process":
        monkeypatch.setattr(parking, "working_directories", lambda: {str(first / "node_modules")})
    elif case == "other":
        group = "T-8"
    elif case == "none":
        group = ""
    elif case == "parked":
        assert parking.park(repo, first, now=time.time() + parking.IDLE_SECONDS + 9) is not None
    elif case == "nested":
        with open(repo / ".git" / "info" / "exclude", "a") as handle:
            handle.write(".claude/\n")
        git(first, "worktree", "add", "-q", "--detach", str(first / ".claude/worktrees/helper"))
    second = worktree.ensure(repo, "b", group, lambda: busy)
    assert trees(repo) == ["a", "b"] and not (second / "node_modules").exists()
    assert worktree.handed(repo) == []
    assert case == "parked" or (first / "a.txt").read_text() == kept


def test_a_failed_handover_leaves_the_earlier_session_untouched(repo, monkeypatch):
    first = used(repo, "a")
    (first / ".env").write_text("A=1\n")
    head = git(first, "rev-parse", "HEAD")
    real = worktree.git

    def fail(directory, *args, **options):
        if "move" in args:
            raise worktree.OperationError("disk full")
        return real(directory, *args, **options)

    monkeypatch.setattr(worktree, "git", fail)
    second = ensure(repo, "b")
    # 照旧新建一份；原来那份的分支、提交、依赖、本地配置都在。
    assert trees(repo) == ["a", "b"] and not (second / "node_modules").exists()
    assert git(second, "branch", "--show-current") == worktree.BRANCH_PREFIX + "b"
    assert git(first, "branch", "--show-current") == worktree.BRANCH_PREFIX + "a"
    assert git(first, "rev-parse", "HEAD") == head and (first / ".env").read_text() == "A=1\n"
    assert (first / "node_modules").is_dir() and worktree.handed(repo) == []


def test_refresh_drops_merged_sessions_that_were_handed_over(repo, remote):
    used(repo, "a")
    used(repo, "x", group="T-8")
    ensure(repo, "b")
    worktree.ensure(repo, "y", "T-8", set)
    git(repo, "push", "-q", "origin", f"{worktree.BRANCH_PREFIX}a:main")
    branches = f"refs/heads/{worktree.BRANCH_PREFIX}*"
    names = ["for-each-ref", "--format=%(refname:lstrip=2)", branches]
    worktree.refresh(repo)
    assert len(worktree.handed(repo)) == 2
    worktree.refresh(repo, now=time.time() + worktree.IDLE_SECONDS + 9)
    # 合并了的连分支清掉；没合并的都留着。
    assert [ref.split("/")[3] for ref, _, _ in worktree.handed(repo)] == ["x"]
    left = git(repo, *names).split("\n")
    assert worktree.BRANCH_PREFIX + "a" not in left and worktree.BRANCH_PREFIX + "x" in left


def test_the_command_takes_over_and_a_later_turn_rebuilds_the_remembered_path(
    workspace, monkeypatch, capsys
):
    api = workspace / "repos" / "api"
    first = used(api, "a")
    monkeypatch.setenv(worktree.SESSION_ENV, "b")
    monkeypatch.setenv(worktree.GROUP_ENV, GROUP)
    monkeypatch.setattr(worktree, "ask_busy", set)
    assert worktree.main([str(api)]) == 0
    said = capsys.readouterr()
    assert said.out.strip() == str(api / worktree.DIRECTORY / "b") and "重新安装" in said.err
    assert worktree.main([str(api)]) == 0
    assert capsys.readouterr().err == ""
    # 原会话续聊时直接进记得的路径，不再叫命令：开轮就重建好。
    assert not first.exists()
    assert ensure(workspace, "a", busy=["b"]) == workspace
    assert (first / "a.txt").read_text() == "a"


async def test_the_daemon_answers_which_sessions_are_busy(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"workspace_root": str(tmp_path), "api_url": "http://localhost"}))
    node = Daemon(config)
    # Unix socket 路径有长度上限，pytest 的临时目录可能太长：换到它下面用相对路径。
    monkeypatch.chdir(tmp_path)
    node.socket_dir = type(tmp_path)(".")
    monkeypatch.setenv(worktree.BUSY_ENV, "busy.sock")
    assert worktree.ask_busy() is None
    await node.serve_busy()
    try:
        node.task_info["1"] = {"provider": "claude", "session_id": "running"}
        node.worktree_sessions["2"] = "starting"
        assert await asyncio.to_thread(worktree.ask_busy) == {"running", "starting"}
        previews = node.data_dir / "dev-preview" / "state.json"
        previews.parent.mkdir(parents=True, exist_ok=True)
        previews.write_text("not json")
        assert await asyncio.to_thread(worktree.ask_busy) is None
    finally:
        node.busy_server.close()
    os.unlink("busy.sock")
