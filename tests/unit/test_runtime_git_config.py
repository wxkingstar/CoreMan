"""只读查看 Git 前的配置核对：Git 会读配置的每个地方、认的每种写法都要核对到。"""

import pytest

from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, git, make_agent


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture
def repo(agent):
    call(agent, "init", "one")
    one = agent.root / "one"
    git(one, "init", "-q", "-b", "main")
    (one / "notes.md").write_text("mine\n")
    git(one, "add", ".")
    git(one, "commit", "-q", "-m", "init")
    return one


def append(path, text):
    path.write_text((path.read_text() if path.exists() else "") + text)


def refused(agent):
    for kind, extra in (("git-status", {}), ("git-diff", {"path": "notes.md"})):
        with pytest.raises(OperationError, match="Git 配置含不受支持的"):
            call(agent, kind, "one", **extra)


@pytest.mark.parametrize(
    "text",
    [
        "[core]\n\tworktree = {0}\n",
        "[core] worktree = {0}\n",
        "[CORE]WorkTree={0}\n",
        '[filter "x"] clean = cat\n',
        "[filter.x]\n\tclean = cat\n",
        '[remote "origin"] proxy = http://192.0.2.1\n',
    ],
)
@pytest.mark.parametrize("where", ["config", "config.worktree"])
def test_every_place_git_reads_configuration_from_is_checked(agent, repo, tmp_path, where, text):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "notes.md").write_text("theirs\n")
    if where == "config.worktree":
        append(repo / ".git/config", "[extensions]\n\tworktreeConfig = true\n")
    append(repo / ".git" / where, text.format(outside))
    refused(agent)


def test_configuration_of_a_linked_worktree_is_checked(agent, repo):
    git(repo, "worktree", "add", "-q", "-b", "side", str(repo / ".coreman-worktrees/s1"))
    git(repo, "config", "extensions.worktreeConfig", "true")
    append(repo / ".git/worktrees/s1/config.worktree", '[filter "x"] clean = cat\n')
    refused(agent)


def test_ordinary_configuration_is_still_accepted(agent, repo):
    git(repo, "remote", "add", "origin", "https://git.example.com/a/b.git")
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree", "core.sparseCheckout", "false")
    append(repo / ".git/config", "[user] name = 张三 # 备注\n[core]\n\tquotePath\n")
    (repo / "notes.md").write_text("changed\n")
    status = call(agent, "git-status", "one")
    assert status["remote"] == "https://git.example.com/a/b.git"
    assert {"path": "notes.md", "status": " M"} in status["files"]


@pytest.mark.parametrize("where", ["config", "config.worktree"])
def test_broken_configuration_is_refused(agent, repo, where):
    append(repo / ".git" / where, "[core\n")
    with pytest.raises(OperationError, match="Git 配置无效"):
        call(agent, "git-status", "one")
