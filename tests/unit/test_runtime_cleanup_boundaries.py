"""定期清理的边界：不跟着链接走到工作目录外面，只在本地有的提交不删，Git 没做成的事不往下接着做。"""

import os
import shutil
import subprocess

import pytest

from runtime_daemon import housekeeping, worktree
from tests.unit import test_runtime_housekeeping as samples
from tests.unit.test_runtime_housekeeping import (
    DAY,
    NOW,
    age,
    age_midx,
    age_pack,
    agent_tree,
    clone,
    expired,
    git,
    make_venv,
    packed_twice,
)

identity, bare, root = samples.identity, samples.bare, samples.root


def contents(path):
    """目录里现有的每一项（不跟随链接）。"""
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*"))


# ---- 链接指向的共用目录、别人的目录 ----


@pytest.fixture
def shared(tmp_path, bare):
    """工作目录外的共用目录：里面的东西放在工作目录里的话，每一样都到了该收的时候。"""
    path = tmp_path / "shared"
    make_venv(path / "env")
    clone(bare, path / "api")
    (path / "node_modules" / "pkg").mkdir(parents=True)
    (path / "report.txt").write_text("x")
    age(path, 40 * DAY)
    return path


@pytest.mark.parametrize("where", ["tmp", "reports", ".coreman/t12"])
def test_link_in_a_scratch_place_is_not_followed(root, shared, where):
    link = root / where / "shared"
    link.parent.mkdir(parents=True)
    link.symlink_to(shared)
    before = contents(shared)

    # .coreman/t12 是早已关闭的任务的目录，里面的东西收得最狠。
    counts = housekeeping.tidy(root, NOW, {12: NOW - 10 * DAY})

    assert contents(shared) == before
    assert not any(counts.values())
    assert link.is_symlink()


def test_linked_tmp_folder_is_not_emptied(root, shared):
    (root / "tmp").symlink_to(shared)
    before = contents(shared)
    assert housekeeping.tidy(root, NOW)["tmp"] == 0
    assert contents(shared) == before
    assert expired(root) is None


def test_linked_expired_folder_is_not_purged(root, shared):
    (root / housekeeping.EXPIRED).symlink_to(shared)
    before = contents(shared)
    housekeeping.tidy(root, NOW)
    assert contents(shared) == before


@pytest.mark.parametrize(
    ("where", "target"),
    [
        (".claude", "api/.claude"),
        (".claude/worktrees", "api/.claude/worktrees"),
        (".claude/worktrees/done", "api/.claude/worktrees/done"),
        # 会话 worktree 的目录是链接，或其中一个是链接。
        (worktree.DIRECTORY, "."),
        (f"{worktree.DIRECTORY}/api", "api"),
    ],
    ids=lambda value: value,
)
def test_linked_subagent_worktrees_are_not_touched(root, bare, tmp_path, where, target):
    repo = clone(bare, tmp_path / "shared" / "api", deps=False)
    tree = agent_tree(repo, "done")
    age(tree, 30 * DAY)
    age(repo / ".git" / "worktrees" / "done", 30 * DAY)
    link = root / where
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(repo.parent / target)
    # 闲置时间看目录本身：链接也是早就放在那里的。
    os.utime(link, (NOW - 30 * DAY,) * 2, follow_symlinks=False)
    before = contents(tree)
    assert not any(housekeeping.tidy(root, NOW).values())
    assert contents(tree) == before


def test_duplicate_packs_in_a_linked_repository_stay(root, tmp_path):
    repo = tmp_path / "shared" / "api"
    old, new = packed_twice(repo)
    for pack in (old, new):
        age_pack(pack, 9 * DAY)
    (root / "repos").mkdir()
    (root / "repos" / "api").symlink_to(repo)
    assert housekeeping.tidy(root, NOW)["pack"] == 0
    assert old.exists() and new.exists()


def test_duplicate_packs_in_a_linked_object_store_stay(root, tmp_path):
    old, new = packed_twice(tmp_path / "shared" / "api")
    for pack in (old, new):
        age_pack(pack, 9 * DAY)
    folder = root / "repos" / "api" / ".git" / "objects"
    folder.mkdir(parents=True)
    (folder.parent / "HEAD").write_text("ref: refs/heads/main\n")
    (folder / "pack").symlink_to(old.parent)
    assert housekeeping.tidy(root, NOW)["pack"] == 0
    assert old.exists() and new.exists()


# ---- 只在本地有的提交 ----


@pytest.mark.parametrize("place", ["scratch", "closed-task"])
@pytest.mark.parametrize("kept_on", ["other-branch", "detached-head"])
def test_clone_with_commits_outside_the_checked_out_branch_is_kept(root, bare, place, kept_on):
    where = "review/api-pr12" if place == "scratch" else ".coreman/t12/api"
    checkout = clone(bare, root / where, deps=False)
    git(checkout, "switch", "-q", *(["-c", "fix"] if kept_on == "other-branch" else ["--detach"]))
    (checkout / "fix.txt").write_text("fix")
    git(checkout, "add", ".")
    git(checkout, "commit", "-q", "-m", "not pushed")
    commit = git(checkout, "rev-parse", "HEAD")
    if kept_on == "other-branch":
        # 修完没推送就切回了 main：当前分支上的东西远端都有。
        git(checkout, "switch", "-q", "main")
    age(checkout, 15 * DAY)

    counts = housekeeping.tidy(root, NOW, {12: NOW - 10 * DAY})

    assert counts["clone"] == 0
    assert git(checkout, "log", "-1", "--format=%s", commit) == "not pushed"


# ---- 多包索引重写不成 ----


def break_git(patch, tmp_path, how):
    """让重写多包索引这一步真的失败；别的 git 命令照常。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if how == "missing":
        patch.setenv("PATH", str(bin_dir))
        return
    failure = "exec sleep 30" if how == "hangs" else "echo 'fatal: disk full' >&2; exit 128"
    fake = bin_dir / "git"
    fake.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = multi-pack-index ]; then {failure}; fi\n'
        f'exec "{shutil.which("git")}" "$@"\n'
    )
    fake.chmod(0o755)
    patch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    if how == "hangs":
        run = subprocess.run

        def impatient(command, **options):
            # 不真等两分钟的时限；别的 git 命令时限照旧，机器忙时不会误伤。
            if "multi-pack-index" in command:
                options["timeout"] = 0.2
            return run(command, **options)

        patch.setattr(subprocess, "run", impatient)


@pytest.mark.parametrize("how", ["rejected", "missing", "hangs"])
def test_packs_stay_when_git_cannot_rewrite_the_multi_pack_index(
    root, tmp_path, monkeypatch, caplog, how
):
    root.rmdir()
    old, new = packed_twice(root, midx="both")
    index = old.parent / "multi-pack-index"
    age_pack(old, 9 * DAY)
    age_pack(new, 5 * DAY)
    age_midx(root, 5 * DAY)
    before = index.read_bytes()

    with monkeypatch.context() as patched:
        break_git(patched, tmp_path, how)
        assert housekeeping.tidy(root, NOW)["pack"] == 0

    assert "multi-pack index rewrite failed" in caplog.text
    assert old.exists() and new.exists() and expired(root) is None
    # 索引还管着两个包：挪走任何一个，Git 的检查和整理都会报错。
    assert index.read_bytes() == before
    git(root, "multi-pack-index", "verify")
    git(root, "fsck", "--full")
    # Git 好了之后，下一轮照常收。
    assert housekeeping.tidy(root, NOW)["pack"] == 1
    git(root, "fsck", "--full")
