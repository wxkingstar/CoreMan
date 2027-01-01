"""员工工作目录的定期清理（真实 git 仓库）：缓存、临时克隆、临时虚拟环境、tmp/。"""

import json
import os
import shutil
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
    # 新版 Git 提交、拉取之后会在后台自动整理仓库（建锁文件、重新打包），和用例抢着改同一个目录。
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for at, (key, value) in enumerate({"maintenance.auto": "false", "gc.auto": "0"}.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{at}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{at}", value)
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


def test_self_made_worktrees_lose_caches_then_go_when_clean(root, bare):
    # 工作目录本身是仓库时往里走，找得到 AI 自己建在 .worktrees 下的 worktree。
    root.rmdir()
    git(root.parent, "clone", "-q", str(bare), str(root))
    done, dirty = root / ".worktrees" / "feature", root / ".worktrees" / "draft"
    for tree in (done, dirty):
        git(root, "worktree", "add", "-q", "-b", tree.name, str(tree))
        (tree / "node_modules").mkdir()
    (done / "fix.txt").write_text("x")
    git(done, "add", ".")
    git(done, "commit", "-q", "-m", "fix")
    (dirty / "draft.txt").write_text("x")
    age(root, 30 * DAY)
    counts = housekeeping.tidy(root, NOW)
    assert counts["clone"] == 1
    # 干净的拿掉，提交还在分支上；有没提交内容的只删缓存。
    assert not done.exists()
    assert git(root, "log", "-1", "--format=%s", "feature") == "fix"
    assert (dirty / "draft.txt").exists() and not (dirty / "node_modules").exists()


def review_checkout(mirror, target, ref="refs/pull/1/head"):
    """评审员从节点评审镜像（裸仓库，在工作目录外）检出的 PR。"""
    if not git(mirror, "for-each-ref", ref):
        git(mirror, "update-ref", ref, "main")
    git(mirror, "worktree", "add", "-q", "--detach", str(target), ref)
    (target / "node_modules").mkdir()
    return target


def test_idle_review_checkouts_from_a_node_mirror_go(root, bare):
    done = review_checkout(bare, root / "review" / "web-pr1")
    local = review_checkout(bare, root / "review" / "web-pr2")
    (local / "fix.txt").write_text("x")
    git(local, "add", ".")
    git(local, "commit", "-q", "-m", "local only")
    recent = review_checkout(bare, root / "review" / "web-pr3")
    for tree in (done, local):
        age(tree, 4 * DAY)
        age(bare / "worktrees" / tree.name, 4 * DAY)
    counts = housekeeping.tidy(root, NOW)
    assert counts["clone"] == 1
    assert not done.exists() and not (bare / "worktrees" / done.name).exists()
    # HEAD 上有镜像里没有的提交：只删缓存；刚用过的不动。
    assert (local / "fix.txt").exists() and not (local / "node_modules").exists()
    assert (recent / "node_modules").exists()


def other_case(root):
    """同一个工作目录换个大小写的写法（节点配置里写的可以和盘上的不一样）。"""
    spelled = root.parent.with_name(root.parent.name.swapcase()) / root.name
    if not spelled.exists():
        pytest.skip("盘区分大小写")
    return spelled


def test_idle_review_checkouts_go_when_paths_differ_only_in_case(root, bare):
    configured = other_case(root)
    tree = review_checkout(bare, root / "review" / "web-pr1")
    git(bare, "config", "--unset", "core.ignorecase")
    age(tree, 4 * DAY)
    age(bare / "worktrees" / tree.name, 4 * DAY)
    assert housekeeping.tidy(configured, NOW)["clone"] == 1
    assert not tree.exists() and not (bare / "worktrees" / tree.name).exists()


def test_review_checkout_whose_mirror_is_gone_is_left_alone(root, bare, caplog):
    tree = review_checkout(bare, root / "review" / "web-pr1")
    shutil.rmtree(bare / "worktrees")
    age(tree, 30 * DAY)
    assert not any(housekeeping.tidy(root, NOW).values())
    assert (tree / "node_modules").exists()
    assert "cleanup failed" not in caplog.text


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


def test_directories_employees_name_with_the_platform_prefix_are_walked(root, bare):
    checkout = clone(bare, root / ".coreman-unit" / "review" / "api")
    age(checkout, 30 * DAY)
    housekeeping.tidy(root, NOW)
    assert not checkout.exists()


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


def test_idle_subagent_worktrees_go_when_paths_differ_only_in_case(root, bare):
    configured = other_case(root)
    repo = clone(bare, root / "repos" / "api", deps=False)
    tree = agent_tree(repo, "done")
    git(repo, "config", "--unset", "core.ignorecase")
    age(tree, 4 * DAY)
    age(repo / ".git" / "worktrees" / tree.name, 4 * DAY)
    assert housekeeping.tidy(configured, NOW)["clone"] == 1
    assert not tree.exists()


def expired(root):
    """过期区里这一轮挪进去的那一批（没有就是 None）。"""
    folder = root / housekeeping.EXPIRED
    if not folder.is_dir():
        return None
    [batch] = list(folder.iterdir())
    return batch


def test_task_directories_are_named_after_a_task_under_top_level_scratch_places(root, bare):
    for name in (
        ".coreman/t12",
        ".coreman/t12x",
        ".coreman/tools",
        "reports/T7-login-fix",
        "notes/t9",
        ".claude/t3",
        ".coreman-state/t4",
    ):
        (root / name).mkdir(parents=True)
    clone(bare, root / ".review" / "t5", deps=False)
    clone(bare, root / ".scratch-clone", deps=False)
    (root / ".scratch-clone" / "t6").mkdir()
    found = {(str(p.relative_to(root)), n) for p, n in housekeeping.task_dirs(root)}
    assert found == {(".coreman/t12", 12), ("reports/T7-login-fix", 7), (".review/t5", 5)}


def littered(bare, target):
    """一份推送干净、但留着没被跟踪的东西的克隆：依赖、探测脚本、被忽略的数据、装进来的技能。"""
    checkout = clone(bare, target)
    (checkout / "__pycache__").mkdir()
    (checkout / "__pycache__" / "probe.pyc").write_text("x")
    (checkout / "probe_test.py").write_text("assert True\n")
    (checkout / "data").mkdir()
    (checkout / "data" / "result.csv").write_text("x")
    (checkout / ".agents" / "skills" / "demo").mkdir(parents=True)
    (checkout / ".agents" / "skills" / "demo" / "SKILL.md").write_text("x")
    return checkout


def test_clone_of_a_closed_task_goes_and_its_untracked_files_are_set_aside(root, bare):
    done = littered(bare, root / ".coreman" / "t12" / "demo-api")
    report = littered(bare, root / "reports" / "t12-review" / "demo-web")
    running = littered(bare, root / ".coreman" / "t13" / "demo-api")
    just_closed = littered(bare, root / ".coreman" / "t14" / "demo-api")
    unknown = littered(bare, root / ".coreman" / "t15" / "demo-api")
    elsewhere = littered(bare, root / "review" / "demo-api")
    for path in (done, report, running, just_closed, unknown, elsewhere):
        age(path, 5 * DAY)
    closed = {12: NOW - 5 * DAY, 14: NOW - DAY}

    # 平台没说任务关了：没被跟踪的文件照旧拦着，一个都不删。
    assert housekeeping.tidy(root, NOW)["clone"] == 0
    assert (done / ".git").is_dir() and (done / "probe_test.py").exists()

    assert housekeeping.tidy(root, NOW, closed)["clone"] == 2
    assert not done.exists() and not report.exists()
    batch = expired(root)
    kept = batch / ".coreman" / "t12" / "demo-api"
    assert (kept / "probe_test.py").read_text() == "assert True\n"
    assert (kept / "data" / "result.csv").exists()
    assert (kept / ".agents" / "skills" / "demo" / "SKILL.md").exists()
    assert (batch / "reports" / "t12-review" / "demo-web" / "probe_test.py").exists()
    # 能重新生成的不留；克隆本身（.git 与被跟踪的文件）在远端，也不留。
    assert sorted(p.name for p in kept.iterdir()) == [".agents", "data", "probe_test.py"]
    # 任务还开着、刚关闭、平台查不到的，以及不在任务目录里的克隆：照旧。
    for path in (running, just_closed, unknown, elsewhere):
        assert (path / ".git").is_dir() and (path / "probe_test.py").exists()


@pytest.mark.parametrize(
    "change", ["unpushed", "stash", "modified", "no-remote", "large", "nested-repo"]
)
def test_clone_of_a_closed_task_with_work_not_on_the_remote_is_kept(
    root, bare, change, monkeypatch
):
    checkout = clone(bare, root / ".coreman" / "t12" / "demo-api", deps=False)
    if change == "unpushed":
        (checkout / "a.txt").write_text("a")
        git(checkout, "add", ".")
        git(checkout, "commit", "-q", "-m", "local")
    elif change == "stash":
        (checkout / "README.md").write_text("changed\n")
        git(checkout, "stash", "-q")
    elif change == "modified":
        (checkout / "README.md").write_text("changed\n")
    elif change == "no-remote":
        git(checkout, "remote", "remove", "origin")
    elif change == "large":
        monkeypatch.setattr(housekeeping, "TRASH_LIMIT", 10)
        (checkout / "export.bin").write_text("x" * 100)
    else:
        nested = checkout / "vendor"
        nested.mkdir()
        git(nested, "init", "-q", "-b", "main")
        (nested / "a.txt").write_text("a")
        git(nested, "add", ".")
        git(nested, "commit", "-q", "-m", "local")
    (checkout / "probe_test.py").write_text("assert True\n")
    age(checkout, 15 * DAY)
    counts = housekeeping.tidy(root, NOW, {12: NOW - 10 * DAY})
    assert counts["clone"] == 0
    # 克隆留着，里面没被跟踪的文件也没被挪走。
    assert (checkout / ".git").is_dir() and (checkout / "probe_test.py").exists()
    assert expired(root) is None


def test_bulky_leftovers_of_a_closed_task_expire_and_small_evidence_stays(root, bare, monkeypatch):
    monkeypatch.setattr(housekeeping, "BULK_BYTES", 1000)
    monkeypatch.setattr(housekeeping, "BULK_FILES", 5)
    big = "x" * 2000
    task = root / ".coreman" / "t12"
    for name in ("runtime/node_modules/pkg", "evidence", "pkg-store", "scripts/node_modules/pkg"):
        (task / name).mkdir(parents=True)
    (task / "demo-api-linux").write_text(big)
    (task / "runtime" / "server").write_text(big)
    (task / "runtime" / "node_modules" / "pkg" / "index.js").write_text("x")
    (task / "evidence" / "shot.png").write_text("x")
    (task / "evidence" / "run.log").write_text("x")
    (task / "notes.md").write_text("x")
    for n in range(6):
        (task / "pkg-store" / f"{n}.tgz").write_text("x")
    (task / "scripts" / "check.js").write_text("x")
    (task / "scripts" / "node_modules" / "pkg" / "index.js").write_text("x")
    # 目录里有克隆（还带着没推送的提交）：不整个挪，克隆留着，旁边的大文件照挪。
    work = clone(bare, task / "work" / "demo-api", deps=False)
    (work / "a.txt").write_text("a")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local")
    (task / "work" / "dump.bin").write_text(big)
    # 看得见的任务目录：克隆之外的文件多大都不动，工具生成的目录照删。
    report = root / "reports" / "t12-summary"
    (report / "node_modules" / "pkg").mkdir(parents=True)
    (report / "report.md").write_text("x")
    (report / "appendix.bin").write_text(big)
    # 任务还开着的任务目录。
    running = root / ".coreman" / "t13"
    (running / "node_modules").mkdir(parents=True)
    (running / "demo-api-linux").write_text(big)
    for path in (task, report, running):
        age(path, 5 * DAY)
    (task / "fresh.bin").write_text(big)

    counts = housekeeping.tidy(root, NOW, {12: NOW - 5 * DAY})

    assert counts["bulk"] == 4 and counts["cache"] == 2 and counts["clone"] == 0
    left = sorted(str(p.relative_to(task)) for p in task.rglob("*") if ".git" not in p.parts)
    assert left == [
        "evidence",
        "evidence/run.log",
        "evidence/shot.png",
        "fresh.bin",
        "notes.md",
        "scripts",
        "scripts/check.js",
        "work",
        "work/demo-api",
        "work/demo-api/.gitignore",
        "work/demo-api/README.md",
        "work/demo-api/a.txt",
    ]
    moved = expired(root) / ".coreman" / "t12"
    assert sorted(p.name for p in moved.iterdir()) == [
        "demo-api-linux",
        "pkg-store",
        "runtime",
        "work",
    ]
    assert (moved / "runtime" / "server").exists() and (moved / "work" / "dump.bin").exists()
    assert sorted(p.name for p in report.iterdir()) == ["appendix.bin", "report.md"]
    assert (running / "demo-api-linux").exists() and (running / "node_modules").exists()


def test_agent_asks_the_platform_which_tasks_are_closed(tmp_path, bare, monkeypatch):
    from runtime_daemon.agent import OperationError

    base = tmp_path / "nodes"
    checkout = littered(bare, base / "mine" / ".coreman" / "t12" / "demo-api")
    (base / "mine" / "reports" / "t30").mkdir(parents=True)
    age(checkout, 5 * DAY)
    agent = make_agent(base, tmp_path)
    asked = []

    def refuse(endpoint, body):
        asked.append((endpoint, body))
        raise OperationError("上报失败（HTTP 404）")

    # 平台没有这个接口：照旧规矩清，克隆留着。
    monkeypatch.setattr(agent, "report", refuse)
    agent.tidy_workspaces(["mine"])
    assert asked == [("workspaces/closed-tasks", {"numbers": [12, 30]})]
    assert (checkout / ".git").is_dir()

    answer = {"code": 0, "data": {"closed": {"12": time.time() - 5 * DAY}}}
    monkeypatch.setattr(agent, "report", lambda endpoint, body: answer)
    agent.tidy_workspaces(["mine"])
    assert not checkout.exists()


def broken_tree(repo, name):
    """换机带过来的子代理 worktree：目录还在，主仓库里它的元数据目录没了。"""
    tree = agent_tree(repo, name)
    shutil.rmtree(repo / ".git" / "worktrees" / name)
    return tree


def test_broken_subagent_worktree_goes_and_content_outside_history_is_set_aside(root, bare):
    repo = clone(bare, root / "repos" / "api", deps=False)
    tree = agent_tree(repo, "moved")
    (tree / "fix.txt").write_text("committed\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "fix")
    shutil.rmtree(repo / ".git" / "worktrees" / "moved")
    (tree / "README.md").write_text("edited\n")
    (tree / "notes.md").write_text("draft\n")
    (tree / "data").mkdir()
    (tree / "data" / "result.csv").write_text("x")
    recent = broken_tree(repo, "recent")
    (recent / "notes.md").write_text("draft\n")
    age(tree, 4 * DAY)

    assert housekeeping.tidy(root, NOW)["clone"] == 1

    assert not tree.exists()
    kept = expired(root) / "repos" / "api" / ".claude" / "worktrees" / "moved"
    # 历史里没有的才留：改了没提交的、没被跟踪的、被忽略的；提交过的在分支上，依赖能重装。
    assert sorted(str(p.relative_to(kept)) for p in kept.rglob("*") if p.is_file()) == [
        "README.md",
        "data/result.csv",
        "notes.md",
    ]
    assert (kept / "README.md").read_text() == "edited\n"
    assert git(repo, "show", "worktree-moved:fix.txt") == "committed"
    # 刚落位的不动。
    assert (recent / "notes.md").exists() and (recent / "node_modules").exists()


@pytest.mark.parametrize("case", ["large", "nested-repo", "no-repository", "unreadable-history"])
def test_broken_subagent_worktree_that_cannot_be_checked_is_kept(root, bare, case, monkeypatch):
    repo = clone(bare, root / "repos" / "api", deps=False)
    tree = broken_tree(repo, "moved")
    (tree / "notes.md").write_text("x" * 100)
    if case == "large":
        monkeypatch.setattr(housekeeping, "TRASH_LIMIT", 10)
    elif case == "nested-repo":
        nested = tree / "vendor"
        nested.mkdir()
        git(nested, "init", "-q", "-b", "main")
    elif case == "no-repository":
        # 所在目录不是仓库：没有历史可以核对。
        shutil.move(tree, root / ".claude" / "worktrees" / "moved")
        tree = root / ".claude" / "worktrees" / "moved"
    else:
        (repo / ".git" / "HEAD").write_text("broken\n")
    age(tree, 30 * DAY)
    counts = housekeeping.tidy(root, NOW)
    assert counts["clone"] == 0
    assert (tree / "notes.md").exists() and (tree / "README.md").exists()
    assert expired(root) is None


def test_task_clone_inside_the_workspace_git_directory_follows_the_closed_task_rule(root, bare):
    root.rmdir()
    git(root.parent, "clone", "-q", str(bare), str(root))
    done = littered(bare, root / ".git" / "t12-source.ab12")
    running = littered(bare, root / ".git" / "t13-source.cd34")
    unpushed = clone(bare, root / ".git" / "t12-fix", deps=False)
    (unpushed / "a.txt").write_text("a")
    git(unpushed, "add", ".")
    git(unpushed, "commit", "-q", "-m", "local")
    for path in (done, running, unpushed):
        age(path, 5 * DAY)
    found = {(p.name, n) for p, n in housekeeping.task_dirs(root)}
    assert found == {("t12-source.ab12", 12), ("t13-source.cd34", 13), ("t12-fix", 12)}

    # 平台没说任务关了：`.git` 里的照旧不看。
    assert housekeeping.tidy(root, NOW)["clone"] == 0
    assert (done / ".git").is_dir()

    assert housekeeping.tidy(root, NOW, {12: NOW - 5 * DAY})["clone"] == 1
    assert not done.exists()
    assert (expired(root) / ".git" / "t12-source.ab12" / "probe_test.py").exists()
    # 任务还开着的、有没推送提交的留着；主仓库自己没受影响。
    assert (running / ".git").is_dir() and (running / "probe_test.py").exists()
    assert (unpushed / ".git").is_dir() and (unpushed / "a.txt").exists()
    git(root, "fsck", "--full")
    assert git(root, "status", "--porcelain") == ""


def packed_twice(path, object_format="sha1", midx=None, cruft=False):
    """对象库里有两个对象完全相同、内容不同（压缩级别不一样）的包；返回 (旧包, 新包)。
    midx："old" 多包索引只管旧包，"both" 两个都管。cruft：另有一个装无主对象的包。"""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main", f"--object-format={object_format}")
    (path / "README.md").write_text("one\n" * 200)
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "init")
    if cruft:
        (path / "stray.txt").write_text("stray\n")
        git(path, "hash-object", "-w", "stray.txt")
        (path / "stray.txt").unlink()
    git(path, "repack", "-a", "-d", "-q", *(["--cruft"] if cruft else []))
    folder = path / ".git" / "objects" / "pack"
    [old] = [p for p in folder.glob("*.pack") if not p.with_suffix(".mtimes").exists()]
    if midx == "old":
        git(path, "multi-pack-index", "write")
    git(path, "-c", "core.compression=0", "-c", "pack.compression=0", "repack", "-a", "-F", "-q")
    [new] = [p for p in folder.glob("*.pack") if p != old and not p.with_suffix(".mtimes").exists()]
    if midx == "both":
        git(path, "multi-pack-index", "write")
    return old, new


def age_pack(pack, seconds):
    for path in pack.parent.glob(pack.stem + ".*"):
        os.utime(path, (NOW - seconds, NOW - seconds))


def age_midx(repo, seconds):
    os.utime(repo / ".git" / "objects" / "pack" / "multi-pack-index", (NOW - seconds,) * 2)


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
def test_duplicate_pack_is_set_aside_and_every_object_stays(root, object_format):
    # 多仓库工作区里的一个仓库。
    repo = root / "repos" / "api"
    old, new = packed_twice(repo, object_format)
    age_pack(old, 9 * DAY)
    age_pack(new, 5 * DAY)
    objects = git(repo, "rev-list", "--objects", "--all")

    assert housekeeping.tidy(root, NOW)["pack"] == 1

    assert new.exists() and new.with_suffix(".idx").exists()
    assert not old.exists() and not old.with_suffix(".idx").exists()
    moved = expired(root) / "repos" / "api" / ".git" / "objects" / "pack"
    assert (moved / old.name).exists() and (moved / old.with_suffix(".idx").name).exists()
    git(repo, "fsck", "--full")
    assert git(repo, "rev-list", "--objects", "--all") == objects
    assert git(repo, "show", "HEAD:README.md") == ("one\n" * 200).strip()
    assert housekeeping.tidy(root, NOW)["pack"] == 0


@pytest.mark.parametrize(
    "case",
    ["fresh", "kept", "different", "fresh-multi-pack-index", "gc-running", "maintenance-running"],
)
def test_packs_that_are_not_plain_idle_duplicates_stay(root, case):
    root.rmdir()
    old, new = packed_twice(root)
    if case == "different":
        # 第二个包只有后来的对象：不是重复。
        new.unlink()
        new.with_suffix(".idx").unlink()
        (root / "more.txt").write_text("more\n")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "more")
        git(root, "repack", "-q")
        [new] = [p for p in old.parent.glob("*.pack") if p != old]
    elif case == "kept":
        old.with_suffix(".keep").write_text("")
    elif case == "fresh-multi-pack-index":
        git(root, "multi-pack-index", "write")
    elif case == "gc-running":
        (root / ".git" / "gc.pid").write_text("1 host\n")
    elif case == "maintenance-running":
        (root / ".git" / "objects" / "maintenance.lock").write_text("")
    age_pack(old, 9 * DAY)
    if case != "fresh":
        age_pack(new, 5 * DAY)
    assert housekeeping.tidy(root, NOW)["pack"] == 0
    assert old.exists() and new.exists()
    assert expired(root) is None


