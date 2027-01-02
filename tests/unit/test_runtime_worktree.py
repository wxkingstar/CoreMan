"""开发模式：会话 worktree 的创建与复用、定期拉取主干与清理闲置 worktree（真实 git 仓库）。"""

import base64
import json
import os
import shutil
import subprocess
import time

import httpx
import pytest

from runtime_daemon import parking, worktree
from runtime_daemon.agent import Agent
from runtime_daemon.daemon import Daemon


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
def remote(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("one\n")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "init")
    bare = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    return seed, bare


@pytest.fixture
def repo(tmp_path, remote):
    path = tmp_path / "root" / "bot"
    path.parent.mkdir()
    git(tmp_path, "clone", "-q", str(remote[1]), str(path))
    return path


def push_upstream(remote, text, name="README.md"):
    seed, bare = remote
    (seed / name).write_text(text)
    git(seed, "add", name)
    git(seed, "commit", "-q", "-m", "update")
    git(seed, "push", "-q", str(bare), "main")


def test_plain_directory_and_empty_session_stay_in_place(tmp_path, repo):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert worktree.ensure(plain, "s1") == plain
    assert worktree.ensure(repo, "") == repo


def test_repository_without_commits_stays_in_place_until_first_commit(tmp_path):
    # 刚 git init、远端拉不下来：没有起点可建 worktree，这一轮在工作目录里跑而不是失败。
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "main")
    git(empty, "remote", "add", "origin", str(tmp_path / "missing.git"))
    assert worktree.ensure(empty, "s1") == empty
    assert not (empty / ".coreman-worktrees" / "s1").exists()

    (empty / "README.md").write_text("one\n")
    git(empty, "add", ".")
    git(empty, "commit", "-q", "-m", "init")
    assert worktree.ensure(empty, "s1") == empty / ".coreman-worktrees" / "s1"


def test_session_gets_own_worktree_from_latest_default_branch(repo, remote):
    push_upstream(remote, "two\n")
    tree = worktree.ensure(repo, "s1")
    assert tree == repo / ".coreman-worktrees" / "s1"
    assert git(tree, "branch", "--show-current") == "coreman/session-s1"
    assert (tree / "README.md").read_text() == "two\n"
    # 主检出不动，worktree 目录不出现在主检出的 git status 里。
    assert (repo / "README.md").read_text() == "one\n"
    assert git(repo, "status", "--porcelain") == ""
    (tree / "new.txt").write_text("x")
    assert worktree.ensure(repo, "s1") == tree
    assert (tree / "new.txt").exists()
    assert worktree.ensure(repo, "s2") != tree


def test_untracked_skills_and_mcp_are_linked_and_excluded(repo):
    (repo / ".agents/skills/query").mkdir(parents=True)
    (repo / ".agents/skills/query/SKILL.md").write_text("skill")
    (repo / ".mcp.json").write_text("{}")
    tree = worktree.ensure(repo, "s1")
    assert (tree / ".agents/skills/query/SKILL.md").read_text() == "skill"
    assert (tree / ".mcp.json").is_symlink()
    assert git(tree, "status", "--porcelain") == ""


def test_skills_missing_from_a_repository_with_its_own_are_linked_one_by_one(repo, remote):
    """仓库自己提交了一部分技能时，主检出里另装的也要看得到，仓库自己的不动。"""
    seed, _ = remote
    (seed / ".agents/skills/own").mkdir(parents=True)
    push_upstream(remote, "own", ".agents/skills/own/SKILL.md")
    git(repo, "pull", "-q")
    for name in ("query", "files"):
        (repo / ".agents/skills" / name).mkdir()
        (repo / ".agents/skills" / name / "SKILL.md").write_text(name)
    (repo / ".claude/skills").mkdir(parents=True)
    (repo / ".claude/skills/query").symlink_to("../../.agents/skills/query")
    tree = worktree.ensure(repo, "s1")
    skills = tree / ".agents/skills"
    assert (skills / "query/SKILL.md").read_text() == "query"
    assert (tree / ".claude/skills/query/SKILL.md").read_text() == "query"
    assert not (skills / "own").is_symlink()
    assert git(tree, "status", "--porcelain") == ""

    # 主检出里卸载了一个、又装了一个：下一轮跟着变。
    shutil.rmtree(repo / ".agents/skills/files")
    (repo / ".agents/skills/cron").mkdir()
    (repo / ".agents/skills/cron/SKILL.md").write_text("cron")
    worktree.ensure(repo, "s1")
    assert sorted(path.name for path in skills.iterdir()) == ["cron", "own", "query"]
    assert git(tree, "status", "--porcelain") == ""
    # 收起、移交时不算会话自己的文件。
    kept = {p.relative_to(tree).as_posix() for p in parking.split_ignored(tree)[1]}
    assert {".agents/skills/cron", ".agents/skills/query"} <= kept
    assert worktree.shared_link(tree, ".agents/skills/query")
    assert not worktree.shared_link(tree, ".agents/skills/own")


