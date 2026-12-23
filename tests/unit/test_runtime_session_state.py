"""会话状态存进平台对象存储（节点侧）：只传增量，换到另一台节点后开轮前取回，工作目录里不留东西。"""

import copy
import hashlib
import uuid
from types import SimpleNamespace

import pytest

from runtime_daemon import session_state
from runtime_daemon.state_mirror import MirrorQueue
from runtime_daemon.workspace import STATE_DIR
from tests.unit.test_runtime_state_mirror import claude_session, codex_session, make_agent

HOST = "https://store.example.com/"


class Response:
    def __init__(self, status=200, data=None, body=b""):
        self.status_code, self.data, self.body = status, data, body

    def json(self):
        return {"data": self.data}

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class Platform:
    """平台与对象存储的替身，规则同 coreman/core/session_states.py。"""

    def __init__(self):
        self.rows, self.objects, self.puts, self.gets = {}, {}, [], []
        self.down = False

    def open(self, sid, relay):
        row = self.rows.setdefault(
            sid,
            {"id": str(uuid.uuid4()), "turn": 0, "stored": 0, "gen": 0, "files": [], "blobs": []},
        )
        latest = row["stored"] == row["turn"]
        row["turn"] += 1
        row["relay"] = relay
        return {"id": row["id"], "turn": row["turn"], "generation": row["gen"], "latest": latest}

    def post(self, url, json, **_kwargs):
        if self.down:
            raise ConnectionError
        identity, action = url.rsplit("/", 2)[-2:]
        row = next(r for r in self.rows.values() if r["id"] == identity)
        if row["relay"] != json["server_id"]:
            return Response(410)
        if action == "upload":
            blob = str(uuid.uuid4())
            return Response(data={"id": blob, "url": HOST + blob})
        if action == "fetch":
            blobs = [{**b, "url": HOST + b["id"]} for b in copy.deepcopy(row["blobs"])]
            return Response(
                data={
                    "generation": row["gen"],
                    "writer": row["writer"],
                    "files": copy.deepcopy(row["files"]),
                    "blobs": blobs,
                }
            )
        if not json["full"] and json["base"] != row["gen"]:
            return Response(409)
        row["blobs"] = [] if json["full"] else row["blobs"]
        if json["blob"] is not None:
            assert len(self.objects[json["blob"]["id"]]) == json["blob"]["size"]
            row["blobs"].append(json["blob"])
        row.update(
            files=json["files"], stored=json["turn"], writer=json["server_id"], gen=row["gen"] + 1
        )
        return Response(data={"generation": row["gen"], "blobs": [b["id"] for b in row["blobs"]]})

    def put(self, url, data, **_kwargs):
        body = b"".join(data) if not isinstance(data, bytes) else data
        assert len(body) == len(data)
        self.objects[url.removeprefix(HOST)] = body
        self.puts.append(body)
        return Response()

    def get(self, url, **_kwargs):
        if self.down:
            raise ConnectionError
        self.gets.append(url)
        return Response(body=self.objects[url.removeprefix(HOST)])


class Node:
    def __init__(self, tmp_path, platform, name, provider="claude"):
        folder = tmp_path / name
        folder.mkdir()
        self.agent = make_agent(folder, name, provider)
        self.agent.data_dir = folder / "data"
        self.agent.data_dir.mkdir()
        self.agent.http = SimpleNamespace(post=platform.post, put=platform.put, get=platform.get)
        (self.agent.root / "one").mkdir(parents=True, exist_ok=True)
        self.platform = platform
        self.queue = MirrorQueue({provider: self.agent}, data_dir=self.agent.data_dir)

    def start(self, sid, *, has_fallback=False):
        spec = {"ttl_hours": 72, "store": self.platform.open(sid, self.agent.relay_id)}
        turn = self.queue.admit(self.agent.provider, "one", sid, spec)
        self.queue.prepare(turn, has_fallback=has_fallback)
        return turn

    def end(self, turn):
        self.queue.finish(turn)
        assert self.queue.wait_idle("one", 10)

    def native(self, sid):
        return self.agent.claude_project_dir("one") / f"{sid}.jsonl"

    def current(self, sid):
        return session_state.current(self.agent, "one", [sid]) == [sid]


@pytest.fixture
def platform():
    return Platform()


@pytest.fixture
def pair(tmp_path, platform):
    return Node(tmp_path, platform, "a"), Node(tmp_path, platform, "b")


