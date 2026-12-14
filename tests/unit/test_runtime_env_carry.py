"""环境跟着走（节点一侧）：平台点名的依赖目录随增量同步原样带走。"""

import os
import shutil
import sys
import uuid

import pytest

from runtime_daemon import envsync
from runtime_daemon.agent import OperationError
from tests.unit.runtime_delta_helpers import call, make_agent, sync


@pytest.fixture
def agent(tmp_path):
    return make_agent(tmp_path)


@pytest.fixture(autouse=True)
def test_interpreter_is_known(monkeypatch):
    """测试用的解释器（sys.executable）所在的目录当作认得的解释器目录。"""
    folders = {os.path.dirname(sys.executable), os.path.dirname(os.path.realpath(sys.executable))}
    monkeypatch.setattr(
        "runtime_daemon.envsync.INTERPRETER_ROOTS",
        envsync.INTERPRETER_ROOTS + tuple(sorted(folders)),
    )


@pytest.fixture
def pair(agent):
    """源目录 one 有一个 Node 项目和一个虚拟环境；目标目录 two 是空的基准。"""
    call(agent, "init", "one")
    one = agent.root / "one"
    modules = one / "web/node_modules"
    (modules / "left-pad/node_modules/inner").mkdir(parents=True)
    (modules / "left-pad/index.js").write_text("module.exports = 1\n")
    (modules / "left-pad/node_modules/inner/index.js").write_text("module.exports = 2\n")
    (modules / "certs").mkdir()
    (modules / "certs/cacert.pem").write_text("-----BEGIN CERTIFICATE-----\n")
    (modules / ".bin").mkdir()
    (modules / ".bin/left-pad").symlink_to("../left-pad/index.js")
    (modules / ".cache/babel").mkdir(parents=True)
    (modules / ".cache/babel/x.json").write_text("{}")
    (modules / "pkg/.ssh").mkdir(parents=True)
    (modules / "pkg/.ssh/id_rsa").write_text("not a dependency\n")
    (modules / "pkg/.coreman-tmp-private").write_text("{}")
    (one / "web/package.json").write_text("{}")
    venv = one / "api/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to(sys.executable)
    (venv / "bin/python3").symlink_to("python")
    (venv / "lib/site-packages/pkg/__pycache__").mkdir(parents=True)
    (venv / "lib/site-packages/pkg/__init__.py").write_text("x = 1\n")
    (venv / "lib/site-packages/pkg/__pycache__/__init__.cpython-312.pyc").write_bytes(b"\x00")
    (venv / "lib/elsewhere").symlink_to("/etc")
    call(agent, "init", "two")
    return one, agent.root / "two"


CARRY = ["web/node_modules", "api/.venv"]


def test_dependency_directories_stay_behind_unless_named(agent, pair):
    paths = {e["path"] for e in call(agent, "export", "one", delta=True)["manifest"]}
    assert "web/package.json" in paths
    assert not any("node_modules" in p or ".venv" in p for p in paths)


def test_named_dependency_directories_are_listed(agent, pair):
    manifest = call(agent, "export", "one", delta=True, carry=CARRY)["manifest"]
    entries = {e["path"]: e for e in manifest}
    assert {
        "web/node_modules/left-pad/index.js",
        # 嵌套的 node_modules、名字像凭据的文件都是依赖的一部分。
        "web/node_modules/left-pad/node_modules/inner/index.js",
        "web/node_modules/certs/cacert.pem",
        "api/.venv/pyvenv.cfg",
        "api/.venv/lib/site-packages/pkg/__init__.py",
    } <= set(entries)
    assert entries["web/node_modules/.bin/left-pad"]["link"] == "../left-pad/index.js"
    # 指向解释器的绝对链接照原样带；别处的绝对链接不带。
    assert entries["api/.venv/bin/python"]["link"] == sys.executable
    assert entries["api/.venv/bin/python3"]["link"] == "python"
    assert "api/.venv/lib/elsewhere" not in entries
    # 别的排除照常：缓存、凭据目录、平台自己的名字，在依赖目录里也不带。
    for skipped in ("__pycache__", ".cache", ".ssh", ".coreman-"):
        assert not any(skipped in path for path in entries), skipped