def test_skills_tracked_by_the_main_checkout_or_made_by_the_session_are_left_alone(repo, remote):
    """主检出停在别的版本：那个版本里的技能不带过来；会话自己建的同名技能不覆盖。"""
    seed, _ = remote
    (seed / ".agents/skills/own").mkdir(parents=True)
    push_upstream(remote, "own", ".agents/skills/own/SKILL.md")
    tree = worktree.ensure(repo, "s1")
    (repo / ".agents/skills/local").mkdir(parents=True)
    (repo / ".agents/skills/local/SKILL.md").write_text("tracked")
    git(repo, "add", ".agents")
    git(repo, "commit", "-q", "-m", "local")
    for name in ("mine", "broken"):
        (repo / ".agents/skills" / name).mkdir()
    (repo / ".agents/skills/mine/SKILL.md").write_text("platform")
    (tree / ".agents/skills/mine").mkdir()
    (tree / ".agents/skills/mine/SKILL.md").write_text("session")
    worktree.ensure(repo, "s1")
    assert (tree / ".agents/skills/mine/SKILL.md").read_text() == "session"
    assert sorted(p.name for p in (tree / ".agents/skills").iterdir()) == ["mine", "own"]
    # 会话自己的文件照样算没提交的改动，不能被排除藏起来。
    assert "mine" in git(tree, "status", "--porcelain", "--untracked-files=all")


def test_removed_worktree_is_rebuilt_from_its_branch(repo):
    tree = worktree.ensure(repo, "s1")
    (tree / "work.txt").write_text("kept")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "work")
    git(repo, "worktree", "remove", str(tree))
    assert (worktree.ensure(repo, "s1") / "work.txt").read_text() == "kept"


def test_worktree_whose_branch_is_held_elsewhere_is_rebuilt_detached(repo):
    """别的会话删了本会话的 worktree、又把分支检出到自己那里：本会话下一轮照常能开始。"""
    tree = worktree.ensure(repo, "s1")
    (tree / "work.txt").write_text("kept")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "work")
    other = worktree.ensure(repo, "s2")
    git(repo, "worktree", "remove", str(tree))
    git(other, "switch", "-q", "coreman/session-s1")

    rebuilt = worktree.ensure(repo, "s1")
    assert rebuilt == tree and (rebuilt / "work.txt").read_text() == "kept"
    assert git(rebuilt, "branch", "--show-current") == ""
    assert git(rebuilt, "rev-parse", "HEAD") == git(repo, "rev-parse", "coreman/session-s1")
    # 占着分支的那个 worktree 原样不动。
    assert git(other, "branch", "--show-current") == "coreman/session-s1"


def test_refresh_fast_forwards_clean_main_checkout(repo, remote):
    worktree.ensure(repo, "s1")
    push_upstream(remote, "two\n")
    worktree.refresh(repo)
    assert (repo / "README.md").read_text() == "two\n"
    push_upstream(remote, "three\n")
    (repo / "README.md").write_text("local edit\n")
    worktree.refresh(repo)
    assert (repo / "README.md").read_text() == "local edit\n"


def test_refresh_fast_forwards_despite_untracked_files(repo, remote):
    tree = worktree.ensure(repo, "s1")
    (repo / "tmp").mkdir()
    (repo / "tmp" / "scratch.txt").write_text("scratch\n")
    push_upstream(remote, "two\n")
    worktree.refresh(repo)
    assert (repo / "README.md").read_text() == "two\n"
    assert (repo / "tmp" / "scratch.txt").read_text() == "scratch\n"

    # 远端新增的文件与未跟踪文件同名：不覆盖、停在原处，后面的清理照做。
    push_upstream(remote, "theirs\n", name="notes.txt")
    (repo / "notes.txt").write_text("mine\n")
    worktree.refresh(repo, time.time() + worktree.IDLE_SECONDS + 60)
    assert (repo / "notes.txt").read_text() == "mine\n"
    assert not tree.exists()


def test_refresh_skips_repositories_without_dev_mode(repo, remote):
    push_upstream(remote, "two\n")
    worktree.refresh(repo)
    assert (repo / "README.md").read_text() == "one\n"


