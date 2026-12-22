"""收起闲置的会话 worktree：判定只读、看不清楚的一律不收；收起后只留 `.git`，用到时原样回来。"""

import json
import subprocess
import sys
import threading
import time

import pytest

from runtime_daemon import parking, worktree
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.daemon import Daemon, RuntimeAgent
from tests.unit.runtime_delta_helpers import git

DAY = 24 * 3600


@pytest.fixture
def tree(tmp_path):
    repo = tmp_path / "bot"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    # 提交后 Git 会在后台跑自动维护，在 .git/objects 里建锁文件：和「什么都没动」的比对撞上。
    git(repo, "config", "maintenance.auto", "false")
    (repo / ".gitignore").write_text("node_modules/\ndata/\nlocal.db\n")
    (repo / "app.py").write_text("print(1)\n" * 2000)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    tree = worktree.ensure(repo, "s1")
    worktree.mark_used(tree, worktree.last_used(tree) - 2 * DAY)
    return tree


def snapshot(root):
    return {p: p.lstat().st_mtime_ns for p in root.rglob("*")}


def test_clean_idle_worktree_is_counted_and_nothing_is_touched(tree):
    git(tree, "commit", "-q", "--allow-empty", "-m", "only here, never pushed")
    (tree / "node_modules").mkdir()
    (tree / "node_modules/dep.js").write_text("x" * 50_000)
    before = snapshot(tree.parents[1])
    result = parking.judge(tree, set())
    assert result["keep"] is None and result["idle_days"] >= 2
    assert result["saves"] >= 60_000 and result["left"] == 0
    assert snapshot(tree.parents[1]) == before


def test_ignored_files_that_cannot_be_regenerated_are_not_part_of_the_savings(tree):
    """`git status` 不显示被忽略的文件：本地数据收起后也得留着。"""
    small = parking.judge(tree, set())["saves"]
    (tree / "local.db").write_text("x" * 100_000)
    (tree / "data").mkdir()
    (tree / "data/set.csv").write_text("x" * 100_000)
    result = parking.judge(tree, set())
    assert result["keep"] is None
    assert result["left"] == 2 and result["saves"] == small


def edit(tree):
    (tree / "app.py").write_text("changed\n")


def stage(tree):
    edit(tree)
    git(tree, "add", "app.py")


def add_file(tree):
    (tree / "new.py").write_text("new\n")


def hide(tree):
    git(tree, "update-index", "--assume-unchanged", "app.py")
    edit(tree)


def skip(tree):
    git(tree, "update-index", "--skip-worktree", "app.py")
    edit(tree)


def lfs(tree):
    """仓库用 LFS 存大文件（这里没有真的过滤器，只看属性）。"""
    (tree / ".gitattributes").write_text("*.bin filter=lfs\n")
    (tree / "big.bin").write_text("x")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "lfs")


def empty(tree):
    for name in git(tree, "ls-files").splitlines():
        (tree / name).unlink()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (edit, "changed"),
        (stage, "changed"),
        (add_file, "changed"),
        (hide, "hidden_changes"),
        (skip, "hidden_changes"),
        (lfs, "lfs"),
        (empty, "no_files"),
        (lambda t: (worktree.admin_dir(t) / "MERGE_HEAD").touch(), "git_in_progress"),
        (lambda t: (worktree.admin_dir(t) / "index").write_text("broken"), "unreadable"),
        (lambda t: worktree.mark_used(t), "in_use"),
    ],
)
def test_anything_that_could_be_lost_keeps_the_worktree(tree, change, reason):
    change(tree)
    result = parking.judge(tree, set())
    assert result["keep"] == reason and result["saves"] == 0


def test_worktree_with_a_process_inside_is_kept(tree):
    (tree / "sub").mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "print(flush=True); input()"],
        cwd=tree / "sub",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        child.stdout.readline()
        assert parking.judge(tree, parking.working_directories())["keep"] == "process"
    finally:
        child.communicate(b"\n")
    assert parking.judge(tree, parking.working_directories())["keep"] is None
    # 问不出有哪些进程时一个也不收。
    assert parking.judge(tree, None)["keep"] == "process"


