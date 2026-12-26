"""工作目录有几种写法时照样能清理、能换机：只差大小写（macOS 默认的盘），或经过一个链接。"""

import os
import shutil

import pytest

from runtime_daemon import housekeeping, worktree
from tests.unit import test_runtime_housekeeping as checkouts
from tests.unit import test_runtime_worktree as repositories
from tests.unit.runtime_delta_helpers import call, make_agent
from tests.unit.test_runtime_housekeeping import (
    DAY,
    NOW,
    age,
    agent_tree,
    clone,
    review_checkout,
)
from tests.unit.test_runtime_worktree import commit_in, git, make_idle

identity = checkouts.identity
root, bare = checkouts.root, checkouts.bare
remote, repo = repositories.remote, repositories.repo


@pytest.fixture
def respell(monkeypatch):
    """把工作目录（`<根>/bot`）的根换个大小写的写法，要在一切准备好之后调。

    不分大小写的盘上换个写法就是同一个目录。区分大小写的盘上（CI 是 Linux）照样子造一份，再让系统
    把只差大小写的两个路径当成同一个文件；Git 仍是真的，照样按字符串核对路径。"""

    def go(directory):
        parent = directory.parent
        spelled = parent.with_name(parent.name.swapcase())
        if not spelled.exists():
            shutil.copytree(parent, spelled, symlinks=True)
            samefile = os.path.samefile

            def folded(first, second):
                return str(first).casefold() == str(second).casefold() or samefile(first, second)

            monkeypatch.setattr(os.path, "samefile", folded)
        return spelled / directory.name

    return go


def test_merged_session_worktree_goes_when_the_root_differs_only_in_case(repo, respell):
    tree = worktree.ensure(repo, "moved")
    commit_in(tree, "done.txt")
    git(tree, "push", "-q", "origin", "coreman/session-moved:main")
    make_idle(tree)
    # 从 Linux 节点换过来的仓库没有 core.ignorecase，与设成 false 一样。
    git(repo, "config", "core.ignorecase", "false")
    configured = respell(repo)
    worktree.refresh(configured)
    assert not tree.exists()
    assert "coreman/session-moved" not in git(configured, "branch")
    assert "moved" not in git(configured, "worktree", "list", "--porcelain")


def test_idle_review_checkout_goes_when_the_root_differs_only_in_case(root, bare, respell):
    tree = review_checkout(bare, root / "review" / "web-pr1")
    git(bare, "config", "core.ignorecase", "false")
    age(tree, 4 * DAY)
    age(bare / "worktrees" / tree.name, 4 * DAY)
    assert housekeeping.tidy(respell(root), NOW)["clone"] == 1
    assert not tree.exists() and not (bare / "worktrees" / tree.name).exists()


def test_idle_subagent_worktree_goes_when_the_root_differs_only_in_case(root, bare, respell):
    repo = clone(bare, root / "repos" / "api", deps=False)
    tree = agent_tree(repo, "done")
    git(repo, "config", "core.ignorecase", "false")
    age(tree, 4 * DAY)
    age(repo / ".git" / "worktrees" / tree.name, 4 * DAY)
    assert housekeeping.tidy(respell(root), NOW)["clone"] == 1
    assert not tree.exists()


def test_absolute_link_through_another_name_of_the_root_travels_as_relative(tmp_path):
    """链接里写的是工作目录的另一种写法（例如 macOS 的 /tmp 与 /private/tmp）：认得出指的是自己
    目录里的文件，改成相对的带走，换了节点照样指得到。"""
    agent = make_agent(tmp_path)
    call(agent, "init", "one")
    one = agent.root / "one"
    (one / "docs").mkdir()
    (one / "docs" / "notes.md").write_text("notes\n")
    alias = tmp_path / "alias"
    alias.symlink_to(agent.root)
    (tmp_path / "outside.md").write_text("theirs\n")
    (one / "latest.md").symlink_to(alias / "one" / "docs" / "notes.md")
    (one / "docs" / "again.md").symlink_to(alias / "one" / "docs" / "notes.md")
    (one / "outside.md").symlink_to(alias.parent / "outside.md")
    listed = call(agent, "export", "one")
    links = {entry["path"]: entry["link"] for entry in listed["manifest"] if "link" in entry}
    assert links["latest.md"] == "docs/notes.md" and links["docs/again.md"] == "notes.md"
    assert "outside.md" not in links and "outside.md" in listed["excluded"]