def test_refresh_prunes_only_idle_merged_worktrees(repo):
    merged = worktree.ensure(repo, "merged")
    (merged / "done.txt").write_text("x")
    git(merged, "add", ".")
    git(merged, "commit", "-q", "-m", "done")
    git(merged, "push", "-q", "origin", "coreman/session-merged:main")
    pushed = worktree.ensure(repo, "pushed")
    (pushed / "open.txt").write_text("x")
    git(pushed, "add", ".")
    git(pushed, "commit", "-q", "-m", "open")
    git(pushed, "push", "-q", "origin", "coreman/session-pushed")
    unpushed = worktree.ensure(repo, "unpushed")
    (unpushed / "work.txt").write_text("x")
    git(unpushed, "add", ".")
    git(unpushed, "commit", "-q", "-m", "work")
    fresh = worktree.ensure(repo, "fresh")
    old = time.time() - worktree.IDLE_SECONDS - 60
    for tree in (merged, pushed, unpushed):
        worktree.mark_used(tree, old)
    worktree.refresh(repo)
    assert not merged.exists()
    assert "coreman/session-merged" not in git(repo, "branch")
    # 没合并的（推没推送都一样）不清理，由人审查；没闲置够的也不动。
    assert pushed.exists() and unpushed.exists() and fresh.exists()


def commit_in(tree, name, text="x"):
    (tree / name).write_text(text)
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", name)


def make_idle(*trees):
    old = time.time() - max(worktree.IDLE_SECONDS, worktree.CLEAN_SECONDS) - 60
    for tree in trees:
        worktree.mark_used(tree, old)
    return old


def test_idle_time_survives_a_switch_that_refreshes_directory_times(repo):
    """换机同步把 worktree 目录的修改时间刷新成落位的时刻：闲置按使用记号算，照样清理。"""
    tree = worktree.ensure(repo, "moved")
    commit_in(tree, "done.txt")
    git(tree, "push", "-q", "origin", "coreman/session-moved:main")
    make_idle(tree)
    os.utime(tree)
    worktree.refresh(repo)
    assert not tree.exists()


@pytest.mark.parametrize("recorded", ["as_configured", "as_on_disk"])
def test_refresh_prunes_worktrees_whose_paths_differ_only_in_case(repo, recorded):
    """节点配置里工作目录根的大小写和盘上不一样，仓库又是从 Linux 节点换过来的（没有
    core.ignorecase）：Git 按字符串比路径，认不出这个 worktree，合并了也每轮都删不掉。"""
    configured = repo.parent.with_name(repo.parent.name.swapcase()) / repo.name
    if not configured.exists():
        pytest.skip("盘区分大小写")
    tree = worktree.ensure(repo, "moved")
    commit_in(tree, "done.txt")
    git(tree, "push", "-q", "origin", "coreman/session-moved:main")
    make_idle(tree)
    git(repo, "config", "--unset", "core.ignorecase")
    admin = worktree.admin_dir(tree)
    root = configured if recorded == "as_configured" else repo
    (tree / ".git").write_text(f"gitdir: {root}/.git/worktrees/{admin.name}\n")
    (admin / "gitdir").write_text(f"{root}/{worktree.DIRECTORY}/moved/.git\n")
    worktree.refresh(configured)
    assert not tree.exists()
    assert "coreman/session-moved" not in git(repo, "branch")


def test_worktree_without_a_use_mark_starts_counting_from_its_directory_time(repo):
    """升级前建的 worktree 没有记号：第一次刷新按目录时间补上，之后目录时间再变也不重新计时。"""
    tree = worktree.ensure(repo, "legacy")
    commit_in(tree, "work.txt")  # 没合并：留着，只看计时
    mark = worktree.admin_dir(tree) / worktree.USED_MARK
    mark.unlink()
    old = time.time() - 3600
    os.utime(tree, (old, old))
    worktree.refresh(repo)
    assert int(mark.read_text()) == int(old)
    os.utime(tree)
    assert int(worktree.last_used(tree)) == int(old)
    # 用一次就更新。
    worktree.ensure(repo, "legacy")
    assert worktree.last_used(tree) > old + 3000


def test_tracked_secret_named_file_dropped_by_an_old_switch_is_put_back_before_pruning(repo):
    (repo / ".env.example").write_text("KEY=\n")
    git(repo, "add", "-f", ".env.example")
    git(repo, "commit", "-q", "-m", "example")
    git(repo, "push", "-q", "origin", "main")
    merged_tree = worktree.ensure(repo, "scarred")
    open_tree = worktree.ensure(repo, "scarred-open")
    commit_in(open_tree, "work.txt")
    (open_tree / "work.txt").write_text("changed")
    for tree in (merged_tree, open_tree):
        (tree / ".env.example").unlink()
    make_idle(merged_tree, open_tree)
    worktree.refresh(repo)
    # 只差这一个文件的已合并 worktree 照常删掉；没合并的把文件放回来，别的改动不动。
    assert not merged_tree.exists()
    assert (open_tree / ".env.example").read_text() == "KEY=\n"
    assert (open_tree / "work.txt").read_text() == "changed"