def test_survey_covers_every_repository_and_prints_the_list(tree, capsys):
    root = tree.parents[1]
    assert [r["keep"] for r in parking.survey(root, set())["."]] == [None]
    assert parking.main([str(root)]) == 0
    shown = capsys.readouterr().out
    assert "1/1" in shown and "s1" in shown


def contents(tree):
    return {
        str(p.relative_to(tree)): (p.read_bytes(), p.stat().st_mode)
        for p in tree.rglob("*")
        if p.is_file() and p.name != ".git"
    }


def test_parked_worktree_comes_back_as_it_was_on_next_use(tree):
    """收起只留 `.git` 和找不回来的被忽略文件；没推送的提交、stash 都在，下次用到时一字不差。"""
    repo = tree.parents[1]
    (tree / "src/deep").mkdir(parents=True)
    (tree / "src/deep/run.sh").write_text("#!/bin/sh\n")
    (tree / "src/deep/run.sh").chmod(0o755)
    (tree / "src/link").symlink_to("deep/run.sh")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "never pushed")
    edit(tree)
    git(tree, "stash", "push", "-q")
    before, head = contents(tree), git(tree, "rev-parse", "HEAD")
    (tree / "local.db").write_text("only copy")
    (tree / "node_modules").mkdir()
    (tree / "node_modules/dep.js").write_text("x")
    used, touched = worktree.last_used(tree), tree.stat().st_mtime
    assert parking.park(repo, tree) > 0
    assert {p.name for p in tree.iterdir()} == {".git", "local.db"}
    assert worktree.unrestored(tree)
    assert worktree.last_used(tree) == used and tree.stat().st_mtime == touched
    # 清理再来几遍也不提前检出、不删；换机导出不当成「全删了」。
    worktree.refresh(repo)
    assert worktree.unrestored(tree) and not worktree.save_uncommitted(repo, tree)
    assert parking.park(repo, tree) is None

    assert worktree.ensure(repo, "s1") == tree
    assert contents(tree) == {**before, "local.db": (b"only copy", before["app.py"][1])}
    assert git(tree, "status", "--porcelain") == "" and git(tree, "rev-parse", "HEAD") == head
    assert (tree / "src/link").is_symlink()
    assert git(tree, "stash", "list")
    assert not (worktree.admin_dir(tree) / worktree.REBUILD_MARK).exists()


@pytest.mark.parametrize("change", [edit, stage, add_file, hide, skip, lfs, empty])
def test_park_leaves_a_worktree_with_anything_to_lose_alone(tree, change):
    change(tree)
    before = snapshot(tree)
    assert parking.park(tree.parents[1], tree) is None
    assert snapshot(tree) == before


