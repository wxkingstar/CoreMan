"""定期清理碰到看不完、读不了、挪不动的东西：没核对完的整个留着，一处出错不耽误别处。"""

import errno
import json
import os
import secrets
import subprocess
import time

import pytest

from runtime_daemon import housekeeping, retire
from runtime_daemon.agent import Agent
from tests.unit import test_runtime_housekeeping as samples
from tests.unit.test_runtime_housekeeping import DAY, NOW, age, agent_tree, clone, expired, git

identity, bare, root = samples.identity, samples.bare, samples.root

# ---- 失效的子代理 worktree：没核对完 ----


class Clock:
    """清理用的时钟：可以往前拨，别的照旧。"""

    def __init__(self):
        self.ahead = 0.0

    def monotonic(self):
        return time.monotonic() + self.ahead

    def __getattr__(self, name):
        return getattr(time, name)


def interrupt(patch, tree, case):
    """让核对在某一步停下来。"""
    run, popen, clock = subprocess.run, subprocess.Popen, Clock()

    def hashing(args, **kwargs):
        if "hash-object" not in args:
            return run(args, **kwargs)
        if case == "hashing-times-out":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        done = run(args, **kwargs)
        done.stdout = done.stdout.split(b"\n", 1)[0]
        return done

    def history(args, **kwargs):
        if "rev-list" not in args:
            return popen(args, **kwargs)
        if case == "history-cannot-be-read":
            raise OSError(errno.EAGAIN, "no more processes")
        clock.ahead = 3600.0
        return popen(args, **kwargs)

    if case == "time-is-up":
        patch.setattr(housekeeping, "WALK_SECONDS", -1.0)
    elif case == "too-many-files":
        patch.setattr(housekeeping, "SCAN_LIMIT", 1)
    elif case == "unreadable-folder":
        (tree / "private").chmod(0)
    elif case.startswith("hashing"):
        patch.setattr(subprocess, "run", hashing)
    else:
        patch.setattr(housekeeping, "time", clock)
        patch.setattr(subprocess, "Popen", history)


@pytest.mark.parametrize(
    "case",
    [
        "time-is-up",
        "too-many-files",
        pytest.param(
            "unreadable-folder",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root 读得了 0000 权限的目录"),
        ),
        "hashing-times-out",
        "hashing-stops-halfway",
        "history-cannot-be-read",
        "history-takes-too-long",
    ],
)
def test_broken_subagent_worktree_stays_whole_until_a_check_finishes(root, bare, case, monkeypatch):
    repo = clone(bare, root / "repos" / "api", deps=False)
    tree = samples.broken_tree(repo, "moved")
    (tree / "notes.md").write_text("draft\n")
    (tree / "private").mkdir()
    (tree / "private" / "plan.md").write_text("plan\n")
    age(tree, 30 * DAY)

    try:
        with monkeypatch.context() as patch:
            interrupt(patch, tree, case)
            counts = housekeeping.tidy(root, NOW)
    finally:
        if (tree / "private").is_dir():
            (tree / "private").chmod(0o755)

    assert counts["clone"] == 0
    assert (tree / "notes.md").read_text() == "draft\n"
    assert (tree / "private" / "plan.md").exists() and (tree / "README.md").exists()
    assert expired(root) is None

    # 下一轮核对得完：历史里没有的留底，其余删掉。
    assert housekeeping.tidy(root, NOW)["clone"] == 1
    assert not tree.exists()
    kept = expired(root) / "repos" / "api" / ".claude" / "worktrees" / "moved"
    assert (kept / "notes.md").exists() and (kept / "private" / "plan.md").exists()


# ---- tmp/ ----


def test_tmp_folder_too_big_to_look_through_counts_as_in_use(root, monkeypatch):
    big = root / "tmp" / "big"
    (big / "deep").mkdir(parents=True)
    for number in range(10):
        (big / f"{number}.txt").write_text("x")
    fresh = big / "deep" / "fresh.txt"
    fresh.write_text("x")
    age(big, 8 * DAY)
    os.utime(fresh, (NOW, NOW))

    with monkeypatch.context() as patch:
        patch.setattr(housekeeping, "WALK_LIMIT", 5)
        assert housekeeping.tidy(root, NOW)["tmp"] == 0
    assert fresh.exists() and len(list(big.iterdir())) == 11

    age(big, 8 * DAY)
    assert housekeeping.tidy(root, NOW)["tmp"] == 1
    assert not big.exists()


# ---- 一处出错，别处照常 ----


@pytest.fixture
def stuck(monkeypatch):
    """放进来的路径改名会失败（设备忙），别的照常。"""
    paths, rename = set(), os.rename

    def guarded(source, target, **kwargs):
        if os.fspath(source) in {os.fspath(p) for p in paths}:
            raise OSError(errno.EBUSY, "busy")
        return rename(source, target, **kwargs)

    monkeypatch.setattr(os, "rename", guarded)
    return paths


def old_tmp(root, name="old.txt"):
    path = root / "tmp" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("x")
    os.utime(path, (NOW - 8 * DAY,) * 2)
    return path


def test_clone_git_cannot_read_does_not_hold_up_the_rest(root, bare):
    broken, good = (clone(bare, root / "review" / name) for name in ("a-broken", "b-good"))
    (broken / ".git" / "HEAD").write_text("broken\n")
    for path in (broken, good):
        age(path, 15 * DAY)
    leftover = old_tmp(root)

    counts = housekeeping.tidy(root, NOW)

    assert counts["clone"] == 1 and counts["tmp"] == 1
    assert (broken / "node_modules").exists() and (broken / "README.md").exists()
    assert not good.exists() and not leftover.exists()