@pytest.mark.parametrize("second_line", [False, True])
def test_worktree_left_without_files_by_an_old_double_switch_is_restored(repo, second_line):
    """早先连着换两次机留下的：文件都没了，「全删了」存成了引用。合并了的闲置清理时照常删；没合并的
    先不检出，用到时文件都回来；里面另有未跟踪文件的不动。"""
    merged, ahead, mixed = (worktree.ensure(repo, f"s{n}") for n in range(3))
    commit_in(ahead, "work.txt")
    (mixed / "draft.txt").write_text("新写的")
    for tree in (merged, ahead, mixed):
        for name in git(tree, "ls-files").splitlines():
            (tree / name).unlink()
        assert worktree.save_uncommitted(repo, tree)
    ref = f"{worktree.UNCOMMITTED_REF}/s1"
    if second_line:
        mark = worktree.admin_dir(ahead) / worktree.REBUILD_MARK
        mark.write_text(f"{git(ahead, 'rev-parse', 'HEAD')}\n{git(repo, 'rev-parse', ref)}\n")
    make_idle(merged, ahead, mixed)
    worktree.refresh(repo)
    assert not merged.exists()
    assert not (ahead / "work.txt").exists() and worktree.unrestored(ahead)
    assert (mixed / "draft.txt").exists() and len(list(mixed.iterdir())) == 2
    assert worktree.ensure(repo, "s1") == ahead
    assert (ahead / "work.txt").exists() and git(ahead, "status", "--porcelain") == ""


def test_failed_restore_keeps_the_mark_and_stops_the_turn(repo):
    """文件没检出成：这一轮报错，标记留着，下一轮再检出，不在没有文件的目录里开工。"""
    tree = worktree.ensure(repo, "s1")
    mark = worktree.admin_dir(tree) / worktree.REBUILD_MARK
    mark.write_text(git(tree, "rev-parse", "HEAD") + "\n")
    names = git(tree, "ls-files").splitlines()
    for name in names:
        (tree / name).unlink()
    lock = worktree.admin_dir(tree) / "index.lock"
    lock.touch()
    with pytest.raises(worktree.OperationError):
        worktree.ensure(repo, "s1")
    assert mark.exists()
    lock.unlink()
    worktree.ensure(repo, "s1")
    assert all((tree / name).exists() for name in names) and not mark.exists()


def test_refresh_prunes_squash_merged_and_remotely_deleted_branches(repo, remote):
    squashed = worktree.ensure(repo, "squashed")
    commit_in(squashed, "a.txt", "a")
    commit_in(squashed, "b.txt", "b")
    # 主干上 squash 成一个提交（内容一样，提交不同）。
    seed, bare = remote
    git(seed, "pull", "-q", str(bare), "main")
    (seed / "a.txt").write_text("a")
    (seed / "b.txt").write_text("b")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "squash")
    git(seed, "push", "-q", str(bare), "main")
    gone = worktree.ensure(repo, "gone")
    commit_in(gone, "c.txt")
    git(gone, "push", "-q", "-u", "origin", "coreman/session-gone")
    git(repo, "push", "-q", "origin", "--delete", "coreman/session-gone")
    open_ = worktree.ensure(repo, "open")
    commit_in(open_, "d.txt")
    git(open_, "push", "-q", "-u", "origin", "coreman/session-open")
    make_idle(squashed, gone, open_)
    worktree.refresh(repo)
    assert not squashed.exists() and not gone.exists()
    branches = git(repo, "branch")
    assert "session-squashed" not in branches and "session-gone" not in branches
    # 推送了、远端分支还在、没合并的照旧留着。
    assert open_.exists()


def test_refresh_moves_untracked_leftovers_to_trash_but_keeps_tracked_changes(repo):
    leftover = worktree.ensure(repo, "leftover")
    commit_in(leftover, "done.txt")
    git(leftover, "push", "-q", "origin", "coreman/session-leftover:main")
    (leftover / "shot.png").write_text("png")
    (leftover / "notes").mkdir()
    (leftover / "notes" / "a.md").write_text("note")
    edited = worktree.ensure(repo, "edited")
    (edited / "README.md").write_text("edited\n")
    make_idle(leftover, edited)
    worktree.refresh(repo)
    assert not leftover.exists()
    trash = repo / worktree.DIRECTORY / worktree.TRASH
    [kept] = list(trash.iterdir())
    assert kept.name.startswith("leftover-")
    assert (kept / "shot.png").read_text() == "png"
    assert (kept / "notes" / "a.md").read_text() == "note"
    # 已跟踪文件有改动：不删。
    assert (edited / "README.md").read_text() == "edited\n"
    # 回收站里的过期了就清掉。
    worktree.refresh(repo, now=time.time() + worktree.TRASH_SECONDS + 60)
    assert not kept.exists()


