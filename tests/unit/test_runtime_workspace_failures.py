"""写到一半失败时：原来的文件要保住、不留残件；建不了 worktree 时命令要说清楚、不能当成功。"""

import errno
import json
import os
import resource
import shutil
from contextlib import contextmanager

import pytest

from runtime_daemon import worktree
from runtime_daemon.agent import OperationError
from runtime_daemon.workspace import MARKER, OWNERS_DIR
from tests.unit import test_runtime_worktree as repositories
from tests.unit.runtime_delta_helpers import call, make_agent
from tests.unit.test_runtime_delta_bounds import plan, ship
from tests.unit.test_runtime_worktree import git

identity = repositories.identity
remote, repo = repositories.remote, repositories.repo


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture(params=["disk-full", "rename-fails"])
def failing(request, monkeypatch):
    """写盘失败的两种时候：内容只写进去几个字节就满了；写完了，改名换上去时失败。"""

    @contextmanager
    def full():
        # 限制单个文件的大小：超出的写入由系统报错，不管代码用哪种写法。
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (8, hard))
        try:
            yield
        finally:
            resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

    @contextmanager
    def refused():
        def replace(*_args, **_kwargs):
            raise OSError(errno.EIO, "input/output error")

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", replace)
            yield

    return full if request.param == "disk-full" else refused


def contents(folder):
    """folder 下每个文件的内容（链接不看）：多出来的残件、变了的内容都看得出来。"""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def test_saving_a_file_that_fails_keeps_the_original(agent, failing):
    call(agent, "init", "one", content="# 原来的规则\n" * 20)
    one = agent.root / "one"
    before = contents(one)
    known = call(agent, "read", "one", path="AGENTS.md")["hash"]
    save = {"path": "AGENTS.md", "content": "# 新的规则\n" * 20, "expected_hash": known}

    with failing(), pytest.raises(OperationError, match="工作区操作失败"):
        call(agent, "write", "one", **save)
    with failing(), pytest.raises(OperationError, match="工作区操作失败"):
        call(agent, "write", "one", path="notes.md", content="x" * 100, expected_hash=None)

    assert contents(one) == before
    assert call(agent, "write", "one", **save)["success"] is True
    assert (one / "AGENTS.md").read_text() == "# 新的规则\n" * 20


def test_initialising_again_that_fails_keeps_the_ownership_marker(agent, failing):
    call(agent, "init", "one")
    one = agent.root / "one"
    before = contents(one)

    with failing(), pytest.raises(OperationError, match="工作区操作失败"):
        call(agent, "init", "one", transfer_id="t1")

    assert contents(one) == before
    assert call(agent, "info", "one")["owned"] is True


def test_ownership_record_that_cannot_be_written_keeps_the_previous_one(agent, failing):
    """个人助理的目录按目录之外的登记认归属：写坏了，这个目录以后谁都删不掉。"""
    agent.assistant_only = True
    call(agent, "init", "one")
    records = agent.root / OWNERS_DIR
    before = contents(records)
    assert len(before) == 1
    shutil.rmtree(agent.root / "one")

    with failing(), pytest.raises(OperationError, match="工作区操作失败"):
        call(agent, "init", "one")

    assert contents(records) == before


def test_sync_that_cannot_mark_the_target_changes_nothing(agent, failing):
    for name in ("one", "two"):
        call(agent, "init", name)
    one, two = agent.root / "one", agent.root / "two"
    (one / "new.txt").write_text("new\n")
    transfer, export, planned = plan(agent)
    ship(agent, transfer, export, planned)
    before = contents(two)
    apply = {"action": "apply", "transfer_id": transfer, "final": True, "delta": True}

    with failing(), pytest.raises(OperationError, match="工作区操作失败"):
        call(agent, "delta", "two", **apply)

    assert contents(two) == before
    assert "syncing" not in json.loads((two / MARKER).read_text())
    # 这一遍还能接着做完。
    assert call(agent, "delta", "two", **apply)["applied"] == 1
    assert (two / "new.txt").read_text() == "new\n"


# ---- coreman-worktree ----


def test_command_says_so_when_the_repository_has_no_commits(tmp_path, monkeypatch, capsys):
    """照常输出主检出的路径的话，几个会话就都在主检出里改了。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "main")
    monkeypatch.setenv(worktree.SESSION_ENV, "s1")

    assert worktree.main([str(empty)]) == 1

    out, err = capsys.readouterr()
    assert out == "" and "还没有任何提交" in err


def test_command_says_so_when_the_worktree_cannot_be_made(repo, monkeypatch, capsys):
    # 会话的位置上已经有别的东西，不能往里建。
    taken = repo / worktree.DIRECTORY / "s1"
    taken.mkdir(parents=True)
    (taken / "notes.md").write_text("draft\n")
    monkeypatch.setenv(worktree.SESSION_ENV, "s1")

    assert worktree.main([str(repo)]) == 1

    out, err = capsys.readouterr()
    assert out == "" and "目录已存在" in err
    assert (taken / "notes.md").read_text() == "draft\n"