def test_subagent_worktree_git_cannot_read_does_not_hold_up_the_rest(root, bare):
    repo = clone(bare, root / "repos" / "api", deps=False)
    broken, good = (agent_tree(repo, name) for name in ("a-broken", "b-good"))
    records = repo / ".git" / "worktrees"
    (records / "a-broken" / "HEAD").write_text("broken\n")
    for tree in (broken, good):
        age(tree, 4 * DAY)
        age(records / tree.name, 4 * DAY)
    leftover = old_tmp(root)

    counts = housekeeping.tidy(root, NOW)

    assert counts["clone"] == 1 and counts["tmp"] == 1
    assert (broken / "README.md").exists()
    assert not good.exists() and not leftover.exists()


def test_task_leftover_that_cannot_be_moved_does_not_hold_up_the_rest(root, stuck, monkeypatch):
    monkeypatch.setattr(housekeeping, "BULK_BYTES", 1000)
    folder = root / ".coreman" / "t12"
    folder.mkdir(parents=True)
    held, moved = folder / "a.bin", folder / "b.bin"
    for path in (held, moved):
        path.write_bytes(b"x" * 2000)
    age(folder, 5 * DAY)
    leftover = old_tmp(root)
    stuck.add(held)

    counts = housekeeping.tidy(root, NOW, {12: NOW - 5 * DAY})

    assert counts["bulk"] == 1 and counts["tmp"] == 1
    assert held.exists() and not moved.exists() and not leftover.exists()
    assert (expired(root) / ".coreman" / "t12" / "b.bin").exists()


def test_duplicate_pack_that_cannot_be_moved_does_not_hold_up_the_rest(root, stuck):
    olds = {}
    for name in ("a-held", "b-moved"):
        old, new = samples.packed_twice(root / "repos" / name)
        samples.age_pack(old, 9 * DAY)
        samples.age_pack(new, 5 * DAY)
        olds[name] = old
    leftover = old_tmp(root)
    stuck.add(olds["a-held"])

    counts = housekeeping.tidy(root, NOW)

    assert counts["pack"] == 1 and counts["tmp"] == 1
    assert olds["a-held"].exists() and not olds["b-moved"].exists() and not leftover.exists()
    git(root / "repos" / "a-held", "fsck", "--full")


def test_tmp_entry_that_cannot_be_moved_does_not_hold_up_the_rest(root, stuck):
    held, moved = old_tmp(root, "a.txt"), old_tmp(root, "b.txt")
    stuck.add(held)

    assert housekeeping.tidy(root, NOW)["tmp"] == 1

    assert held.exists() and not moved.exists()
    assert (expired(root) / "tmp" / "b.txt").exists()


def test_employee_directory_that_fails_does_not_hold_up_the_next_one(tmp_path, capsys):
    base = tmp_path / "nodes"
    names = ("first", "second")
    olds = {}
    for name in names:
        (base / name).mkdir(parents=True)
        olds[name] = old_tmp(base / name)
    # 过期区的位置被一个同名文件占着，旧文件挪不进去。
    (base / "first" / housekeeping.EXPIRED).write_text("x")
    agent = samples.make_agent(base, tmp_path)

    agent.tidy_workspaces(list(names))

    assert olds["first"].exists() and not olds["second"].exists()
    [event] = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert event == {"event": "workspace_cleanup_failed", "error": "NotADirectoryError"}
    # 操作锁还了回去，换机、保存文件不会一直等着。
    assert agent.lock.acquire(blocking=False)
    agent.lock.release()


# ---- 换走之后留下的旧副本 ----


@pytest.fixture
def left(tmp_path):
    """一台节点和上面一份员工换走之后留下的旧副本。"""
    base = tmp_path / "workspaces"
    copy = base / "one"
    copy.mkdir(parents=True)
    (copy / ".coreman-workspace.json").write_text(
        json.dumps({"bot_id": "b1", "origin": "platform"})
    )
    agent = Agent(
        root=base,
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
    )
    return agent, copy


def leave(agent, stage):
    return agent.dispatch(
        {
            "type": "workspace-retire",
            "working_dir": "one",
            "bot_id": "b1",
            "stage": stage,
            "left_at": time.time(),
        }
    )


def test_entry_that_cannot_be_moved_does_not_stop_slimming_an_old_copy(left, monkeypatch):
    agent, copy = left
    entries = [copy / f"{name}.csv" for name in "abcd"]
    for path in entries:
        path.write_text("x")
    held, rename = [], os.rename

    def guarded(source, target, **kwargs):
        # 目录的列举顺序不固定：不管先轮到哪两个，头两个挪不动。
        if source in entries and len(held) < 2:
            held.append(source)
            raise OSError(errno.EBUSY, "busy")
        return rename(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", guarded)
        result = leave(agent, "slim")

    assert result["done"] is True and result["moved"] == 2
    assert set(copy.glob("*.csv")) == set(held)
    assert leave(agent, "slim")["moved"] == 2
    assert not list(copy.glob("*.csv"))


def test_leftover_that_cannot_be_deleted_does_not_keep_the_others(left, monkeypatch):
    agent, _copy = left
    folder = retire.retired_dir(agent.root)
    for _ in range(3):
        (folder / secrets.token_hex(16)).write_text("x")
    held, unlink = [], os.unlink

    def guarded(path, **kwargs):
        # 不管先轮到哪一个，第一个删不掉。
        if os.path.dirname(os.fspath(path)) == str(folder) and path not in held:
            if not held:
                held.append(path)
                raise OSError(errno.EBUSY, "busy")
        return unlink(path, **kwargs)

    monkeypatch.setattr(os, "unlink", guarded)

    assert leave(agent, "remove")["done"] is True

    deadline = time.monotonic() + 5
    while len(os.listdir(folder)) > 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [str(folder / name) for name in os.listdir(folder)] == held