def test_file_written_after_the_check_stops_the_parking(tree, monkeypatch):
    """判定完、删除前又有文件被改：改动留着，已经删掉的检出回来，不留标记。"""
    (tree / "aaa.py").write_text("first\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "two files")
    real = parking.split_ignored

    def late(target):
        edit(tree)
        return real(target)

    monkeypatch.setattr(parking, "split_ignored", late)
    assert parking.park(tree.parents[1], tree) is None
    assert (tree / "app.py").read_text() == "changed\n"
    assert (tree / "aaa.py").read_text() == "first\n"
    assert git(tree, "status", "--porcelain") == "M app.py"
    assert not (worktree.admin_dir(tree) / worktree.REBUILD_MARK).exists()


def test_parking_cut_short_is_completed_on_next_use(tree, monkeypatch):
    """删到一半进程没了：标记先写下了，下次用到时文件补齐。"""
    (tree / "zzz.py").write_text("last\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "two files")

    def killed(path):
        if path.name == "zzz.py" and not (tree / "app.py").exists():
            raise KeyboardInterrupt
        return real(path)

    real = parking.identity
    monkeypatch.setattr(parking, "identity", killed)
    with pytest.raises(KeyboardInterrupt):
        parking.park(tree.parents[1], tree)
    assert not (tree / "app.py").exists()
    worktree.ensure(tree.parents[1], "s1")
    assert (tree / "app.py").exists() and git(tree, "status", "--porcelain") == ""


def test_a_turn_starting_meanwhile_wins(tree):
    """新一轮拿着仓库锁记下了使用时间，等锁的收起看到就不收。"""
    repo = tree.parents[1]
    result = []
    with worktree.locked(repo):
        thread = threading.Thread(target=lambda: result.append(parking.park(repo, tree)))
        thread.start()
        time.sleep(0.2)
        worktree.mark_used(tree)
    thread.join()
    assert result == [None] and (tree / "app.py").exists()


def test_multi_repository_session_finds_its_worktrees_ready_every_turn(tree):
    """多仓库工作区续聊时 Agent 直接进记得的路径，不再叫 coreman-worktree：开轮就检出好。"""
    root = tree.parents[2]
    repo = tree.parents[1]
    parking.park(repo, tree)
    assert worktree.ensure(root, "other") == root and worktree.unrestored(tree)
    assert worktree.ensure(root, "s1") == root
    assert (tree / "app.py").exists()
    assert time.time() - worktree.last_used(tree) < 60
    # 检出不成就停在这里，不让 Agent 看到空目录。
    worktree.mark_used(tree, worktree.last_used(tree) - 2 * DAY)
    parking.park(repo, tree)
    lock = worktree.admin_dir(tree) / "index.lock"
    lock.touch()
    with pytest.raises(OperationError):
        worktree.ensure(root, "s1")
    lock.unlink()


@pytest.fixture
def node(tree, tmp_path):
    config = tmp_path / "data" / "config.json"
    config.parent.mkdir()
    values = {
        "workspace_root": str(tree.parents[2]),
        "api_url": "http://localhost",
        "node_token": "x" * 32,
        "home": str(tmp_path),
    }
    config.write_text(json.dumps(values))
    return Daemon(config)


def test_every_assigned_workspace_is_parked_unless_the_node_opts_out(node, tree, capsys):
    agent = RuntimeAgent(node, "claude", "r1")
    node.config["park_worktrees"] = False
    agent.park_worktrees(["bot"])
    assert (tree / "app.py").exists()
    del node.config["park_worktrees"]
    # 换机正占着操作锁：这次跳过。
    done = threading.Event()
    held = threading.Event()

    def switch():
        with agent.lock:
            held.set()
            done.wait(10)

    thread = threading.Thread(target=switch)
    thread.start()
    held.wait(10)
    agent.park_worktrees(["bot"])
    assert (tree / "app.py").exists()
    done.set()
    thread.join()
    # 分配里有一个目录用不了，不耽误别的。
    agent.park_worktrees(["../elsewhere", "bot"])
    assert not (tree / "app.py").exists()
    assert '"worktrees_parked", "count": 1' in capsys.readouterr().out


@pytest.mark.parametrize("why", ["turn", "live", "preview", "preview_state"])
def test_worktree_in_use_elsewhere_is_not_parked(node, tree, why):
    state = node.data_dir / "dev-preview" / "state.json"
    if why == "turn":
        node.task_info["t"] = {"session_id": "s1", "provider": "codex"}
    elif why == "live":
        node.live_table.ids = lambda: ["s1"]
    else:
        state.parent.mkdir()
        entry = {"running": True, "last_up": 0}
        state.write_text(
            json.dumps({"previews": {str(tree): entry}}) if why == "preview" else "broken"
        )
    agent = RuntimeAgent(node, "claude", "r1")
    agent.park_worktrees(["bot"])
    assert (tree / "app.py").exists()


def test_plain_agent_never_parks(tree, tmp_path):
    agent = Agent(
        root=tree.parents[2],
        api_url="http://localhost",
        token="x" * 32,
        relay_id="r1",
        home=tmp_path,
    )
    agent.park_worktrees(["bot"])
    assert (tree / "app.py").exists()