def test_duplicate_pack_under_a_multi_pack_index_goes_after_the_index_lets_go_of_it(root):
    repo = root / "repos" / "api"
    old, new = packed_twice(repo, cruft=True)
    [cruft] = [p.with_suffix(".pack") for p in old.parent.glob("*.mtimes")]
    (root / "stray.txt").write_text("stray\n")
    stray = git(repo, "hash-object", str(root / "stray.txt"))
    (root / "stray.txt").unlink()
    # 再来一个只有后来对象的小包，四个包都归多包索引管。
    (repo / "more.txt").write_text("more\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "more")
    git(repo, "repack", "-q")
    [small] = [p for p in old.parent.glob("*.pack") if p not in (old, new, cruft)]
    git(repo, "multi-pack-index", "write")
    use = housekeeping.midx_use(old.parent)
    # 索引把重复的对象全指到其中一个包上，另一个一个都没被指到。
    unused, used = sorted((old, new), key=lambda p: use[p.with_suffix(".idx").name])
    assert use[unused.with_suffix(".idx").name] == 0 and use[used.with_suffix(".idx").name] > 0
    for pack in (old, new, small, cruft):
        age_pack(pack, 5 * DAY)
    age_midx(repo, 5 * DAY)
    objects = git(repo, "rev-list", "--objects", "--all")

    assert housekeeping.tidy(root, NOW)["pack"] == 1

    assert used.exists() and small.exists() and cruft.exists() and not unused.exists()
    moved = expired(root) / "repos" / "api" / ".git" / "objects" / "pack"
    assert (moved / unused.name).exists() and (moved / unused.with_suffix(".idx").name).exists()
    # 索引只是不再管挪走的那个包，别的照旧；对象一个不少。
    assert set(housekeeping.midx_use(old.parent)) == {
        p.with_suffix(".idx").name for p in (used, small, cruft)
    }
    git(repo, "cat-file", "-e", stray)
    git(repo, "multi-pack-index", "verify")
    git(repo, "fsck", "--full")
    assert git(repo, "rev-list", "--objects", "--all") == objects


def test_duplicate_pack_outside_the_multi_pack_index_goes_and_the_index_is_untouched(root):
    root.rmdir()
    old, new = packed_twice(root, midx="old")
    index = old.parent / "multi-pack-index"
    assert set(housekeeping.midx_use(old.parent)) == {old.with_suffix(".idx").name}
    age_pack(old, 9 * DAY)
    age_pack(new, 5 * DAY)
    age_midx(root, 9 * DAY)
    before = index.read_bytes()

    assert housekeeping.tidy(root, NOW)["pack"] == 1

    # 留下的是索引指着的旧包，不是最新的那个。
    assert old.exists() and not new.exists()
    assert index.read_bytes() == before
    assert index.stat().st_mtime == pytest.approx(NOW - 9 * DAY, abs=1)
    git(root, "multi-pack-index", "verify")
    git(root, "fsck", "--full")


@pytest.mark.parametrize(
    "case",
    ["kept", "promisor", "bitmap", "incremental", "locked", "unreadable", "split", "write-fails"],
)
def test_duplicate_packs_under_a_multi_pack_index_stay_when_it_is_not_safe(root, case, monkeypatch):
    root.rmdir()
    old, new = packed_twice(root, midx="both")
    folder = old.parent
    index = folder / "multi-pack-index"
    use = housekeeping.midx_use(folder)
    unused = min((old, new), key=lambda p: use[p.with_suffix(".idx").name])
    if case == "kept":
        unused.with_suffix(".keep").write_text("")
    elif case == "promisor":
        unused.with_suffix(".promisor").write_text("")
    elif case == "bitmap":
        (folder / "multi-pack-index-0123.bitmap").write_text("x")
    elif case == "incremental":
        (folder / "multi-pack-index.d").mkdir()
    elif case == "locked":
        (folder / "multi-pack-index.lock").write_text("")
    elif case == "unreadable":
        index.chmod(0o644)
        index.write_bytes(b"MIDX\x02" + index.read_bytes()[5:])
    elif case == "split":
        # 两个包都有对象被索引指着：哪个都不能挪。
        monkeypatch.setattr(housekeeping, "midx_use", lambda _: dict.fromkeys(use, 1))
    else:
        monkeypatch.setattr(housekeeping, "rewrite_midx", lambda repo, names: False)
    age_pack(old, 9 * DAY)
    age_pack(new, 5 * DAY)
    age_midx(root, 5 * DAY)
    before = index.read_bytes()
    assert housekeeping.tidy(root, NOW)["pack"] == 0
    assert old.exists() and new.exists()
    assert index.read_bytes() == before
    assert expired(root) is None


def test_old_tmp_entries_in_session_worktrees_expire(root, bare):
    clone(bare, root / "repos/api", deps=False)
    tree = worktree.ensure(root / "repos/api", "s1")
    (tree / "tmp/kept").mkdir(parents=True)
    (tree / "tmp/kept/note.md").write_text("x")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "tracked tmp")
    for name in ("old", "new"):
        (tree / "tmp" / name).mkdir()
        (tree / "tmp" / name / "a.png").write_text("x")
    for name in ("old", "kept"):
        age(tree / "tmp" / name, 8 * DAY)
    assert housekeeping.tidy(root, NOW)["tmp"] == 1
    assert sorted(p.name for p in (tree / "tmp").iterdir()) == ["kept", "new"]
    [batch] = (root / housekeeping.EXPIRED).iterdir()
    assert (batch / tree.relative_to(root) / "tmp/old/a.png").exists()