def test_refresh_prunes_merged_worktrees_whose_branch_was_renamed(repo, remote):
    """Agent 把会话分支改了名或另起了分支：按位置认，已合并的照样清。"""
    renamed = worktree.ensure(repo, "renamed")
    git(renamed, "branch", "-m", "fix/login")
    commit_in(renamed, "done.txt")
    git(renamed, "push", "-q", "origin", "fix/login:main")
    # 另起分支，主干上 squash 合并：提交不在主干里，内容在。
    forked = worktree.ensure(repo, "forked")
    git(forked, "switch", "-q", "-c", "feat/report")
    commit_in(forked, "a.txt", "a")
    seed, bare = remote
    git(seed, "pull", "-q", str(bare), "main")
    (seed / "a.txt").write_text("a")
    git(seed, "add", ".")
    git(seed, "commit", "-q", "-m", "squash")
    git(seed, "push", "-q", str(bare), "main")
    open_ = worktree.ensure(repo, "open")
    git(open_, "branch", "-m", "fix/open")
    commit_in(open_, "b.txt")
    git(open_, "push", "-q", "-u", "origin", "fix/open")
    unpushed = worktree.ensure(repo, "unpushed")
    git(unpushed, "branch", "-m", "fix/local")
    commit_in(unpushed, "c.txt")
    edited = worktree.ensure(repo, "edited")
    git(edited, "branch", "-m", "fix/edited")
    (edited / "README.md").write_text("edited\n")
    detached = worktree.ensure(repo, "detached")
    git(detached, "checkout", "-q", "--detach")
    make_idle(renamed, forked, open_, unpushed, edited, detached)

    worktree.refresh(repo)

    assert not renamed.exists() and not forked.exists()
    branches = git(repo, "branch", "--format=%(refname:short)").split()
    # 提交都在主干里的分支随 worktree 删；squash 合并的分支不是平台起的，留在主仓库里。
    assert "fix/login" not in branches and "feat/report" in branches
    # 另起分支后剩下的会话分支也删掉，下次这个会话从最新主干重建。
    assert "coreman/session-forked" not in branches
    again = worktree.ensure(repo, "forked")
    assert (again / "done.txt").exists() and (again / "a.txt").exists()
    # 没合并的（推没推送都一样）、已跟踪文件有改动的、没有分支的：不动。
    assert open_.exists() and unpushed.exists() and detached.exists()
    assert (edited / "README.md").read_text() == "edited\n"
    assert {"fix/open", "fix/local", "fix/edited"} <= set(branches)


def test_refresh_removes_ignored_directories_from_idle_worktrees(repo):
    (repo / ".gitignore").write_text("dist/\nnode_modules/\n*.log\n.claude/settings.local.json\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "ignore")
    git(repo, "push", "-q", "origin", "main")
    tree = worktree.ensure(repo, "busy")
    commit_in(tree, "work.txt")  # 没合并：worktree 本身留着
    for name in ("dist", "node_modules/pkg"):
        (tree / name).mkdir(parents=True)
        (tree / name / "file.js").write_text("x")
    (tree / "debug.log").write_text("log")
    (tree / ".claude").mkdir()
    (tree / ".claude" / "settings.local.json").write_text("{}")
    fresh = worktree.ensure(repo, "fresh-busy")
    commit_in(fresh, "work.txt")
    (fresh / "dist").mkdir()
    old = make_idle(tree)
    worktree.refresh(repo)
    assert tree.exists() and (tree / "work.txt").exists()
    assert not (tree / "dist").exists() and not (tree / "node_modules").exists()
    # 被忽略的单个文件与 Agent 配置不动；闲置计时不因清理清零。
    assert (tree / "debug.log").exists() and (tree / ".claude" / "settings.local.json").exists()
    assert abs(tree.stat().st_mtime - old) < 1
    # 没闲置够的不动。
    assert (fresh / "dist").exists()


async def test_daemon_rewrites_working_dir_only_for_dev_mode(tmp_path, repo, monkeypatch):
    import runtime_daemon.daemon as module

    config = tmp_path / "config.json"
    root = repo.parent
    config.write_text(json.dumps({"workspace_root": str(root), "api_url": "http://localhost"}))
    node = Daemon(config)
    node.agents["claude"] = Agent(
        root=root, api_url="http://localhost", token="x" * 32, relay_id="test", home=tmp_path
    )
    forwarded = []

    def handler(request):
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        module.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(handler)
    )

    async def send_frames(identity, frames):
        pass

    node.send_frames = send_frames
    node.socket_dir = tmp_path
    for flag in (True, False):
        body = {"working_dir": str(repo), "session_id": "s1", "worktree": flag}
        await node.execute(
            {
                "id": "t",
                "provider": "claude",
                "method": "POST",
                "path": "/v1/chat/completions",
                "body": base64.b64encode(json.dumps(body).encode()).decode(),
            }
        )
    assert forwarded[0]["working_dir"] == str(repo / ".coreman-worktrees" / "s1")
    assert forwarded[1]["working_dir"] == str(repo)
    assert "worktree" not in forwarded[0] and "worktree" not in forwarded[1]


