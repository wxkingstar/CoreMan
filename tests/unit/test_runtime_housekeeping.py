"""员工工作目录的定期清理（真实 git 仓库）：缓存、临时克隆、临时虚拟环境、tmp/。"""

import json
import os
import subprocess
import time

import pytest

from runtime_daemon import housekeeping, worktree
from runtime_daemon.agent import Agent

NOW = time.time()


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def identity(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{key}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{key}_EMAIL", "test@example.com")


@pytest.fixture
def bare(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("one\n")
    (seed / ".gitignore").write_text("node_modules/\n.next/\ndata/\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "init")
    path = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(path))
    return path


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root" / "bot"
    path.mkdir(parents=True)
    return path


def age(path, seconds):
    """把 path 及其下所有东西（含 .git）的修改时间拨回 seconds 秒前。"""
    stamp = NOW - seconds
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(parent, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp))


def clone(bare, target, *, deps=True):
    target.parent.mkdir(parents=True, exist_ok=True)
    git(target.parent, "clone", "-q", str(bare), str(target))
    if deps:
        (target / "node_modules" / "pkg").mkdir(parents=True)
        (target / "node_modules" / "pkg" / "index.js").write_text("x")
        (target / "web" / ".next" / "cache").mkdir(parents=True)
    return target


DAY = 24 * 3600


def test_idle_clone_loses_ignored_caches_but_keeps_other_ignored_data(root, bare):
    checkout = clone(bare, root / "tools" / "api")
    (checkout / "data").mkdir()
    (checkout / "data" / "keep.csv").write_text("x")
    (checkout / ".env").write_text("TOKEN=synthetic")
    fresh = clone(bare, root / "tools" / "web")
    age(checkout, 4 * DAY)
    assert housekeeping.tidy(root, NOW)["cache"] == 1
    assert not (checkout / "node_modules").exists()
    assert not (checkout / "web" / ".next").exists()
    # 被忽略但不是缓存的目录、.env 都留着；没闲置够的检出不动；目录修改时间还原（闲置计时不清零）。
    assert (checkout / "data" / "keep.csv").exists()
    assert (checkout / ".env").exists()
    assert (fresh / "node_modules").exists()
    assert checkout.stat().st_mtime == pytest.approx(NOW - 4 * DAY, abs=1)


def test_recent_git_activity_keeps_a_clone_in_use(root, bare):
    checkout = clone(bare, root / "tools" / "api")
    age(checkout, 4 * DAY)
    os.utime(checkout / ".git" / "index", (NOW, NOW))
    housekeeping.tidy(root, NOW)
    assert (checkout / "node_modules").exists()


def test_idle_pushed_scratch_clone_is_removed(root, bare):
    review = clone(bare, root / "review" / "api-pr12")
    hidden = clone(bare, root / ".review-t7", deps=False)
    task = clone(bare, root / ".coreman" / "t1692" / "api")
    kept = clone(bare, root / "review" / "api-pr13", deps=False)
    (kept / "notes.md").write_text("draft")
    for path in (review, hidden, task, kept):
        age(path, 15 * DAY)
    assert housekeeping.tidy(root, NOW)["clone"] == 3
    # 检查本身不刷新 index：留下的那个闲置计时不清零。
    assert (kept / ".git" / "index").stat().st_mtime == pytest.approx(NOW - 15 * DAY, abs=1)
    assert not review.exists() and not hidden.exists() and not task.exists()


@pytest.mark.parametrize("change", ["unpushed", "untracked", "ignored", "stash", "no-remote"])
def test_scratch_clone_with_anything_local_is_kept(root, bare, change):
    checkout = clone(bare, root / "review" / "api-pr12", deps=False)
    if change == "unpushed":
        (checkout / "a.txt").write_text("a")
        git(checkout, "add", ".")
        git(checkout, "commit", "-q", "-m", "local")
    elif change == "untracked":
        (checkout / "notes.md").write_text("draft")
    elif change == "ignored":
        (checkout / "data").mkdir()
        (checkout / "data" / "result.csv").write_text("x")
    elif change == "stash":
        (checkout / "README.md").write_text("changed\n")
        git(checkout, "stash", "-q")
    else:
        git(checkout, "remote", "remove", "origin")
    age(checkout, 15 * DAY)
    housekeeping.tidy(root, NOW)
    assert (checkout / ".git").is_dir()


def test_clone_outside_scratch_locations_only_loses_caches(root, bare):
    checkout = clone(bare, root / "repos" / "api")
    age(checkout, 30 * DAY)
    housekeeping.tidy(root, NOW)
    assert (checkout / ".git").is_dir()
    assert not (checkout / "node_modules").exists()


def test_workspace_repo_and_dev_mode_repos_are_left_to_worktree(root, bare):
    git(root.parent, "clone", "-q", str(bare), str(root), "--no-checkout")
    git(root, "checkout", "-q", "main")
    (root / "node_modules").mkdir()
    dev = clone(bare, root / "repos" / "web")
    (dev / worktree.DIRECTORY).mkdir()
    age(root, 30 * DAY)
    housekeeping.tidy(root, NOW)
    assert (root / "node_modules").exists()
    assert (dev / "node_modules").exists()


def test_self_made_worktrees_lose_caches_but_stay(root, bare):
    # 工作目录本身是仓库时往里走，找得到 AI 自己建在 .worktrees 下的 worktree。
    root.rmdir()
    git(root.parent, "clone", "-q", str(bare), str(root))
    tree = root / ".worktrees" / "feature"
    git(root, "worktree", "add", "-q", "-b", "feature", str(tree))
    (tree / "node_modules").mkdir()
    age(root, 30 * DAY)
    housekeeping.tidy(root, NOW)
    assert (tree / ".git").is_file()
    assert not (tree / "node_modules").exists()


def make_venv(path):
    (path / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
    (path / "pyvenv.cfg").write_text("home = /usr/bin\n")
    return path


def test_idle_venvs_in_scratch_places_are_removed(root):
    scratch = make_venv(root / "outputs" / "chart" / ".venv")
    hidden = make_venv(root / ".holiday" / ".layers-env")
    top = make_venv(root / ".venv")
    tool = make_venv(root / "tools" / "report" / ".venv")
    skill = make_venv(root / ".claude" / "skills" / "x" / ".venv")
    fresh = make_venv(root / "tmp" / "new" / ".venv")
    for path in (scratch, hidden, top, tool, skill):
        age(path, 8 * DAY)
    assert housekeeping.tidy(root, NOW)["venv"] == 2
    assert not scratch.exists() and not hidden.exists()
    # 工作目录根下、普通目录里、Agent 配置里的不动；刚装的不动。
    for path in (top, tool, skill, fresh):
        assert path.exists()


def test_old_tmp_entries_move_to_expired_then_get_purged(root):
    tmp = root / "tmp"
    (tmp / "old" / "deep").mkdir(parents=True)
    (tmp / "old" / "deep" / "a.png").write_text("x")
    (tmp / "old.zip").write_text("x")
    (tmp / "mixed").mkdir()
    (tmp / "mixed" / "old.txt").write_text("x")
    (tmp / "new.txt").write_text("x")
    for path in (tmp / "old", tmp / "old.zip", tmp / "mixed"):
        age(path, 8 * DAY)
    os.utime(tmp / "old.zip", (NOW - 8 * DAY, NOW - 8 * DAY))
    os.utime(tmp / "mixed" / "old.txt", (NOW, NOW))
    assert housekeeping.tidy(root, NOW)["tmp"] == 2
    assert sorted(p.name for p in tmp.iterdir()) == ["mixed", "new.txt"]
    expired = root / housekeeping.EXPIRED
    [batch] = list(expired.iterdir())
    assert (batch / "tmp" / "old" / "deep" / "a.png").exists()
    assert (batch / "tmp" / "old.zip").exists()

    housekeeping.tidy(root, NOW + 29 * DAY)
    assert batch.exists()
    housekeeping.tidy(root, NOW + 31 * DAY)
    assert not batch.exists()


def test_platform_and_agent_directories_are_not_walked(root, bare):
    for name in (".coreman-state", ".claude", ".coreman-worktrees"):
        clone(bare, root / name / "x" / "review" / "api")
        age(root / name, 30 * DAY)
    housekeeping.tidy(root, NOW)
    for name in (".coreman-state", ".claude", ".coreman-worktrees"):
        assert (root / name / "x" / "review" / "api" / "node_modules").exists()


def test_walk_budget_stops_early(root, bare, monkeypatch):
    monkeypatch.setattr(housekeeping, "WALK_LIMIT", 2)
    for name in "abcd":
        (root / name).mkdir()
    checkout = clone(bare, root / "z" / "api")
    age(checkout, 30 * DAY)
    housekeeping.tidy(root, NOW)
    assert (checkout / "node_modules").exists()


def make_agent(root, tmp_path):
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://coreman.example",
        token="synthetic-test-token-123456789",
        relay_id="test-relay",
    )


def test_agent_tidies_assigned_workspaces_unless_busy_or_syncing(tmp_path, bare):
    base = tmp_path / "nodes"
    mine, syncing = base / "mine", base / "syncing"
    checkouts = {}
    for path in (mine, syncing):
        path.mkdir(parents=True)
        checkouts[path.name] = clone(bare, path / "tools" / "api")
        age(checkouts[path.name], 4 * DAY)
    (syncing / ".coreman-workspace.json").write_text(json.dumps({"syncing": True}))
    agent = make_agent(base, tmp_path)
    with agent.lock:
        agent.tidy_workspaces(["mine", "syncing"])
    assert (checkouts["mine"] / "node_modules").exists()
    agent.tidy_workspaces(["mine", "syncing"])
    assert not (checkouts["mine"] / "node_modules").exists()
    assert (checkouts["syncing"] / "node_modules").exists()


def agent_tree(repo, name):
    tree = repo / ".claude" / "worktrees" / name
    git(repo, "worktree", "add", "-q", "-b", f"worktree-{name}", str(tree))
    (tree / "node_modules" / "pkg").mkdir(parents=True)
    (tree / "node_modules" / "pkg" / "index.js").write_text("x")
    return tree


def test_idle_subagent_worktrees_lose_caches_then_go_while_their_branches_stay(root, bare):
    repo = clone(bare, root / "repos" / "api", deps=False)
    done, dirty, recent = (agent_tree(repo, name) for name in ("done", "dirty", "recent"))
    (done / "fix.txt").write_text("x")
    git(done, "add", ".")
    git(done, "commit", "-q", "-m", "fix")
    (dirty / "draft.txt").write_text("x")
    for tree in (done, dirty):
        age(tree, 4 * DAY)
        age(repo / ".git" / "worktrees" / tree.name, 4 * DAY)
    counts = housekeeping.tidy(root, NOW)
    assert counts["clone"] == 1 and counts["cache"] == 1
    # 干净的拿掉，提交还在分支上；有没提交内容的只删缓存；刚用过的不动。
    assert not done.exists()
    assert git(repo, "log", "-1", "--format=%s", "worktree-done") == "fix"
    assert (dirty / "draft.txt").exists() and not (dirty / "node_modules").exists()
    assert (recent / "node_modules").exists()
