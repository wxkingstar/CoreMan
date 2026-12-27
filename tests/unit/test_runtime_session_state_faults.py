"""会话状态取回、存上出问题的时候：不拖住开轮，不往镜像外面写，对不上就当场整份重存。"""

import hashlib
import os
import time
import uuid

import pytest

from runtime_daemon import session_state, state_mirror
from runtime_daemon.workspace import STATE_DIR
from tests.unit import test_runtime_session_state as samples
from tests.unit.test_runtime_session_state import Node, Response, talk
from tests.unit.test_runtime_state_mirror import claude_session

platform, pair = samples.platform, samples.pair

LINE = '{"n":1}\n'


def local_copy(node, sid):
    """本机那份会话状态（平台数据目录里，不在工作目录）。"""
    root = session_state.directory(node.agent.data_dir, node.agent.workspace("one"))
    return root / STATE_DIR / "claude" / sid


def assert_nothing_was_fetched(node, sid):
    """没有恢复会话（驱动改用续接文本），也没有半截的东西留下。"""
    assert not node.native(sid).exists()
    assert not (local_copy(node, sid) / "manifest.json").exists()
    assert not (local_copy(node, sid) / "files").exists()
    assert list(node.agent.data_dir.glob("coreman-state-*")) == []


# ---- 取回太慢、太大 ----


class Clock:
    """只给会话状态用的时钟：要多慢由用例拨。"""

    def __init__(self):
        self.at = 1000.0

    def monotonic(self):
        return self.at

    def __getattr__(self, name):
        return getattr(time, name)


def test_slow_download_is_given_up_before_the_platform_stops_waiting(pair, platform, monkeypatch):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, LINE)
    clock = Clock()
    monkeypatch.setattr(session_state, "time", clock)

    class Trickle(Response):
        """每 25 秒才给一个字节：每次读都没超时，加起来要 200 秒。"""

        def iter_content(self, _size):
            for byte in self.body:
                clock.at += 25
                yield bytes([byte])

    [body] = platform.objects.values()
    b.agent.http.get = lambda _url, **_kwargs: Trickle(body=body)

    turn = b.start(sid, has_fallback=True)

    # 平台等首字节最多 120 秒：在那之前放弃，这一轮照常开始。
    assert clock.at - 1000 < 120
    assert turn.marked
    assert_nothing_was_fetched(b, sid)


@pytest.mark.parametrize("over", ["bytes", "files"])
def test_session_over_the_limits_is_not_downloaded(pair, platform, monkeypatch, over):
    a, b = pair
    sid = str(uuid.uuid4())
    claude_session(a.agent, sid)
    talk(a, sid, LINE)
    files = platform.rows[sid]["files"]
    if over == "bytes":
        b.queue.max_bytes = sum(item["size"] for item in files) - 1
    else:
        monkeypatch.setattr(state_mirror, "MAX_FILES", len(files) - 1)

    b.start(sid, has_fallback=True)

    assert platform.gets == []
    assert_nothing_was_fetched(b, sid)


def test_session_exactly_at_the_limits_is_still_fetched(pair, platform, monkeypatch):
    a, b = pair
    sid = str(uuid.uuid4())
    claude_session(a.agent, sid)
    talk(a, sid, LINE)
    # 重写过的记录整份重传：平台存着的字节比会话现在的内容多，上限只看现在的内容。
    turn = a.start(sid)
    a.native(sid).write_text('{"rewritten":1}\n')
    a.end(turn)
    files, blobs = platform.rows[sid]["files"], platform.rows[sid]["blobs"]
    b.queue.max_bytes = sum(item["size"] for item in files)
    assert sum(blob["size"] for blob in blobs) > b.queue.max_bytes
    monkeypatch.setattr(state_mirror, "MAX_FILES", len(files))

    b.start(sid, has_fallback=True)

    assert b.native(sid).read_text() == '{"rewritten":1}\n'


# ---- 存着的路径 ----


def plant(platform, sid, area, path, data=b"planted\n"):
    """存着的对象里多出一段写到 path 的内容，长度与校验值都对得上。"""
    [blob] = platform.rows[sid]["blobs"]
    body = platform.objects[blob["id"]] + data
    platform.objects[blob["id"]] = body
    blob.update(size=len(body), sha256=hashlib.sha256(body).hexdigest())
    blob["writes"].append({"area": area, "path": path, "offset": 0, "size": len(data)})


def outside(folder, node):
    """folder 下除了会话状态目录之外的所有文件。"""
    state = node.agent.data_dir / session_state.ROOT
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and not path.is_relative_to(state)
    }


# 从镜像的 files/project/ 往上八级是这台节点的目录，再往下是员工的工作目录。
CLIMB = "../" * 8 + "workspaces/one/planted.jsonl"


@pytest.mark.parametrize(
    ("area", "path"),
    [
        ("project", CLIMB),
        ("project", "{tmp}/planted.jsonl"),
        ("project", "."),
        ("relay", "{sid}/.coreman-restore.json"),
        ("unknown", "planted.jsonl"),
    ],
    ids=["parent", "absolute", "empty", "daemon-private", "unknown-area"],
)
def test_stored_path_outside_the_session_refuses_the_whole_copy(
    tmp_path, pair, platform, area, path
):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, LINE)
    plant(platform, sid, area, path.format(tmp=tmp_path, sid=sid))
    before = outside(tmp_path, b)

    turn = b.start(sid, has_fallback=True)

    assert outside(tmp_path, b) == before
    # 同一份里别的内容也不用：这一轮从续接文本开始，照常登记。
    assert not b.native(sid).exists()
    assert turn.marked


def test_listed_file_outside_the_session_refuses_the_whole_copy(tmp_path, pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, LINE)
    platform.rows[sid]["files"].append({"area": "project", "path": CLIMB, "size": 0})
    before = outside(tmp_path, b)

    b.start(sid, has_fallback=True)

    assert outside(tmp_path, b) == before
    assert not b.native(sid).exists()


# ---- 存上时与平台对不上 ----


def test_conflict_with_the_platform_is_settled_with_a_full_copy_in_the_same_turn(
    tmp_path, pair, platform
):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, LINE)
    talk(b, sid, '{"n":2}\n')
    platform.down = True
    # 换回来取不到：本机还记着第一代，平台上已经是第二代。
    turn = a.start(sid, has_fallback=True)
    platform.down = False
    platform.puts.clear()
    a.native(sid).write_text('{"again":1}\n')

    a.end(turn)

    assert platform.puts[-1] == b'{"again":1}\n'
    row = platform.rows[sid]
    assert row["stored"] == row["turn"] == 3 and len(row["blobs"]) == 1
    assert a.current(sid)
    c = Node(tmp_path, platform, "c")
    c.start(sid)
    assert c.native(sid).read_text() == '{"again":1}\n'


def test_overlapping_turns_are_stored_as_covering_the_latest_one(pair, platform):
    node, other = pair
    sid = str(uuid.uuid4())
    first = node.start(sid)
    second = node.start(sid)
    path = node.native(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(LINE)
    # 后开的一轮先结束：最后结束的那轮来存，但内容到最近一轮为止。
    node.queue.finish(second)
    node.end(first)
    row = platform.rows[sid]
    assert row["stored"] == row["turn"] == 2
    # 换机时才会当成最新的来恢复，而不是退回续接文本。
    other.start(sid, has_fallback=True)
    assert other.native(sid).read_text() == LINE
    assert not os.path.lexists(local_copy(node, sid) / "turn.open")