async def test_daemon_reports_a_worktree_it_cannot_prepare(tmp_path, repo, monkeypatch, caplog):
    """建不出会话 worktree：回带原因的 500，不按调用中断上报（平台会当成连接中断反复重试）。"""
    import runtime_daemon.daemon as module

    config = tmp_path / "config.json"
    root = repo.parent
    config.write_text(json.dumps({"workspace_root": str(root), "api_url": "http://localhost"}))
    node = Daemon(config)
    node.agents["claude"] = Agent(
        root=root, api_url="http://localhost", token="x" * 32, relay_id="test", home=tmp_path
    )

    def unreachable(**_):
        raise AssertionError("请求不该到驱动")

    monkeypatch.setattr(module.httpx, "AsyncHTTPTransport", unreachable)
    sent = []

    async def send_frames(identity, frames):
        sent.extend(frames)

    node.send_frames = send_frames
    node.socket_dir = tmp_path
    # 目录已被占用且不是 worktree：建不出来。
    blocked = repo / ".coreman-worktrees" / "s1"
    blocked.mkdir(parents=True)
    (blocked / "stray.txt").write_text("x")
    body = {"working_dir": str(repo), "session_id": "s1", "worktree": True}
    await node.execute(
        {
            "id": "t",
            "provider": "claude",
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": base64.b64encode(json.dumps(body).encode()).decode(),
        }
    )
    assert sent[-1]["done"] is True and not any(frame.get("error") for frame in sent)
    assert sent[0]["status_code"] == 500
    assert json.loads(b"".join(base64.b64decode(frame["data"]) for frame in sent)) == {
        "error": {
            "code": "workspace_prepare_failed",
            "message": "会话 worktree 目录已存在且不是 worktree",
        }
    }


@pytest.fixture
def workspace(tmp_path, remote):
    """多仓库工作区：工作目录本身不是仓库，仓库在 repos/<名字> 下。"""
    root = tmp_path / "multi"
    (root / "repos").mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(remote[1]), str(root / "repos" / "api"))
    git(tmp_path, "clone", "-q", str(remote[1]), str(root / "repos" / "web"))
    (root / "AGENTS.md").write_text("rules\n")
    return root


def test_multi_repo_workspace_stays_in_place_and_lists_its_repositories(workspace):
    assert worktree.ensure(workspace, "s1") == workspace
    assert worktree.nested_repos(workspace) == [
        workspace / "repos" / "api",
        workspace / "repos" / "web",
    ]


def test_command_makes_the_sessions_worktree_of_one_repository(
    workspace, remote, monkeypatch, capsys
):
    api = workspace / "repos" / "api"
    monkeypatch.chdir(workspace)
    monkeypatch.delenv(worktree.SESSION_ENV, raising=False)
    assert worktree.main(["repos/api"]) == 2
    monkeypatch.setenv(worktree.SESSION_ENV, "s1")
    push_upstream(remote, "two\n")
    assert worktree.main(["repos/api"]) == 0
    tree = api / worktree.DIRECTORY / "s1"
    assert capsys.readouterr().out.strip() == str(tree)
    assert (tree / "README.md").read_text() == "two\n"
    assert git(tree, "branch", "--show-current") == worktree.BRANCH_PREFIX + "s1"
    assert not (workspace / "repos" / "web" / worktree.DIRECTORY).exists()
    # 再叫一次找到同一个；给的是 worktree 或不是仓库的目录时拒绝。
    assert worktree.main(["repos/api"]) == 0
    assert capsys.readouterr().out.strip() == str(tree)
    assert worktree.main([str(tree)]) == 2
    assert worktree.main(["repos"]) == 2