def talk(node, sid, text, **kwargs):
    """一轮对话：开轮，CLI 往会话记录里追加 text，收尾。"""
    turn = node.start(sid, **kwargs)
    path = node.native(sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        handle.write(text)
    node.end(turn)


def test_only_new_bytes_are_stored_and_nothing_lands_in_the_workspace(pair, platform):
    node, _ = pair
    sid = str(uuid.uuid4())
    talk(node, sid, '{"n":1}\n')
    talk(node, sid, '{"n":2}\n')
    assert platform.puts == [b'{"n":1}\n', b'{"n":2}\n']
    assert not (node.agent.root / "one" / STATE_DIR).exists()
    assert node.current(sid)
    row = platform.rows[sid]
    assert row["stored"] == row["turn"] == 2


def test_session_continues_on_another_node_and_comes_back(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    talk(b, sid, '{"n":2}\n')
    assert b.native(sid).read_text() == '{"n":1}\n{"n":2}\n'
    platform.gets.clear()
    talk(a, sid, '{"n":3}\n')
    # 换回来只取本机缺的那一段。
    assert len(platform.gets) == 1
    assert a.native(sid).read_text() == '{"n":1}\n{"n":2}\n{"n":3}\n'


def test_same_node_never_downloads(pair, platform):
    node, _ = pair
    sid = str(uuid.uuid4())
    for index in range(3):
        talk(node, sid, f'{{"n":{index}}}\n')
    assert platform.gets == []


def test_late_write_from_the_previous_node_is_refused(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    late = a.start(sid)
    a.native(sid).open("a").write('{"n":2}\n')
    turn = b.start(sid)
    a.end(late)
    assert platform.rows[sid]["gen"] == 1
    assert not a.current(sid)
    b.end(turn)


def test_missing_last_turn_uses_the_text_continuation(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    a.start(sid)  # 这一轮没有存上
    b.start(sid, has_fallback=True)
    assert not b.native(sid).exists()


def test_fetch_failure_sets_the_older_local_session_aside(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    talk(b, sid, '{"n":2}\n')
    platform.down = True
    a.start(sid, has_fallback=True)
    assert not a.native(sid).exists()
    assert list(a.native(sid).parent.glob("*.diverged-*"))


def test_corrupted_object_is_not_installed(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    for key in platform.objects:
        platform.objects[key] = b'{"n":9}\n'
    b.start(sid, has_fallback=True)
    assert not b.native(sid).exists()


def test_failed_store_is_caught_up_by_the_next_turn(pair, platform):
    node, other = pair
    sid = str(uuid.uuid4())
    talk(node, sid, '{"n":1}\n')
    turn = node.start(sid)
    node.native(sid).open("a").write('{"n":2}\n')
    platform.down = True
    node.end(turn)
    platform.down = False
    assert not node.current(sid)
    talk(node, sid, '{"n":3}\n')
    assert node.current(sid)
    talk(other, sid, "")
    assert other.native(sid).read_text() == '{"n":1}\n{"n":2}\n{"n":3}\n'


def test_rewritten_history_is_stored_whole(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    turn = a.start(sid)
    a.native(sid).write_text('{"x":1}\n{"x":2}\n')
    a.end(turn)
    b.start(sid)
    assert b.native(sid).read_text() == '{"x":1}\n{"x":2}\n'


def test_many_small_objects_are_replaced_by_one(pair, platform, monkeypatch):
    monkeypatch.setattr(session_state, "MAX_BLOBS", 3)
    a, b = pair
    sid = str(uuid.uuid4())
    text = ""
    for index in range(5):
        text += f'{{"n":{index}}}\n'
        talk(a, sid, f'{{"n":{index}}}\n')
    assert len(platform.rows[sid]["blobs"]) == 2
    b.start(sid)
    assert b.native(sid).read_text() == text


def test_damaged_local_copy_is_fetched_again_in_full(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    talk(a, sid, '{"n":1}\n')
    talk(b, sid, '{"n":2}\n')
    root = session_state.directory(a.agent.data_dir, a.agent.workspace("one"))
    copy_ = root / STATE_DIR / "claude" / sid / "files" / "project" / f"{sid}.jsonl"
    copy_.write_text('{"z":1}\n')
    talk(a, sid, '{"n":3}\n')
    assert a.native(sid).read_text() == '{"n":1}\n{"n":2}\n{"n":3}\n'


def test_side_files_and_deletions_follow(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    claude_session(a.agent, sid)
    side = a.agent.claude_project_dir("one") / sid / "tool-results"
    side.mkdir(parents=True, exist_ok=True)
    (side / "one.txt").write_text("first")
    (side / "two.txt").write_text("gone later")
    talk(a, sid, '{"n":1}\n')
    (side / "one.txt").write_text("second")
    (side / "two.txt").unlink()
    talk(a, sid, '{"n":2}\n')
    b.start(sid)
    found = b.agent.claude_project_dir("one") / sid / "tool-results"
    assert (found / "one.txt").read_text() == "second"
    assert not (found / "two.txt").exists()


def test_codex_session_and_binding_follow(tmp_path, platform, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    a, b = Node(tmp_path, platform, "a", "codex"), Node(tmp_path, platform, "b", "codex")
    sid = str(uuid.uuid4())
    turn = a.start(sid)
    codex_session(a.agent, sid)
    a.end(turn)
    assert a.current(sid)
    b.start(sid)
    binding = "codex_thread.txt"
    assert (b.agent.sessions_dir / sid / binding).read_text().strip() == (
        a.agent.sessions_dir / sid / binding
    ).read_text().strip()
    assert b.agent.codex_rollout(sid) is not None


def test_workspace_mirror_is_still_used_when_nothing_is_stored_yet(pair, platform):
    a, b = pair
    sid = str(uuid.uuid4())
    claude_session(a.agent, sid)
    old = a.queue.admit("claude", "one", sid, {"ttl_hours": 72})
    a.queue.prepare(old)
    a.end(old)
    source = a.agent.root / "one" / STATE_DIR
    assert source.is_dir()
    target = b.agent.root / "one" / STATE_DIR
    if source.resolve() != target.resolve():
        import shutil

        shutil.copytree(source, target)
    b.start(sid)
    assert b.native(sid).read_text() == a.native(sid).read_text()


@pytest.mark.parametrize(
    "value",
    [
        None,
        "x",
        {},
        {"id": "../x", "turn": 1, "generation": 0},
        {"id": str(uuid.uuid4()), "turn": True, "generation": 0},
        {"id": str(uuid.uuid4()), "turn": 0, "generation": 0},
    ],
)
def test_unrecognised_spec_falls_back_to_the_workspace(value):
    assert session_state.parse(value) is None


def test_payload_length_matches_its_content(pair, platform):
    node, _ = pair
    sid = str(uuid.uuid4())
    talk(node, sid, '{"n":"' + "x" * (3 * 1024 * 1024) + '"}\n')
    [blob] = platform.rows[sid]["blobs"]
    [body] = platform.puts
    assert blob["size"] == len(body) and blob["sha256"] == hashlib.sha256(body).hexdigest()


def test_idle_copies_are_cleaned(pair, platform, monkeypatch):
    import os

    node, _ = pair
    sid = str(uuid.uuid4())
    talk(node, sid, '{"n":1}\n')
    root = session_state.directory(node.agent.data_dir, node.agent.workspace("one"))
    folder = root / STATE_DIR / "claude" / sid
    session_state.clean(node.agent.data_dir)
    assert folder.is_dir()
    for path in [*folder.iterdir(), folder]:
        os.utime(path, (1, 1))
    session_state.clean(node.agent.data_dir)
    assert not folder.exists()


def test_upload_sends_a_plain_body_with_its_length(pair):
    """预签名地址不收分块编码：真的发一次 HTTP，看收到的头和正文。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import requests

    from runtime_daemon import state_mirror

    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            seen["headers"] = dict(self.headers)
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args):
            pass

    node, _ = pair
    sid = str(uuid.uuid4())
    text = '{"n":"' + "y" * (2 * 1024 * 1024) + '"}\n'
    talk(node, sid, text)
    root = session_state.directory(node.agent.data_dir, node.agent.workspace("one"))
    folder = state_mirror.open_session(root, "claude", sid)
    write = {"area": "project", "path": f"{sid}.jsonl", "offset": 10, "size": len(text) - 10}
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    http = requests.Session()
    http.trust_env = False
    body = session_state.Payload(folder, [write], 1e18)
    response = http.put(f"http://127.0.0.1:{server.server_port}/x", data=body, timeout=10)
    server.server_close()
    assert response.status_code == 200
    assert "Transfer-Encoding" not in seen["headers"]
    assert seen["body"].decode() == text[10:]
