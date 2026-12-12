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


def call(agent, stage, working_dir="one", **kw):
    payload = {"working_dir": working_dir, "bot_id": "b1", "stage": stage, "left_at": time.time()}
    return agent.dispatch({"type": "workspace-retire", **payload, **kw})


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


def mark(directory, bot="b1", origin="platform", **extra):
    data = {"bot_id": bot, "origin": origin, **extra}
    (directory / workspace.MARKER).write_text(json.dumps({k: v for k, v in data.items() if v}))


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


def init(agent, working_dir="one"):
    agent.dispatch({"type": "workspace-init", "working_dir": working_dir, "bot_id": "b1"})
    return json.loads((agent.root / working_dir / workspace.MARKER).read_text())


def test_the_marker_records_where_the_directory_came_from(agent):
    # 平台在空位置上新建的。
    assert init(agent)["origin"] == "platform"
    # 再初始化一次沿用原来的。
    assert init(agent)["origin"] == "platform"
    # 接管一个已有内容、没有标记的目录。
    write(agent.root / "theirs" / "data.db")
    assert init(agent, "theirs")["origin"] == "adopted"
    assert init(agent, "theirs")["origin"] == "adopted"
    # 升级前建的目录（标记里没有这一项）不补。
    legacy = agent.root / "legacy"
    legacy.mkdir()
    mark(legacy, origin=None)
    assert "origin" not in init(agent, "legacy")


@pytest.mark.parametrize("stage", ["slim", "remove"])
@pytest.mark.parametrize("origin", [None, "adopted"])
def test_directories_the_platform_did_not_create_need_a_confirmation(agent, stage, origin):
    """接管来的、升级前建的目录：里面可能有平台不知道的人或程序在用，管理员确认过才动。"""
    one = agent.root / "one"
    write(one / "data.db")
    mark(one, origin=origin)
    assert call(agent, stage) == {"success": True, "done": False, "reason": "unverified"}
    assert (one / "data.db").exists()
    assert call(agent, stage, confirmed=True)["done"] is True
    assert not (one / "data.db").exists()


@pytest.mark.parametrize("stage", ["slim", "remove"])
def test_a_directory_used_after_the_recorded_leave_is_left_alone(agent, stage):
    """员工回来过（每轮对话刷新标记的修改时间）：之后写的内容没有随换机复制走。"""
    one = agent.root / "one"
    write(one / "later.txt")
    mark(one)
    old = time.time() - 30 * 86400
    os.utime(one / workspace.MARKER, (old, old))
    assert call(agent, stage, left_at=old - 60)["done"] is True or stage == "slim"
    if stage == "remove":
        return
    write(one / "later.txt")
    workspace.touch_marker(one)
    answer = call(agent, stage, left_at=old, confirmed=True)
    assert answer == {"success": True, "done": False, "reason": "used_since"}
    assert (one / "later.txt").exists()


def test_remove_refuses_a_directory_used_after_the_recorded_leave(agent):
    one = agent.root / "one"
    write(one / "later.txt")
    mark(one)
    answer = call(agent, "remove", left_at=time.time() - 2 * retire.USED_SLACK, confirmed=True)
    assert answer == {"success": True, "done": False, "reason": "used_since"}
    assert (one / "later.txt").exists()


@pytest.mark.parametrize("stage", ["slim", "remove"])
def test_a_directory_holding_another_workspace_is_left_alone(agent, stage):
    one = agent.root / "one"
    write(one / "notes.txt")
    mark(one)
    write(one / "sub" / "deep" / "work.txt")
    mark(one / "sub" / "deep", bot="b2")
    assert call(agent, stage) == {"success": True, "done": False, "reason": "nested_workspace"}
    assert (one / "sub" / "deep" / "work.txt").exists() and (one / "notes.txt").exists()


@pytest.mark.parametrize("stage", ["slim", "remove"])
def test_a_directory_inside_another_workspace_is_left_alone(agent, stage):
    outer = agent.root / "outer"
    write(outer / "inner" / "notes.txt")
    mark(outer, bot="b2")
    mark(outer / "inner")
    answer = call(agent, stage, working_dir="outer/inner")
    assert answer == {"success": True, "done": False, "reason": "nested_workspace"}
    assert (outer / "inner" / "notes.txt").exists()


def test_slim_keeps_credential_named_directories_and_nested_repositories(agent):
    """名字像凭据的目录换机不带（整个被排除），嵌得深的仓库不随主仓库的 `.git` 走：都留下。"""
    one = agent.root / "one"
    make_repo(one)
    mark(one)
    write(one / ".envs" / ".production" / ".django", "SECRET=1\n")
    write(one / "certs.key" / "server", "key\n")
    write(one / "vendor" / "a" / "b" / "tool" / ".git" / "HEAD", "ref: refs/heads/main\n")
    write(one / "vendor" / "a" / "b" / "tool" / "main.go")

    assert call(agent, "slim")["done"] is True

    assert (one / ".envs" / ".production" / ".django").is_file()
    assert (one / "certs.key" / "server").is_file()
    assert (one / "vendor" / "a" / "b" / "tool" / ".git" / "HEAD").is_file()
    assert not (one / "vendor" / "a" / "b" / "tool" / "main.go").exists()


def test_tracked_paths_are_matched_whatever_their_spelling_on_disk(agent, tmp_path):
    """不区分大小写的盘上，索引里的写法和盘上的可以不一样：照样认作被跟踪的。"""
    one = agent.root / "one"
    git_dir = one / ".git"
    write(git_dir / "HEAD", "ref: refs/heads/main\n")
    write(one / "docs" / "Guide.md")
    write(one / "docs" / "scratch.txt")
    keep = retire.keep_paths(one, lambda repo: {("Docs", "guide.md")})
    garbage = tmp_path / "garbage"
    garbage.mkdir()
    assert retire.strip(one, keep, garbage) == 1
    assert (one / "docs" / "Guide.md").exists() and not (one / "docs" / "scratch.txt").exists()


def test_a_mounted_file_system_inside_stops_everything(agent, monkeypatch):
    one = agent.root / "one"
    write(one / "mnt" / "share.txt")
    real = os.lstat(one)
    monkeypatch.setattr(
        retire.os, "lstat", lambda _path: os.stat_result((*real[:2], -1, *real[3:]))
    )
    with pytest.raises(retire.Mounted):
        retire.scan(one)


def test_the_retired_directory_cannot_be_a_working_directory(agent):
    assert workspace.reserved(agent.root, f"{retire.RETIRED_DIR}/{'0' * 32}")
