"""节点上的文件收发：不盖掉半路冒出来的同名文件，中断的传输会清掉，只动归自己的工作目录。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from types import SimpleNamespace as NS

import pytest

from runtime_daemon import browser_files
from runtime_daemon.browser_files import BLOCK, Files
from runtime_daemon.daemon import RuntimeAgent
from tests.unit.runtime_daemon_support import make_daemon

HOUR = 3600


def transfer(number: int, name: str = "report.csv") -> dict:
    return {"path": name, "transfer_id": f"{number:032x}"}


def begin(files: Files, root, data: bytes, **target) -> dict:
    """开始一次取回并把内容写完，只差收尾。"""
    args = target or transfer(1)
    files.run(root, {**args, "action": "start", "size": len(data)})
    block = base64.b64encode(data).decode()
    files.run(root, {**args, "action": "write", "offset": 0, "data": block})
    return {**args, "action": "finish", "sha256": hashlib.sha256(data).hexdigest()}


def rewrite(path) -> None:
    """写进一样长的新内容：只看大小发现不了。修改时间直接指定，不靠文件系统的计时精度。"""
    path.write_bytes(b"x" * path.stat().st_size)
    os.utime(path, ns=(1, 1))


def names(root) -> set[str]:
    return {entry.name for entry in root.iterdir()}


@pytest.fixture
def files():
    store = Files()
    yield store
    for key in list(store.pending):
        store._drop(key)


@pytest.fixture
def clock(monkeypatch):
    now = NS(value=1000.0)
    monkeypatch.setattr(browser_files, "time", NS(monotonic=lambda: now.value))
    return now


# ---- 取进工作目录 ------------------------------------------------------------


def test_file_that_appeared_during_the_transfer_is_not_overwritten(tmp_path, files):
    finish = begin(files, tmp_path, b"from the browser")
    # 传输要几分钟，这期间员工自己生成了同名文件。
    (tmp_path / "report.csv").write_bytes(b"written by the employee")
    with pytest.raises(FileExistsError):
        files.run(tmp_path, finish)
    assert (tmp_path / "report.csv").read_bytes() == b"written by the employee"
    assert names(tmp_path) == {"report.csv"}


def test_file_swapped_right_after_saving_is_reported_as_failed(tmp_path, files, monkeypatch):
    """落位之后立刻被别的程序换掉：目录里的已经不是传来的那份，不能报成功。"""
    finish = begin(files, tmp_path, b"from the browser")
    link = os.link

    def swapped(source, target, **kw):
        link(source, target, **kw)
        (tmp_path / "other").write_bytes(b"someone else")
        os.replace(tmp_path / "other", tmp_path / target)

    monkeypatch.setattr(browser_files.os, "link", swapped)
    with pytest.raises(ValueError, match="file_changed"):
        files.run(tmp_path, finish)
    assert (tmp_path / "report.csv").read_bytes() == b"someone else"


def test_aborted_transfer_leaves_nothing_and_can_start_over(tmp_path, files):
    finish = begin(files, tmp_path, b"half")
    assert len(names(tmp_path)) == 1  # 隐藏的半截文件
    (part,) = files.pending.values()
    assert files.run(tmp_path, {**transfer(1), "action": "abort"}) == {}
    assert names(tmp_path) == set()
    # 打开的文件也还回去：节点常年不重启，漏一次少一个。
    for fd in (part["fd"], part["parent"]):
        with pytest.raises(OSError):
            os.fstat(fd)
    more = {**transfer(1), "action": "write", "offset": 4, "data": "QQ=="}
    with pytest.raises(KeyError):
        files.run(tmp_path, more)
    # 平台重发放弃也不报错；同一个编号可以重新来过。
    assert files.run(tmp_path, {**transfer(1), "action": "abort"}) == {}
    finish = begin(files, tmp_path, b"whole")
    files.run(tmp_path, finish)
    assert (tmp_path / "report.csv").read_bytes() == b"whole" and len(names(tmp_path)) == 1


def test_transfers_of_the_same_name_do_not_mix(tmp_path, files):
    """同一个文件名开了两次传输：各写各的，先收尾的算数；同一个编号不能重复开始。"""
    first = begin(files, tmp_path, b"first")
    with pytest.raises(ValueError, match="transfer_limit"):
        files.run(tmp_path, {**transfer(1), "action": "start", "size": 5})
    second = begin(files, tmp_path, b"second", **transfer(2))
    files.run(tmp_path, first)
    with pytest.raises(FileExistsError):
        files.run(tmp_path, second)
    assert (tmp_path / "report.csv").read_bytes() == b"first"
    assert names(tmp_path) == {"report.csv"}


def test_abandoned_transfer_is_cleared_after_an_hour(tmp_path, files, clock):
    begin(files, tmp_path, b"old", **transfer(1, "old.csv"))
    clock.value += HOUR - 1
    files.sweep()
    recent = begin(files, tmp_path, b"new", **transfer(2, "new.csv"))
    assert len(names(tmp_path)) == 2
    clock.value += 1
    files.sweep()
    assert len(names(tmp_path)) == 1
    # 还没到时限的那一个不受影响，照样能收尾。
    files.run(tmp_path, recent)
    assert names(tmp_path) == {"new.csv"}


def test_at_most_32_transfers_are_open_at_once(tmp_path, files):
    for number in range(32):
        files.run(tmp_path, {**transfer(number, f"f{number}.csv"), "action": "start", "size": 1})
    extra = {**transfer(32, "extra.csv"), "action": "start", "size": 1}
    with pytest.raises(ValueError, match="transfer_limit"):
        files.run(tmp_path, extra)
    assert len(names(tmp_path)) == 32
    files.run(tmp_path, {**transfer(0, "f0.csv"), "action": "abort"})
    assert files.run(tmp_path, extra) == {}


# ---- 送出工作目录 ------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o700, 0o610, 0o601])
def test_executables_are_not_sent_out(tmp_path, files, mode):
    path = tmp_path / "tool.bin"
    path.write_bytes(b"data")
    path.chmod(0o600)
    version = files.run(tmp_path, {"action": "inspect", "path": path.name})["version"]
    path.chmod(mode)
    read = {"action": "read", "version": version, "offset": 0, "length": 4}
    for request in ({"action": "inspect"}, read):
        with pytest.raises(ValueError, match="file_denied"):
            files.run(tmp_path, {**request, "path": path.name})


def inspected(files: Files, root, data: bytes) -> tuple:
    path = root / "report.csv"
    path.write_bytes(data)
    meta = files.run(root, {"action": "inspect", "path": path.name})
    return path, {"action": "read", "path": path.name, "version": meta["version"]}


def test_file_rewritten_between_blocks_is_refused(tmp_path, files):
    path, read = inspected(files, tmp_path, b"0123456789")
    first = files.run(tmp_path, {**read, "offset": 0, "length": 5})
    assert base64.b64decode(first["data"]) == b"01234"
    rewrite(path)
    with pytest.raises(ValueError, match="source_changed"):
        files.run(tmp_path, {**read, "offset": 5, "length": 5})


@pytest.mark.parametrize(
    ("offset", "length"),
    [(0, 0), (0, BLOCK + 1), (-1, 1), (BLOCK + 9, 2)],
    ids=["empty", "over_1mb", "before_start", "past_end"],
)
def test_block_outside_the_file_or_over_the_limit_is_refused(tmp_path, files, offset, length):
    _, read = inspected(files, tmp_path, bytes(BLOCK + 10))
    with pytest.raises(ValueError, match="source_changed"):
        files.run(tmp_path, {**read, "offset": offset, "length": length})
    # 正好一整块、正好读到末尾都可以。
    for good in ({"offset": 0, "length": BLOCK}, {"offset": BLOCK + 9, "length": 1}):
        assert files.run(tmp_path, {**read, **good})["data"]


def test_file_changed_while_a_block_is_being_read_is_refused(tmp_path, files, monkeypatch):
    path, read = inspected(files, tmp_path, b"0123456789")
    pread = os.pread

    def racing(fd, length, offset):
        raw = pread(fd, length, offset)
        if length == 5:
            rewrite(path)
        return raw

    monkeypatch.setattr(browser_files.os, "pread", racing)
    with pytest.raises(ValueError, match="source_changed"):
        files.run(tmp_path, {**read, "offset": 0, "length": 5})


def test_file_changed_while_its_digest_is_computed_is_refused(tmp_path, files, monkeypatch):
    path = tmp_path / "report.csv"
    path.write_bytes(b"0123456789")
    digest = browser_files.hash_fd

    def racing(fd, size):
        result = digest(fd, size)
        rewrite(path)
        return result

    monkeypatch.setattr(browser_files, "hash_fd", racing)
    with pytest.raises(ValueError, match="source_changed"):
        files.run(tmp_path, {"action": "inspect", "path": path.name})


# ---- 节点命令：只动归自己的目录 ------------------------------------------------


def workspace(daemon, name: str, bot_id: str | None):
    path = daemon.agents["codex"].root / name
    path.mkdir()
    (path / "report.csv").write_bytes(b"data")
    if bot_id is not None:
        (path / ".coreman-workspace.json").write_text(json.dumps({"bot_id": bot_id}))
    return path


@pytest.fixture
def ordinary(tmp_path):
    daemon = make_daemon(tmp_path.resolve())
    daemon.agents["codex"] = RuntimeAgent(daemon, "codex", "relay-codex")
    return daemon


def command(daemon, **data) -> dict:
    request = {"type": "workspace-personal", "action": "inspect", "path": "report.csv", **data}
    return daemon.agents["codex"].dispatch(request)


def test_ordinary_employee_only_reaches_its_own_workspace(ordinary):
    mine = workspace(ordinary, "mine", "bot-1")
    unmarked = workspace(ordinary, "unmarked", None)
    owned = command(ordinary, working_dir="mine", bot_id="bot-1")
    assert owned["success"] is True and owned["size"] == 4
    refused = {"success": False}
    # 目录归了别的员工、没有归属标记（配错了目录）、或请求没说是谁，都不读。
    assert command(ordinary, working_dir="mine", bot_id="bot-2") == refused
    assert command(ordinary, working_dir="unmarked", bot_id="bot-1") == refused
    assert command(ordinary, working_dir="mine") == refused
    # 写也一样：不在别人的目录里留下任何东西。
    start = {**transfer(1, "new.csv"), "action": "start", "size": 1, "bot_id": "bot-1"}
    assert command(ordinary, working_dir="unmarked", **start) == refused
    assert names(unmarked) == {"report.csv"}
    assert command(ordinary, working_dir="mine", **start)["success"] is True
    abort = {**start, "action": "abort"}
    assert command(ordinary, working_dir="mine", **abort)["success"] is True
    assert names(mine) == {"report.csv", ".coreman-workspace.json"}


def test_any_file_command_clears_transfers_left_for_an_hour(ordinary, clock):
    mine = workspace(ordinary, "mine", "bot-1")
    start = {**transfer(1, "new.csv"), "action": "start", "size": 1}
    assert command(ordinary, working_dir="mine", bot_id="bot-1", **start)["success"] is True
    assert len(names(mine)) == 3
    clock.value += HOUR
    assert command(ordinary, working_dir="mine", bot_id="bot-1")["success"] is True
    assert names(mine) == {"report.csv", ".coreman-workspace.json"}


def test_assistant_files_follow_the_running_turn(tmp_path):
    daemon = make_daemon(tmp_path.resolve(), assistant_only=True)
    daemon.agents["codex"] = RuntimeAgent(daemon, "codex", "relay-codex")
    mine = workspace(daemon, "mine", "bot-1")
    workspace(daemon, "other", "bot-1")
    turn_tmp = tmp_path.resolve() / "turn-tmp"
    turn_tmp.mkdir()
    (turn_tmp / "report.csv").write_bytes(b"from the turn")
    turns = daemon.assistant.file_turns
    turns["running"] = ("codex", mine, turn_tmp)
    turns["claude-turn"] = ("claude", mine, turn_tmp)
    who = {"working_dir": "mine", "bot_id": "bot-1"}
    # 读到的是这一轮的临时目录，不是工作目录里的同名文件。
    assert command(daemon, **who, assistant_turn="running")["size"] == len(b"from the turn")
    refused = {"success": False}
    # 换了 AI、工作目录对不上、那一轮已经结束、没带轮次，都不给。
    assert command(daemon, **who, assistant_turn="claude-turn") == refused
    assert command(daemon, working_dir="other", assistant_turn="running") == refused
    assert command(daemon, **who, assistant_turn="finished") == refused
    assert command(daemon, **who) == refused