def test_refresh_handles_repositories_inside_a_multi_repo_workspace(workspace, remote):
    api = workspace / "repos" / "api"
    tree = worktree.ensure(api, "s1")
    push_upstream(remote, "two\n")
    worktree.refresh(workspace, now=time.time() + worktree.IDLE_SECONDS + 1)
    # 用过开发模式的仓库：主检出快进、闲置的空分支 worktree 清掉；没用过的不动。
    assert (api / "README.md").read_text() == "two\n"
    assert not tree.exists()
    assert (workspace / "repos" / "web" / "README.md").read_text() == "one\n"


def test_daemon_writes_the_worktree_command(tmp_path):
    script = worktree.command_script(tmp_path / "release")
    assert "runtime_daemon.worktree import main" in script and script.startswith("#!/bin/sh")


def ignored_tree(repo, session):
    """一个已合并（空分支）、装了被忽略依赖的 worktree。"""
    with open(repo / ".git" / "info" / "exclude", "a") as handle:
        handle.write("node_modules/\n")
    tree = worktree.ensure(repo, session)
    (tree / "node_modules" / "pkg").mkdir(parents=True)
    (tree / "node_modules" / "pkg" / "index.js").write_text("x")
    return tree


def test_clean_idle_only_drops_ignored_directories_and_keeps_worktrees(repo, workspace):
    idle, fresh = ignored_tree(repo, "idle"), ignored_tree(repo, "fresh")
    nested = ignored_tree(workspace / "repos" / "api", "idle")
    old = make_idle(idle, nested)
    worktree.clean_idle(repo)
    worktree.clean_idle(workspace)
    # 已合并的空分支也不删：旧目录是换回来时的同步基准。
    for tree in (idle, nested):
        assert (tree / ".git").is_file() and not (tree / "node_modules").exists()
        assert abs(tree.stat().st_mtime - old) < 1
    assert (fresh / "node_modules" / "pkg" / "index.js").exists()


def orphan(repo, name):
    """换机增量同步删掉 .git 和源码后剩下的残留：只有被忽略的依赖目录和 .env。"""
    left = repo / worktree.DIRECTORY / name
    (left / "web" / "node_modules" / "pkg").mkdir(parents=True)
    (left / "web" / "node_modules" / "pkg" / "index.js").write_text("x")
    (left / ".env").write_text("A=1\n")
    return left


def test_refresh_and_clean_idle_drop_idle_orphaned_worktree_directories(repo, workspace):
    live = ignored_tree(repo, "live")
    old, fresh = orphan(repo, "old"), orphan(repo, "fresh")
    trash = repo / worktree.DIRECTORY / worktree.TRASH / "kept"
    trash.mkdir(parents=True)
    nested = orphan(workspace / "repos" / "api", "old")
    worktree.ensure(workspace / "repos" / "api", "live")
    make_idle(old, nested, trash)
    worktree.refresh(repo)
    worktree.clean_idle(workspace)
    assert not old.exists() and not nested.exists()
    # 刚留下的（可能正在建）、回收站、真正的 worktree 都不动。
    assert (fresh / ".env").exists() and trash.exists()
    assert (live / ".git").is_file()
    # 残留没了，同名会话可以重新建 worktree。
    assert (worktree.ensure(repo, "old") / ".git").is_file()


def make_agent(root, tmp_path):
    return Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://coreman.example",
        token="synthetic-test-token-123456789",
        relay_id="test-relay",
    )


def mark(directory, **extra):
    (directory / ".coreman-workspace.json").write_text(json.dumps({"bot_id": "b1", **extra}))


def test_agent_cleans_stale_workspaces_it_no_longer_serves(tmp_path, repo, remote):
    root = repo.parent
    mine = root / "mine"
    git(tmp_path, "clone", "-q", str(remote[1]), str(mine))
    syncing = root / "syncing"
    git(tmp_path, "clone", "-q", str(remote[1]), str(syncing))
    unmarked = root / "other-system"
    git(tmp_path, "clone", "-q", str(remote[1]), str(unmarked))
    trees = {d.name: ignored_tree(d, "s1") for d in (repo, mine, syncing, unmarked)}
    make_idle(*trees.values())
    mark(repo)
    mark(mine)
    mark(syncing, syncing=True)
    agent = make_agent(root, tmp_path)
    agent.clean_stale_worktrees([str(mine)])
    # 换走的员工：删依赖；本实例在用的交给 refresh；同步到一半的、不是员工目录的都不动。
    assert not (trees["bot"] / "node_modules").exists()
    for name in ("mine", "syncing", "other-system"):
        assert (trees[name] / "node_modules" / "pkg" / "index.js").exists()


