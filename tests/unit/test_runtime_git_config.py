"""只读查看 Git 前的配置核对：Git 会读配置的每个地方、认的每种写法都要核对到。"""

import os

import pytest

from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import Workspace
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


@pytest.fixture
def program(tmp_path):
    """仓库配置里登记的命令；被执行过就留下记号。"""
    ran = tmp_path / "ran"
    path = tmp_path / "program"
    path.write_text(f"#!/bin/sh\ntouch '{ran}'\ncat\n")
    path.chmod(0o755)
    return path, ran


def nested(repo, program):
    """仓库里套一个嵌套仓库，它自己的配置里登记了命令，里面有没提交的改动。"""
    inner = repo / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "main")
    (inner / "data.txt").write_text("one\n")
    (inner / ".gitattributes").write_text("data.txt filter=x diff=x\n")
    git(inner, "add", ".")
    git(inner, "commit", "-q", "-m", "inner")
    git(repo, "add", "inner")
    git(repo, "commit", "-q", "-m", "nested")
    append(inner / ".git/config", f'[filter "x"]\n\tclean = {program}\n')
    append(inner / ".git/config", f'[diff "x"]\n\ttextconv = {program}\n')
    # 大小不变、修改时间变了：Git 要读内容才知道有没有改。
    (inner / "data.txt").write_text("two\n")
    os.utime(inner / "data.txt", (1_700_000_000, 1_700_000_000))
    return inner


@pytest.mark.parametrize("submodule", ["short", "log", "diff"])
def test_viewing_changes_does_not_run_programs_of_a_nested_repository(
    agent, repo, program, submodule
):
    program, ran = program
    inner = nested(repo, program)
    git(repo, "config", "diff.submodule", submodule)
    call(agent, "git-status", "one")
    call(agent, "git-diff", "one", path="inner")
    assert not ran.exists()
    # 嵌套仓库指向的提交变了，仍然看得到。
    git(inner, "commit", "-q", "--allow-empty", "-m", "next")
    ran.unlink(missing_ok=True)  # 上面这次提交是用例自己做的，会用到嵌套仓库的配置
    assert {"path": "inner", "status": " M"} in call(agent, "git-status", "one")["files"]
    assert "+Subproject commit" in call(agent, "git-diff", "one", path="inner")["diff"]
    assert not ran.exists()


def test_viewing_history_does_not_run_the_signature_program(agent, repo, program):
    program, ran = program
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    signature = "-----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    raw = (
        f"tree {tree}\nauthor t <t@example.com> 1700000000 +0000\n"
        f"committer t <t@example.com> 1700000000 +0000\ngpgsig {signature}\n\nsigned\n"
    )
    (repo.parent / "commit").write_text(raw)
    commit = git(repo, "hash-object", "-t", "commit", "-w", str(repo.parent / "commit"))
    git(repo, "update-ref", "HEAD", commit)
    git(repo, "config", "log.showSignature", "true")
    git(repo, "config", "gpg.program", str(program))
    assert call(agent, "git-status", "one")["head"]["subject"] == "signed"
    assert not ran.exists()


def test_configured_hooks_are_refused(agent, repo):
    append(repo / ".git/config", '[hook "x"]\n\tcommand = true\n\tevent = post-index-change\n')
    refused(agent)


def test_repository_configuration_cannot_allow_a_transport(agent, repo):
    git(repo, "config", "protocol.file.allow", "always")
    workspace = Workspace(
        agent, {"type": "workspace-git-status", "working_dir": "one", "bot_id": "b1"}
    )
    with pytest.raises(OperationError):
        workspace.git(["ls-remote", repo.as_uri()])


def test_transfer_keeps_a_worktree_whose_nested_repository_has_changes(agent, repo, program):
    """不进嵌套仓库看，就不能把里面有改动的会话当成干净的、只带元数据。"""
    program, _ = program
    nested(repo, program)
    tree = repo / ".coreman-worktrees/s1"
    git(repo, "worktree", "add", "-q", "-b", "side", str(tree))
    git(repo, "clone", "-q", str(repo / "inner"), str(tree / "inner"))
    (tree / "inner/data.txt").write_text("changed there\n")
    export = call(agent, "export", "one", delta=True)
    paths = {entry["path"] for entry in export["manifest"]}
    assert ".coreman-worktrees/s1/inner/data.txt" in paths
