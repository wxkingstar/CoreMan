"""增量同步之后：git worktree 记的绝对路径改成目标这边的；查技能文件在不在目标目录里。"""

import json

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