def test_agent_skips_stale_cleanup_while_a_workspace_operation_runs(tmp_path, repo):
    mark(repo)
    tree = ignored_tree(repo, "s1")
    make_idle(tree)
    agent = make_agent(repo.parent, tmp_path)
    with agent.lock:
        agent.clean_stale_worktrees([])
    assert (tree / "node_modules").exists()
    agent.clean_stale_worktrees([])
    assert not (tree / "node_modules").exists()


def broken_lock(repository):
    """锁文件的位置是个目录：打开时报系统错误，以 root 跑测试也一样。"""
    (repository / ".git" / "coreman-worktree.lock").mkdir()


def test_refresh_goes_on_after_a_repository_that_cannot_be_locked(workspace, remote):
    api, web = workspace / "repos" / "api", workspace / "repos" / "web"
    (api / worktree.DIRECTORY).mkdir()
    tree = worktree.ensure(web, "s1")
    make_idle(tree)
    push_upstream(remote, "two\n")
    broken_lock(api)
    worktree.refresh(workspace)
    assert (web / "README.md").read_text() == "two\n"
    assert not tree.exists()


def test_periodic_round_goes_on_after_a_directory_with_a_system_error(
    tmp_path, remote, monkeypatch, capsys
):
    root = tmp_path / "root"
    root.mkdir()
    for name in ("alpha", "gamma"):
        git(tmp_path, "clone", "-q", str(remote[1]), str(root / name))
        worktree.ensure(root / name, "s1")
    (root / "alpha" / ".git" / "coreman-worktree.lock").unlink()
    broken_lock(root / "alpha")
    push_upstream(remote, "two\n")
    agent = Agent(
        root=root, api_url="http://localhost", token="x" * 32, relay_id="claude", home=tmp_path
    )
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: ["alpha", "gamma"])
    tidied = []
    monkeypatch.setattr(agent, "tidy_workspaces", tidied.extend)
    agent.refresh_worktrees()
    assert (root / "gamma" / "README.md").read_text() == "two\n"
    assert tidied == ["alpha", "gamma"]
    out = capsys.readouterr().out
    assert "worktree_refresh_failed" in out and str(root) not in out


def test_parking_and_stale_cleanup_go_on_after_an_unreadable_directory(
    tmp_path, remote, monkeypatch
):
    """`.coreman-worktrees` 读不了（归了别的用户）时，收起与清理也接着处理后面的目录。"""
    root = tmp_path / "root"
    root.mkdir()
    for name in ("alpha", "gamma"):
        git(tmp_path, "clone", "-q", str(remote[1]), str(root / name))
        worktree.ensure(root / name, "s1")
        (root / name / ".coreman-workspace.json").write_text('{"bot_id": "b"}')
    agent = Agent(
        root=root, api_url="http://localhost", token="x" * 32, relay_id="claude", home=tmp_path
    )
    monkeypatch.setattr(agent, "parking_busy", set)
    seen = {"parked": [], "cleaned": []}

    def failing(name, result=None):
        def work(path, *args):
            if path.name == "alpha":
                raise PermissionError(13, "Permission denied")
            seen[name].append(path.name)
            return result

        return work

    monkeypatch.setattr(parking, "session_trees", failing("parked", []))
    monkeypatch.setattr(worktree, "clean_idle", failing("cleaned"))
    agent.park_worktrees(["alpha", "gamma"])
    agent.clean_stale_worktrees([])
    assert seen == {"parked": ["gamma"], "cleaned": ["gamma"]}


def test_tool_caches_missing_from_gitignore_are_not_uncommitted_changes(repo):
    """仓库的 .gitignore 漏写了 pnpm 的缓存：不能拦着收起，也不能随换机存进 .git。"""
    tree = worktree.ensure(repo, "s1")
    # 升级前建的 worktree 没有这几行排除，定期刷新时补上。
    (repo / ".git/info/exclude").write_text("/.coreman-worktrees/\n")
    store = tree / "web/.pnpm-store/v11"
    store.mkdir(parents=True)
    (store / "blob").write_text("x")
    (tree / "build").mkdir()
    (tree / "build/result.txt").write_text("x")
    worktree.refresh(repo)
    assert git(tree, "status", "--porcelain") == "?? build/"
    assert worktree.save_uncommitted(repo, tree)
    saved = git(repo, "ls-tree", "-r", "--name-only", f"{worktree.UNCOMMITTED_REF}/s1")
    assert "build/result.txt" in saved and ".pnpm-store" not in saved
