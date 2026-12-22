"""增量同步之后：git worktree 记的绝对路径改成目标这边的；查技能文件在不在目标目录里。"""

import json
import logging
import shutil

import pytest

from runtime_daemon import worktree
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import WORKTREES_DIR
from tests.unit.runtime_delta_helpers import call, git, make_agent, sync


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


def test_ping_reports_the_capability(agent, monkeypatch):
    from runtime_daemon import delta

    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 1
    monkeypatch.setattr(agent, "delta_sync", False, raising=False)
    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 0
    monkeypatch.setattr(agent, "delta_sync", True, raising=False)
    monkeypatch.setattr(delta, "SUPPORTED", False)
    assert agent.dispatch({"type": "ping"})["workspace_delta"] == 0


def test_worktree_made_by_the_employee_travels_and_is_repaired_on_the_target(agent):
    call(agent, "init", "one")
    one = agent.root / "one"
    repo = one / "app"
    git(one, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    # 员工自己建的 worktree（在工作目录里的任意位置）
    git(repo, "worktree", "add", "-q", "-b", "side", str(one / "side-tree"))
    (one / "side-tree/app.py").write_text("print('side')\n")
    call(agent, "init", "two")
    # 预同步不修路径：文件到了，记的还是源目录。
    sync(agent, "one", "two", final=False, tolerant=True)
    two = agent.root / "two"
    assert str(one) in (two / "side-tree/.git").read_text()
    sync(agent, "one", "two")
    assert (two / "side-tree/app.py").read_text() == "print('side')\n"
    # 两头的绝对路径都改成了目标这边的：在工作树里能正常用 Git，主仓库也认得它。
    assert git(two / "side-tree", "status", "--porcelain") == "M app.py"
    assert git(two / "side-tree", "branch", "--show-current") == "side"
    listed = git(two / "app", "worktree", "list", "--porcelain")
    assert str(two / "side-tree") in listed and str(one) not in listed
    assert str(two / "app") in (two / "side-tree/.git").read_text()
    # 源上的不受影响。
    assert git(one / "side-tree", "status", "--porcelain") == "M app.py"


def test_worktree_under_the_dev_mode_directory_travels_too(agent):
    """开发模式：工作目录本身是仓库，会话的 worktree 在 .coreman-worktrees/<会话>。"""
    one = agent.root / "one"
    git(agent.root, "init", "-q", "-b", "main", str(one))
    (one / "app.py").write_text("print(1)\n")
    git(one, "add", ".")
    git(one, "commit", "-q", "-m", "init")
    call(agent, "init", "one")
    tree = worktree.ensure(one, "s1")
    assert tree == one / WORKTREES_DIR / "s1"
    (tree / "app.py").write_text("print('session')\n")
    call(agent, "init", "two")
    sync(agent, "one", "two")
    moved = agent.root / "two" / WORKTREES_DIR / "s1"
    assert (moved / "app.py").read_text() == "print('session')\n"
    assert git(moved, "branch", "--show-current") == worktree.BRANCH_PREFIX + "s1"
    assert git(moved, "status", "--porcelain") == "M app.py"
    assert str(agent.root / "two") in (moved / ".git").read_text()
    assert str(moved) in git(agent.root / "two", "worktree", "list", "--porcelain")
    # 目标上的开发模式照常认这个 worktree，不会另建。
    assert worktree.ensure(agent.root / "two", "s1") == moved


def dev_repo(agent):
    one = agent.root / "one"
    git(agent.root, "init", "-q", "-b", "main", str(one))
    (one / ".gitignore").write_text("dist/\n")
    (one / "app.py").write_text("print(1)\n")
    git(one, "add", ".")
    git(one, "commit", "-q", "-m", "init")
    call(agent, "init", "one")
    return one


def test_clean_worktree_travels_as_git_only_and_is_checked_out_on_first_use(agent):
    one = dev_repo(agent)
    tree = worktree.ensure(one, "s1")
    (tree / "lib.py").write_text("x = 1\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "work")
    (tree / "dist").mkdir()
    (tree / "dist" / "bundle.js").write_text("built")
    call(agent, "init", "two")
    sync(agent, "one", "two", final=False, tolerant=True)
    sync(agent, "one", "two")
    two = agent.root / "two"
    moved = two / WORKTREES_DIR / "s1"
    # 只带了 .git：已跟踪文件和构建产物都没传。
    assert sorted(p.name for p in moved.iterdir()) == [".git"]
    # 下一轮用到时按 HEAD 检出回来，未推送的提交也在（随主仓库 .git 过来）。
    assert worktree.ensure(two, "s1") == moved
    assert (moved / "lib.py").read_text() == "x = 1\n"
    assert git(moved, "status", "--porcelain") == ""
    assert not (two / ".git" / "worktrees" / "s1" / "coreman-rebuild").exists()
    # 源上文件都在，标记在下一轮被删掉，工作树不动。
    (tree / "lib.py").write_text("x = 2\n")
    assert worktree.ensure(one, "s1") == tree
    assert (tree / "lib.py").read_text() == "x = 2\n"
    assert (tree / "dist" / "bundle.js").exists()
    assert not (one / ".git" / "worktrees" / "s1" / "coreman-rebuild").exists()


def test_changed_worktree_travels_without_its_ignored_build_output(agent):
    one = dev_repo(agent)
    tree = worktree.ensure(one, "s1")
    (tree / "app.py").write_text("print('session')\n")
    (tree / "dist").mkdir()
    (tree / "dist" / "bundle.js").write_text("built")
    call(agent, "init", "two")
    sync(agent, "one", "two")
    moved = agent.root / "two" / WORKTREES_DIR / "s1"
    assert (moved / "app.py").read_text() == "print('session')\n"
    assert not (moved / "dist").exists()
    assert not (agent.root / "two" / ".git" / "worktrees" / "s1" / "coreman-rebuild").exists()
    assert worktree.ensure(agent.root / "two", "s1") == moved
    assert git(moved, "status", "--porcelain") == "M app.py"


def test_worktree_of_a_repository_in_a_multi_repo_workspace_travels_too(agent):
    """多仓库工作区：仓库在 repos/<名字>，会话的 worktree 在 <仓库>/.coreman-worktrees/<会话>。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    repo = one / "repos" / "api"
    git(one, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    tree = worktree.ensure(repo, "s1")
    (tree / "app.py").write_text("print('session')\n")
    call(agent, "init", "two")
    sync(agent, "one", "two")
    moved = agent.root / "two" / "repos" / "api" / WORKTREES_DIR / "s1"
    assert (moved / "app.py").read_text() == "print('session')\n"
    assert git(moved, "status", "--porcelain") == "M app.py"
    assert worktree.ensure(agent.root / "two" / "repos" / "api", "s1") == moved


def test_skills_reports_which_ones_are_present(agent, tmp_path):
    call(agent, "init", "two")
    two = agent.root / "two"
    (two / ".agents/skills/query").mkdir(parents=True)
    (two / ".agents/skills/query/SKILL.md").write_text("# query\n")
    (two / ".agents/skills/empty").mkdir()
    # 链接过去的不算在（让平台照旧重装）：目录是链接、文件是链接都一样。
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "SKILL.md").write_text("# not in the working directory\n")
    (two / ".agents/skills/linked").symlink_to(outside)
    (two / ".agents/skills/filelink").mkdir()
    (two / ".agents/skills/filelink/SKILL.md").symlink_to(outside / "SKILL.md")
    (two / ".mcp.json").write_text(json.dumps({"mcpServers": {"docs-ab12cd34": {"url": "x"}}}))
    asked = [
        {"id": "1", "name": "query", "kind": "git"},
        {"id": "2", "name": "empty", "kind": "git"},
        {"id": "3", "name": "missing", "kind": "git"},
        {"id": "4", "name": "docs", "kind": "mcp", "server": "docs-ab12cd34"},
        {"id": "5", "name": "docs", "kind": "mcp"},
        {"id": "6", "name": "linked", "kind": "git"},
        {"id": "7", "name": "filelink", "kind": "git"},
    ]
    assert call(agent, "skills", "two", skills=asked)["present"] == ["1", "4"]
    for bad in (
        [{"id": "1", "name": "../x", "kind": "git"}],
        [{"id": "1", "name": "x", "kind": "shell"}],
        [{"id": "../1", "name": "x", "kind": "git"}],
        [{"id": "1", "name": "x", "kind": "mcp", "server": "a/b"}],
        ["query"],
        "query",
    ):
        with pytest.raises(OperationError, match="技能列表无效"):
            call(agent, "skills", "two", skills=bad)


def test_skills_reports_nothing_for_a_directory_that_is_not_this_employees(agent):
    (agent.root / "foreign/.agents/skills/query").mkdir(parents=True)
    (agent.root / "foreign/.agents/skills/query/SKILL.md").write_text("# query\n")
    asked = [{"id": "1", "name": "query", "kind": "git"}]
    assert call(agent, "skills", "foreign", skills=asked)["present"] == []
    assert call(agent, "skills", "nowhere", skills=asked)["present"] == []
    agent.assistant_only = True
    with pytest.raises(OperationError, match="不支持的工作区操作"):
        call(agent, "skills", "foreign", skills=asked)


def changed_session(agent):
    """有各种未提交改动的会话 worktree：改了、删了、新加的文件，凭据名的未跟踪文件与构建产物。"""
    one = dev_repo(agent)
    tree = worktree.ensure(one, "s1")
    (tree / "old.py").write_text("gone = True\n")
    git(tree, "add", ".")
    git(tree, "commit", "-q", "-m", "work")
    (tree / "app.py").write_text("print('session')\n")
    (tree / "old.py").unlink()
    (tree / "notes.md").write_text("draft\n")
    (tree / ".env.local").write_text("TOKEN=synthetic\n")
    (tree / "dist").mkdir()
    (tree / "dist" / "bundle.js").write_text("built")
    return one, tree


def assert_restored(moved):
    assert (moved / "app.py").read_text() == "print('session')\n"
    assert (moved / "notes.md").read_text() == "draft\n"
    assert not (moved / "old.py").exists()
    # 凭据名的未跟踪文件与被忽略的构建产物不随换机走。
    assert not (moved / ".env.local").exists() and not (moved / "dist").exists()
    status = git(moved, "status", "--porcelain", "--untracked-files=normal").splitlines()
    assert sorted(line.strip() for line in status) == ["?? notes.md", "D old.py", "M app.py"]
    # 放回的是工作树，暂存区还是 HEAD。
    assert git(moved, "diff", "--cached", "--name-only") == ""


def test_ping_reports_that_uncommitted_worktree_changes_can_be_restored(agent):
    assert agent.dispatch({"type": "ping"})["worktree_uncommitted"] == 1


def test_changed_worktree_travels_as_git_only_and_its_changes_are_restored_on_first_use(agent):
    one, tree = changed_session(agent)
    call(agent, "init", "two")
    sync(agent, "one", "two", final=False, tolerant=True, worktree_uncommitted=True)
    sync(agent, "one", "two", worktree_uncommitted=True)
    two = agent.root / "two"
    moved = two / WORKTREES_DIR / "s1"
    # 改动随主仓库的 .git 走（存成提交），worktree 本身和干净的一样只带 .git。
    assert sorted(p.name for p in moved.iterdir()) == [".git"]
    ref = f"{worktree.UNCOMMITTED_REF}/s1"
    saved = git(two, "rev-parse", ref)
    mark = (two / ".git" / "worktrees" / "s1" / "coreman-rebuild").read_text().split()
    assert mark == [git(one, "rev-parse", f"{worktree.BRANCH_PREFIX}s1"), saved]
    assert worktree.ensure(two, "s1") == moved
    assert_restored(moved)
    assert git(two, "for-each-ref", worktree.UNCOMMITTED_REF) == ""
    # 源节点上文件都在：下一轮不检出、不动工作树（只有删除的改动也一样），引用随之清掉。
    assert worktree.ensure(one, "s1") == tree
    assert not (tree / "old.py").exists() and (tree / ".env.local").exists()
    assert git(one, "for-each-ref", worktree.UNCOMMITTED_REF) == ""


@pytest.mark.parametrize("changed", [True, False])
def test_switching_again_before_first_use_keeps_the_session_intact(agent, changed):
    """换过来还没用到（工作树里只有 .git）又换一次：不当成「文件全删了」，存着的改动原样接着带。"""
    if changed:
        one, _ = changed_session(agent)
    else:
        one = dev_repo(agent)
        worktree.ensure(one, "s1")
    call(agent, "init", "two")
    sync(agent, "one", "two", worktree_uncommitted=True)
    two = agent.root / "two"
    refs = git(two, "for-each-ref", worktree.UNCOMMITTED_REF)
    assert bool(refs) is changed
    call(agent, "init", "three")
    sync(agent, "two", "three", final=False, tolerant=True, worktree_uncommitted=True)
    sync(agent, "two", "three", worktree_uncommitted=True)
    for place in (two, agent.root / "three"):
        assert git(place, "for-each-ref", worktree.UNCOMMITTED_REF) == refs
        tree = place / WORKTREES_DIR / "s1"
        assert sorted(p.name for p in tree.iterdir()) == [".git"]
        assert worktree.ensure(place, "s1") == tree
        if changed:
            assert_restored(tree)
        else:
            assert (tree / "app.py").exists() and git(tree, "status", "--porcelain") == ""


def test_source_keeps_a_deletion_only_change_after_the_switch(agent):
    one = dev_repo(agent)
    tree = worktree.ensure(one, "s1")
    (tree / "app.py").unlink()
    call(agent, "init", "two")
    sync(agent, "one", "two", worktree_uncommitted=True)
    assert worktree.ensure(one, "s1") == tree
    assert not (tree / "app.py").exists()
    moved = agent.root / "two" / WORKTREES_DIR / "s1"
    assert worktree.ensure(agent.root / "two", "s1") == moved
    assert not (moved / "app.py").exists() and (moved / ".gitignore").exists()


def test_changed_worktree_without_the_flag_still_travels_whole(agent):
    one, _ = changed_session(agent)
    call(agent, "init", "two")
    sync(agent, "one", "two")
    two = agent.root / "two"
    moved = two / WORKTREES_DIR / "s1"
    assert (moved / "app.py").read_text() == "print('session')\n"
    # 内容已经和存下的一样：第一次用到时只删引用。
    assert worktree.ensure(two, "s1") == moved
    assert_restored(moved)
    assert git(two, "for-each-ref", worktree.UNCOMMITTED_REF) == ""


def test_full_copy_carries_uncommitted_worktree_changes_through_git(agent):
    """整包复制不带 worktree 目录：改动存成提交随 .git 过去，目标重建 worktree 时放回。"""
    one, _ = changed_session(agent)
    manifest = call(agent, "export", "one")["manifest"]
    paths = [entry["path"] for entry in manifest]
    assert not any(path.startswith(WORKTREES_DIR) for path in paths)
    two = agent.root / "two"
    for entry in manifest:
        source, target = one / entry["path"], two / entry["path"]
        if source.is_dir() and not source.is_symlink():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target, follow_symlinks=False)
    # 源节点在另一台机器上：这里看不到它的 worktree。
    shutil.rmtree(one)
    moved = worktree.ensure(two, "s1")
    assert moved == two / WORKTREES_DIR / "s1"
    assert git(moved, "branch", "--show-current") == worktree.BRANCH_PREFIX + "s1"
    assert_restored(moved)
    assert git(two, "for-each-ref", worktree.UNCOMMITTED_REF) == ""


def test_export_fails_when_uncommitted_changes_cannot_be_saved(agent, monkeypatch, caplog):
    changed_session(agent)
    monkeypatch.setattr(worktree, "UNCOMMITTED_LIMIT", 1)
    caplog.set_level(logging.WARNING, logger="coreman-runtime")
    with pytest.raises(OperationError, match="有 1 个会话的 worktree 里没提交的改动存不下来"):
        call(agent, "export", "one")
    with pytest.raises(OperationError, match="有 1 个会话的 worktree"):
        call(agent, "export", "one", delta=True, worktree_uncommitted=True)
    assert "worktree s1 not saved: 未跟踪文件合计超过上限" in caplog.text


def test_export_names_the_link_in_git_metadata_instead_of_blaming_sessions(agent, caplog):
    """仓库的 .git 里有符号链接时整个仓库都看不了：报的是这个原因，日志写明是哪个链接。"""
    one, _ = changed_session(agent)
    backup = one / ".git" / "backup"
    backup.mkdir()
    (backup / "AGENTS.md").write_text("rules\n")
    (backup / "CLAUDE.md").symlink_to("AGENTS.md")
    caplog.set_level(logging.WARNING, logger="coreman-runtime")
    with pytest.raises(OperationError, match="Git 元数据包含不安全链接") as raised:
        call(agent, "export", "one")
    assert "存不下来" not in str(raised.value)
    assert "git metadata has a symlink: .git/backup/CLAUDE.md" in caplog.text
    # 删掉链接就能换。
    (backup / "CLAUDE.md").unlink()
    call(agent, "export", "one")


def test_saved_changes_stay_when_the_worktree_moved_on(agent):
    one, tree = changed_session(agent)
    assert worktree.save_uncommitted(one, tree)
    ref = f"{worktree.UNCOMMITTED_REF}/s1"
    saved = git(one, "rev-parse", ref)
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "moved on")
    worktree.restore_uncommitted(one, tree)
    # HEAD 已经不是存下时的父提交：不动工作树，引用留着可手动找回。
    assert git(one, "rev-parse", ref) == saved
    assert git(tree, "status", "--porcelain") == ""


def respelled_agent(tmp_path):
    """节点配置里的工作目录根与磁盘上的写法只差大小写。只有不分大小写的盘上才有这种事：区分
    大小写的盘上跳过。"""
    agent = make_agent(tmp_path)
    respelled = agent.root.with_name(agent.root.name.upper())
    if not respelled.is_dir():
        pytest.skip("文件系统区分大小写")
    agent.root = respelled.resolve()
    return agent


def test_worktree_changes_are_saved_when_the_root_is_spelled_differently(tmp_path):
    """Git 记在 worktree 里的是系统给的写法，和节点配置的工作目录根按字符串对不上：照样认它是
    这个仓库的会话，改动存进主仓库随整包复制走。"""
    agent = respelled_agent(tmp_path)
    one, tree = changed_session(agent)
    if str(agent.root) in (tree / ".git").read_text():
        pytest.skip("这里的 Git 照传给它的写法记路径")
    manifest = call(agent, "export", "one")["manifest"]
    assert not any(entry["path"].startswith(WORKTREES_DIR) for entry in manifest)
    assert git(one, "for-each-ref", "--format=%(refname)", worktree.UNCOMMITTED_REF) == (
        f"{worktree.UNCOMMITTED_REF}/s1"
    )
    # 增量同步时照样按干净的处理：只带 .git，改动随主仓库走。
    paths = [
        entry["path"]
        for entry in call(agent, "export", "one", delta=True, worktree_uncommitted=True)["manifest"]
    ]
    assert f"{WORKTREES_DIR}/s1/.git" in paths
    assert f"{WORKTREES_DIR}/s1/app.py" not in paths


def test_export_fails_for_a_session_worktree_of_an_unknown_repository(agent, tmp_path, caplog):
    """会话 worktree 的元数据目录还在、却不在工作目录里的哪个仓库下：改动存不了，不能当作没有。"""
    one, tree = changed_session(agent)
    outside = tmp_path / "elsewhere" / ".git" / "worktrees" / "s1"
    outside.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {outside}\n")
    caplog.set_level(logging.WARNING, logger="coreman-runtime")
    with pytest.raises(OperationError, match="有 1 个会话的 worktree 里没提交的改动存不下来"):
        call(agent, "export", "one")
    assert "worktree s1 not saved: unknown repo" in caplog.text
    # 元数据目录已经不在的（残留目录）照旧跳过，不拦换机。
    shutil.rmtree(outside)
    call(agent, "export", "one")
