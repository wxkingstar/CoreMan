"""节点定时任务整轮跑一遍：刷新 worktree（一个目录出错不耽误别的）与节点级清理。"""

import json
import os
import sys
import time

import pytest

from runtime_daemon import daemon as daemon_module
from runtime_daemon import housekeeping, nodecache, parking, scratch, session_state, worktree
from runtime_daemon.state_mirror import STATE_DIR
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.runtime_delta_helpers import git
from tests.unit.runtime_platform_support import platform_server

DAY = 24 * 3600
SESSION = "11111111-2222-4333-8444-555555555555"


@pytest.fixture
def platform():
    with platform_server() as server:
        yield server


def age(path, days: float) -> None:
    stamp = time.time() - days * DAY
    for item in [*path.rglob("*"), path] if path.is_dir() else [path]:
        os.utime(item, (stamp, stamp), follow_symlinks=False)


# ---- 定时刷新 worktree ----


@pytest.fixture
def seed(tmp_path, monkeypatch):
    """远端仓库的本地副本；远端是旁边的裸仓库。"""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # 看本机进程的当前目录要调系统命令：这里当作没有进程在 worktree 里。
    monkeypatch.setattr(parking, "working_directories", lambda: {"/"})
    seed = tmp_path / "seed"
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / ".gitignore").write_text("node_modules/\n")
    (seed / "README.md").write_text("one\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "init")
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(tmp_path / "remote.git"))
    git(seed, "remote", "add", "origin", str(tmp_path / "remote.git"))
    return seed


def employee(root, seed, name: str):
    """一个用过开发模式的员工目录。"""
    path = root / name
    git(root, "clone", "-q", str(seed.parent / "remote.git"), str(path))
    (path / ".coreman-workspace.json").write_text(json.dumps({"bot_id": name}))
    (path / worktree.DIRECTORY).mkdir()
    return path


def littered(root, seed, name: str):
    """另外还有：会话 worktree 有没合并的提交、装过依赖、闲置两天；tmp/ 里有旧文件。"""
    path = employee(root, seed, name)
    (path / "tmp").mkdir()
    (path / "tmp" / "old.txt").write_text("x")
    age(path / "tmp", 9)
    tree = worktree.ensure(path, "s1")
    (tree / "work.py").write_text("print(1)\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "work")
    (tree / "node_modules" / "pkg").mkdir(parents=True)
    worktree.mark_used(tree, time.time() - 2 * DAY)
    return path, tree


def test_worktree_round_covers_everyone_even_when_some_directories_fail(
    tmp_path, platform, seed, capsys
):
    node = make_daemon(tmp_path, api_url=platform.url)
    agent = daemon_module.RuntimeAgent(node, "claude", "relay-claude")
    before = employee(agent.root, seed, "alpha")
    path, tree = littered(agent.root, seed, "gamma")
    moved, moved_tree = littered(agent.root, seed, "moved")
    # .git 是空壳：本机的 Git 命令在里面必然出错。
    (agent.root / "broken" / ".git").mkdir(parents=True)
    (agent.root / "broken" / worktree.DIRECTORY).mkdir()
    (seed / "README.md").write_text("two\n")
    git(seed, "commit", "-q", "-am", "update")
    git(seed, "push", "-q", "origin", "main")
    # 不合规的和坏掉的都排在中间；moved 已经换走，不在名单里。
    platform.assign(["alpha", "../outside"], ["broken", "gamma"])

    agent.refresh_worktrees()

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    failed = [e["message"] for e in events if e["event"] == "worktree_refresh_failed"]
    assert len(failed) == 2 and failed[0] == "工作目录不在允许范围内"
    # 出错的前后两位，主干都更新到最新。
    assert [(p / "README.md").read_text() for p in (before, path)] == ["two\n", "two\n"]
    # 后面几步也照做：闲置的 worktree 收起、只留 .git；tmp/ 里的旧文件挪进过期区。
    assert (tree / ".git").is_file() and not (tree / "work.py").exists()
    assert not (path / "tmp" / "old.txt").exists()
    assert len(list((path / housekeeping.EXPIRED).rglob("old.txt"))) == 1
    # 换走的员工：只删重新装得回来的依赖，别的都不动。
    assert not (moved_tree / "node_modules").exists() and (moved_tree / "work.py").exists()
    assert (moved / "README.md").read_text() == "one\n" and (moved / "tmp" / "old.txt").exists()


# ---- 节点级清理 ----


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """节点清理会碰的几处都指到临时目录里（锁文件也是），返回按类型建实例的函数。"""
    (tmp_path / "system-tmp").mkdir()
    monkeypatch.setattr(nodecache.tempfile, "gettempdir", lambda: str(tmp_path / "system-tmp"))
    monkeypatch.setenv("GOCACHE", str(tmp_path / "go-build"))
    monkeypatch.setenv(nodecache.GO_CACHE_ENV, "0")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))

    def build(**config):
        node = make_daemon(tmp_path, home=str(tmp_path / "home"), **config)
        return daemon_module.RuntimeAgent(node, "claude", "relay-claude")

    return build


def leftovers(agent, tmp_path, days: float) -> list:
    """各处的残留各造一份，都是 days 天前的。"""
    workdir, tag = agent.root / "demo-bot", f"{days:g}"
    line = json.dumps({"type": "user", "cwd": str(workdir)}) + "\n"
    claude = agent.project_dir_for(workdir) / f"record-{tag}.jsonl"
    codex = tmp_path / f"codex-home/sessions/2026/11/0{tag}/rollout-{tag}.jsonl"
    draft = scratch.directory(agent.data_dir, workdir) / f"draft-{tag}"
    copy = session_state.directory(agent.data_dir, workdir) / STATE_DIR / "claude"
    copy = copy / SESSION.replace("1", tag[0])
    stage = agent.root / f".coreman-transfer-{tag}"
    for path in (claude, codex):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(line)
    for path in (draft, copy, stage):
        path.mkdir(parents=True)
        (path / "manifest.json").write_text("{}")
    made = [claude, codex, draft, copy, stage]
    for path in made:
        age(path, days)
    return made


def test_node_cleanup_removes_old_leftovers_from_every_place(machine, tmp_path):
    agent = machine()
    old, live = leftovers(agent, tmp_path, 8), leftovers(agent, tmp_path, 0)
    agent.clean_node()
    assert [path for path in old if path.exists()] == []
    assert [path for path in live if not path.exists()] == []


def test_node_cleanup_trims_the_build_cache_in_the_home_directory(machine, monkeypatch):
    agent = machine()
    for name in ("GOCACHE", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(nodecache.GO_CACHE_ENV, "0.00001")  # 约 10 KB
    where = "Library/Caches" if sys.platform == "darwin" else ".cache"
    shard = agent.home / where / "go-build" / "ab"
    shard.mkdir(parents=True)
    old, recent = shard / ("a" * 64 + "-d"), shard / ("b" * 64 + "-d")
    for entry in (old, recent):
        entry.write_bytes(b"x" * 64 * 1024)
    age(old, 8)
    agent.clean_node()
    assert not old.exists() and recent.exists()


def test_assistant_only_node_cleans_nothing(machine, tmp_path):
    agent = machine(assistant_only=True)
    old = leftovers(agent, tmp_path, 8)
    agent.clean_node()
    assert [path for path in old if not path.exists()] == []