@pytest.fixture
def leftovers(root, monkeypatch):
    """换机快照放回之后的仓库：对象库里大半是没有引用的旧内容。返回 (仓库, 旧内容, 分离 HEAD 的
    worktree 里才有的提交)。"""
    monkeypatch.setattr(housekeeping, "GARBAGE_BYTES", 100_000)
    repo = root / "repos/api"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("one\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    tree = worktree.ensure(repo, "s1")
    git(tree, "switch", "-q", "--detach")
    git(tree, "commit", "-q", "--allow-empty", "-m", "only here")
    (tree / "video.mp4").write_bytes(os.urandom(400_000))
    assert worktree.save_uncommitted(repo, tree)
    ref = f"{worktree.UNCOMMITTED_REF}/s1"
    blob = git(repo, "rev-parse", f"{ref}:video.mp4")
    (tree / "video.mp4").unlink()
    git(repo, "repack", "-a", "-d", "-q")
    git(repo, "update-ref", "-d", ref)
    return repo, blob, git(tree, "rev-parse", "HEAD")


def has(repo, name):
    return (
        subprocess.run(["git", "cat-file", "-e", name], cwd=repo, capture_output=True).returncode
        == 0
    )


def test_snapshots_left_in_the_object_store_go_after_two_weeks(root, leftovers):
    repo, blob, commit = leftovers
    assert housekeeping.tidy(root, NOW)["gc"] == 1
    # 不满两周：先留着，期间也不反复重新打包。
    assert has(repo, blob)
    assert housekeeping.tidy(root, NOW + 10 * DAY)["gc"] == 0
    assert housekeeping.tidy(root, NOW + 16 * DAY)["gc"] == 1
    assert not has(repo, blob) and has(repo, commit)
    git(repo, "fsck", "--full")
    assert housekeeping.tidy(root, NOW + 32 * DAY)["gc"] == 0


@pytest.mark.parametrize("case", ["healthy", "small", "running", "borrowed", "partial", "old-git"])
def test_object_store_that_should_not_be_repacked_is_left_alone(root, leftovers, case, monkeypatch):
    repo, blob, _ = leftovers
    if case == "healthy":
        git(repo, "update-ref", "refs/tags/video", blob)
    elif case == "small":
        monkeypatch.setattr(housekeeping, "GARBAGE_BYTES", 10**6)
    elif case == "running":
        (repo / ".git/gc.pid").write_text("1 host")
    elif case == "borrowed":
        git(root, "clone", "-q", "--shared", str(repo), str(root / "copy"))
    elif case == "partial":
        [pack] = (repo / ".git/objects/pack").glob("*.pack")
        pack.with_suffix(".promisor").touch()
    else:
        real = housekeeping.git
        monkeypatch.setattr(
            housekeeping,
            "git",
            lambda where, *args, **kw: (
                "git version 2.34.1" if args == ("version",) else real(where, *args, **kw)
            ),
        )
    packs = sorted((repo / ".git/objects/pack").iterdir())
    assert housekeeping.tidy(root, NOW + 30 * DAY)["gc"] == 0
    assert sorted((repo / ".git/objects/pack").iterdir()) == packs and has(repo, blob)


def test_tracked_files_under_the_workspace_tmp_stay(root):
    """仓库里提交过 tmp/ 下的文件：挪走就成了没提交的改动，主检出从此不再快进。"""
    git(root, "init", "-q", "-b", "main")
    (root / "tmp").mkdir()
    for name in ("kept.json", "old.json"):
        (root / "tmp" / name).write_text("{}")
    git(root, "add", "tmp/kept.json")
    git(root, "commit", "-q", "-m", "tracked tmp")
    age(root / "tmp", 8 * DAY)
    assert housekeeping.tidy(root, NOW)["tmp"] == 1
    assert [p.name for p in (root / "tmp").iterdir()] == ["kept.json"]