def test_only_one_of_two_can_be_named(agent, pair):
    paths = {
        e["path"]
        for e in call(agent, "export", "one", delta=True, carry=["web/node_modules"])["manifest"]
    }
    assert "web/node_modules/left-pad/index.js" in paths
    assert not any(p.startswith("api/.venv") for p in paths)


@pytest.mark.parametrize(
    "bad",
    [
        ["../one/web/node_modules"],
        ["/abs/node_modules"],
        ["web/src"],
        ["web//node_modules"],
        [".ssh/node_modules"],
        [".coreman-memory/node_modules"],
        [".git/node_modules"],
        ["web/node_modules/left-pad/node_modules"],
        [7],
        ["web/node_modules"] * 51,
        "web/node_modules",
    ],
)
def test_carry_list_is_validated(agent, pair, bad):
    with pytest.raises(OperationError, match="迁移参数无效"):
        call(agent, "export", "one", delta=True, carry=bad)


def test_carry_is_ignored_outside_delta_mode(agent, pair):
    paths = {e["path"] for e in call(agent, "export", "one", carry=CARRY)["manifest"]}
    assert not any("node_modules" in p for p in paths)


def test_sync_carries_and_later_updates_the_dependency_directories(agent, pair):
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    assert (two / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 1\n"
    assert os.readlink(two / "web/node_modules/.bin/left-pad") == "../left-pad/index.js"
    assert os.readlink(two / "api/.venv/bin/python") == sys.executable
    assert os.readlink(two / "api/.venv/bin/python3") == "python"
    assert (two / "api/.venv/lib/site-packages/pkg/__init__.py").exists()
    assert not (two / "web/node_modules/pkg/.ssh").exists()
    # 源上升级了一个包、删了两个文件：目标跟着变。目标自己的字节码缓存不动；名字像凭据的文件
    # 只收不删（与增量同步别处同一条规则）。
    (one / "web/node_modules/left-pad/index.js").write_text("module.exports = 3\n")
    (one / "web/node_modules/left-pad/node_modules/inner/index.js").unlink()
    (one / "web/node_modules/certs/cacert.pem").unlink()
    cache = two / "api/.venv/lib/site-packages/pkg/__pycache__"
    cache.mkdir()
    (cache / "__init__.cpython-312.pyc").write_bytes(b"\x01")
    planned, _ = sync(agent, "one", "two", carry=CARRY)
    assert planned["need"] == ["web/node_modules/left-pad/index.js"] and planned["remove"] == 1
    assert (two / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 3\n"
    assert not (two / "web/node_modules/left-pad/node_modules").exists()
    assert (two / "web/node_modules/certs/cacert.pem").exists()
    assert (cache / "__init__.cpython-312.pyc").exists()


def test_without_the_names_the_targets_own_dependencies_are_left_alone(agent, pair):
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    (one / "web/node_modules/left-pad/index.js").write_text("module.exports = 3\n")
    planned, _ = sync(agent, "one", "two")
    assert planned["need"] == [] and planned["remove"] == 0
    assert (two / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 1\n"


def test_presync_only_adds_inside_a_carried_directory(agent, pair):
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    (one / "web/node_modules/left-pad/index.js").unlink()
    (one / "web/node_modules/new.js").write_text("module.exports = 4\n")
    planned, _ = sync(agent, "one", "two", final=False, tolerant=True, carry=CARRY)
    assert planned["need"] == ["web/node_modules/new.js"] and planned["remove"] == 0
    assert (two / "web/node_modules/left-pad/index.js").exists()
    assert (two / "web/node_modules/new.js").exists()


def test_dependency_directory_of_a_dev_mode_worktree_can_be_carried(agent, pair):
    one, two = pair
    tree = one / ".coreman-worktrees/feat-x"
    (tree / "node_modules/dep").mkdir(parents=True)
    (tree / "node_modules/dep/index.js").write_text("module.exports = 5\n")
    (tree / "app.js").write_text("require('dep')\n")
    sync(agent, "one", "two", carry=[".coreman-worktrees/feat-x/node_modules"])
    moved = two / ".coreman-worktrees/feat-x/node_modules/dep/index.js"
    assert moved.read_text() == "module.exports = 5\n"


def test_target_refuses_a_virtualenv_whose_interpreter_it_does_not_have(agent, pair):
    one, two = pair
    (one / "api/.venv/bin/python").unlink()
    (one / "api/.venv/bin/python").symlink_to("/usr/local/lib/nonexistent/bin/python3")
    with pytest.raises(OperationError, match="没有这个虚拟环境用的解释器"):
        sync(agent, "one", "two", carry=CARRY)
    # 比对阶段就拒绝：目标目录一个字节都没动。
    assert not (two / "api").exists() and not (two / "web").exists()


def test_absolute_links_are_refused_anywhere_else(agent, pair):
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "delta": True, "carry": CARRY}
    for path, link in [
        ("api/.venv/lib/python", sys.executable),
        ("web/node_modules/.bin/python", sys.executable),
        # 只有虚拟环境的 bin/ 才算：node_modules 下面叫 bin 的目录不算。
        ("web/node_modules/bin/python", sys.executable),
        ("api/.venv/bin/sh", sys.executable),
        # 名字是解释器，指向的却不是。
        ("api/.venv/bin/python", "/bin/sh"),
        ("api/.venv/bin/python", "/usr/bin/../bin/python3"),
    ]:
        with pytest.raises(OperationError, match="迁移链接越界"):
            call(agent, "delta", "two", manifest=[{"path": path, "link": link}], **kw)
    # 没点名带走时，同一个链接照旧被拒绝。
    kw.pop("carry")
    with pytest.raises(OperationError, match="不允许访问"):
        call(
            agent,
            "delta",
            "two",
            manifest=[{"path": "api/.venv/bin/python", "link": sys.executable}],
            **kw,
        )


def test_carried_directory_that_is_a_link_on_the_target_is_replaced_not_followed(
    agent, pair, tmp_path
):
    """目标目录里的东西员工写得到：依赖目录的位置被它换成了指向别处的链接。"""
    one, two = pair
    outside = tmp_path / "outside"
    (outside / "left-pad").mkdir(parents=True)
    (outside / "left-pad/index.js").write_text("别人的文件\n")
    (outside / "keep.txt").write_text("别人的文件\n")
    (two / "web").mkdir()
    (two / "web/node_modules").symlink_to(outside)
    sync(agent, "one", "two", carry=CARRY)
    assert not (two / "web/node_modules").is_symlink()
    assert (two / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 1\n"
    assert (outside / "left-pad/index.js").read_text() == "别人的文件\n"
    assert (outside / "keep.txt").exists()


def test_carry_passes_the_case_folding_checks(agent, pair, monkeypatch):
    """不分大小写的盘上，名字按折叠后的写法再过一遍规则：带走的目录照样放行。在分大小写的盘上
    跑测试时也要走到这条路，所以把探测换成固定结果。"""
    from runtime_daemon import delta

    monkeypatch.setattr(delta, "folding", lambda root: True)
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    assert (two / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 1\n"
    assert (two / "api/.venv/lib/site-packages/pkg/__init__.py").exists()
    # 没点名带走时，折叠之后落在依赖目录里的名字照旧被拒绝。
    with pytest.raises(OperationError, match="该文件路径不允许访问"):
        call(
            agent,
            "delta",
            "two",
            action="plan",
            transfer_id=str(uuid.uuid4()),
            delta=True,
            manifest=[{"path": "api/.VENV/bin/python3", "link": "python"}],
        )


def test_the_two_lists_of_dependency_names_agree():
    from runtime_daemon import envsync, workspace

    assert set(envsync.DEPENDENCY_DIRS) == set(workspace.DEPENDENCY_NAMES)


def test_interpreter_links_are_never_resolved_on_validation(agent, pair, monkeypatch):
    from pathlib import Path

    resolved = []
    original = Path.resolve

    def spy(self, *args, **kwargs):
        resolved.append(str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy)
    call(
        agent,
        "delta",
        "two",
        action="plan",
        transfer_id=str(uuid.uuid4()),
        delta=True,
        carry=CARRY,
        manifest=[{"path": "api/.venv/bin/python", "link": sys.executable}],
    )
    assert sys.executable not in resolved


def test_interpreter_check_reads_the_link_only_with_carry_and_survives_a_swap(
    agent, pair, monkeypatch
):
    from runtime_daemon.workspace import Workspace

    one, _ = pair
    plain = Workspace(agent, {"working_dir": "one", "bot_id": "b1", "delta": True})
    carried = Workspace(
        agent, {"working_dir": "one", "bot_id": "b1", "delta": True, "carry": CARRY}
    )
    reads = []
    real = Workspace.readlink_interpreter

    def spy(self, rel, target):
        reads.append(rel)
        return real(self, rel, target)

    monkeypatch.setattr(Workspace, "readlink_interpreter", spy)
    (one / "plainlink").symlink_to(sys.executable)
    with pytest.raises(OperationError):
        plain.path("plainlink", allow_link=True, transfer=True)
    assert reads == []
    carried.path("api/.venv/bin/python", allow_link=True, transfer=True)
    assert reads == ["api/.venv/bin/python"]
    monkeypatch.setattr(Workspace, "readlink_interpreter", real)

    def swapped(path, *args, **kwargs):
        raise OSError("changed under us")

    monkeypatch.setattr(os, "readlink", swapped)
    assert (
        carried.readlink_interpreter("api/.venv/bin/python", one / "api/.venv/bin/python") is False
    )


def test_target_refuses_a_relative_interpreter_link_whose_target_is_not_sent(agent, pair):
    kw = {"action": "plan", "transfer_id": str(uuid.uuid4()), "delta": True, "carry": CARRY}
    with pytest.raises(OperationError, match="没有这个虚拟环境用的解释器"):
        call(
            agent,
            "delta",
            "two",
            manifest=[{"path": "api/.venv/bin/python3", "link": "python"}],
            **kw,
        )
    both = [
        {"path": "api/.venv/bin/python", "link": sys.executable},
        {"path": "api/.venv/bin/python3", "link": "python"},
    ]
    call(agent, "delta", "two", manifest=both, **kw)


def test_a_carry_root_that_is_a_link_on_the_source_is_not_descended(agent, pair, tmp_path):
    one, _ = pair
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.js").write_text("别人的文件\n")
    (one / "extra").mkdir()
    (one / "extra/node_modules").symlink_to(outside)
    manifest = call(agent, "export", "one", delta=True, carry=[*CARRY, "extra/node_modules"])[
        "manifest"
    ]
    assert not any(e["path"].startswith("extra/node_modules/") for e in manifest)
    assert not any(e["path"] == "extra/node_modules" for e in manifest)


def test_target_only_private_names_inside_a_carried_root_are_left_alone(agent, pair):
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    root = two / "web/node_modules"
    (root / ".coreman-tmp-x").write_text("平台自己的\n")
    (root / ".ssh").mkdir()
    (root / ".ssh/id").write_text("目标自己的\n")
    sync(agent, "one", "two", carry=CARRY)
    assert (root / ".coreman-tmp-x").exists() and (root / ".ssh/id").exists()


def test_a_named_root_missing_on_the_source(agent, pair):
    one, two = pair
    sync(agent, "one", "two", carry=CARRY)
    shutil.rmtree(one / "web/node_modules")
    sync(agent, "one", "two", final=False, tolerant=True, carry=CARRY)
    assert (two / "web/node_modules/left-pad/index.js").exists()
    sync(agent, "one", "two", carry=CARRY)
    assert not (two / "web/node_modules/left-pad").exists()
    assert not (two / "web/node_modules/.bin").exists()
