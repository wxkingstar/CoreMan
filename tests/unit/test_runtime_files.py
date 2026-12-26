"""coreman-files 与员工临时区（节点侧）。"""

import hashlib
import json
import os
import re
import time
from pathlib import Path

import pytest
import requests

from runtime_daemon import files, scratch

DAY = 86400


class Response:
    def __init__(self, status=200, data=None, headers=None, content=b""):
        self.status_code, self.data = status, data
        self.headers, self.content = headers or {}, content

    def json(self):
        return {"code": 0, "data": self.data}

    def iter_content(self, _size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Platform:
    """平台和对象存储合在一起的假实现。"""

    def __init__(self):
        self.stored, self.uploads, self.puts, self.ranges = {}, {}, [], []
        self.fail_parts: set[int] = set()
        self.cut = 0
        self.enabled = True

    def post(self, url, json, headers, **_):
        assert headers["Authorization"].startswith("Bearer ") and json["server_id"] == "relay-1"
        path = re.sub(r"^https://platform\.example\.com/api/infra/", "", url)
        if not self.enabled:
            return Response(404)
        if path == "workspace-files/begin":
            assert json["working_dir"] == "demo"
            old = self.stored.get(json["path"])
            if old and old["sha256"] == json["sha256"]:
                return Response(data=old)
            upload = self.uploads.setdefault(json["sha256"], {"meta": json, "parts": {}})
            parts = [
                {"number": n, "etag": f"e{n}", "size": len(c)} for n, c in upload["parts"].items()
            ]
            return Response(data={"id": json["sha256"], "state": "uploading", "parts": parts})
        if path == "workspace-files/show":
            found = self.stored.get(json["path"])
            return Response(data=found) if found else Response(404)
        if path == "workspace-files/list":
            return Response(data={"items": list(self.stored.values())})
        identity, action = path.removeprefix("workspace-archives/").split("/")
        if action == "part":
            return Response(data={"url": f"https://bucket.example.com/{identity}/{json['number']}"})
        upload = self.uploads.pop(identity)
        if action == "abort":
            return Response(data={})
        content = b"".join(upload["parts"][p["number"]] for p in json["parts"])
        assert hashlib.sha256(content).hexdigest() == json["sha256"]
        meta = upload["meta"]
        self.stored[meta["path"]] = {
            **meta,
            "state": "ready",
            "content": content,
            "stored_at": "2030-01-01T00:00:00Z",
            "expires_at": "2030-02-01T00:00:00Z",
            "url": "https://platform.example.com/file/" + meta["path"],
        }
        return Response(data=self.stored[meta["path"]])

    def put(self, url, data, **_):
        identity, number = url.rsplit("/", 2)[1:]
        if int(number) in self.fail_parts:
            raise requests.ConnectionError
        self.puts.append(int(number))
        self.uploads[identity]["parts"][int(number)] = data.read()
        return Response(headers={"ETag": "e" + number})

    def get(self, url, headers, **_):
        content = self.stored[url.removeprefix("https://platform.example.com/file/")]["content"]
        start = int(headers["Range"][6:-1]) if headers else 0
        self.ranges.append(start)
        if self.cut:
            cut, self.cut = self.cut, 0
            return Response(content=content[:cut])
        return Response(206 if headers else 200, content=content[start:])


@pytest.fixture
def node(tmp_path, monkeypatch):
    data_dir, root = tmp_path / "data", tmp_path / "root"
    (root / "demo").mkdir(parents=True)
    data_dir.mkdir()
    config = data_dir / "config.json"
    config.write_text(
        json.dumps(
            {
                "api_url": "https://platform.example.com",
                "node_token": "synthetic-node-token",
                "workspace_root": str(root),
                "backends": {"claude": {"relay_id": "relay-1"}},
            }
        )
    )
    env = scratch.turn_env(data_dir, (root / "demo").resolve(), "demo", "claude")
    for key in (scratch.WORKSPACE_ENV, scratch.PROVIDER_ENV):
        monkeypatch.setenv(key, env[key])
    platform = Platform()
    for name in ("post", "put", "get"):
        method = getattr(platform, name)
        monkeypatch.setattr(requests.Session, name, lambda _self, *a, _m=method, **k: _m(*a, **k))
    monkeypatch.setattr(files, "PART_SIZE", 4)
    monkeypatch.setattr(files.time, "sleep", lambda _s: None)
    monkeypatch.chdir(root / "demo")

    def run(*args):
        return files.main(["--config", str(config), *args])

    return run, platform, root / "demo", Path(env["TMPDIR"])


def test_put_and_get_round_trip(node, capsys):
    run, platform, workspace, tmp = node
    (tmp / "posters").mkdir()
    (tmp / "posters/a.png").write_bytes(b"0123456789")
    assert run("put", str(tmp / "posters/a.png"), "--keep", "180d") == 0
    # 名字相对临时区；保留期带给平台。
    assert platform.stored["posters/a.png"]["keep"] == "180d"
    assert sorted(platform.puts) == [1, 2, 3]
    assert run("put", str(tmp / "posters/a.png")) == 0
    assert "already stored" in capsys.readouterr().out and len(platform.puts) == 3
    (tmp / "posters/a.png").unlink()
    assert run("get", "posters/a.png") == 0
    assert (tmp / "posters/a.png").read_bytes() == b"0123456789"
    # 本地已有同样的内容：直接给路径；内容不同：不覆盖。
    assert run("get", "posters/a.png") == 0
    (tmp / "posters/a.png").write_bytes(b"mine")
    assert run("get", "posters/a.png") == 1
    assert (tmp / "posters/a.png").read_bytes() == b"mine"
    assert not list(workspace.iterdir())


def test_interrupted_upload_and_download_resume(node, capsys):
    run, platform, workspace, tmp = node
    source = workspace / "v.mp4"
    source.write_bytes(b"0123456789")
    platform.fail_parts = {2}
    assert run("put", "v.mp4") == 1
    assert "run the same command again" in capsys.readouterr().err
    done = set(platform.puts)
    assert 2 not in done and done
    platform.fail_parts, platform.puts = set(), []
    assert run("put", "v.mp4") == 0
    assert not done & set(platform.puts)
    source.unlink()

    platform.cut = 6
    assert run("get", "v.mp4", "--to", str(workspace)) == 1  # 内容不全，删掉重来
    name = hashlib.sha256(b"v.mp4").hexdigest()[:12]
    part = workspace / f".{name}.{platform.stored['v.mp4']['sha256'][:12]}.part"
    part.write_bytes(b"012345")
    assert run("get", "v.mp4", "--to", str(workspace)) == 0
    assert platform.ranges == [0, 6]
    assert source.read_bytes() == b"0123456789" and not part.exists()


def test_directory_is_packed_without_credentials(node, capsys):
    run, platform, workspace, tmp = node
    folder = tmp / "report"
    (folder / "img").mkdir(parents=True)
    (folder / "index.html").write_text("hi")
    (folder / "img/a.txt").write_text("a")
    (folder / ".env").write_text("SECRET=1")
    (folder / "outside").symlink_to("/etc/hosts")
    assert run("put", str(folder), "--name", "t123/report") == 0
    out = capsys.readouterr().out
    assert ".env" in out and "outside" in out
    assert b"SECRET=1" not in platform.stored["t123/report"]["content"]
    assert run("get", "t123/report") == 0
    got = tmp / "t123/report"
    assert (got / "img/a.txt").read_text() == "a" and (got / "index.html").read_text() == "hi"
    assert not (got / ".env").exists()
    # 打包用的临时文件不留下。
    assert sorted(p.name for p in tmp.iterdir()) == ["report", "t123"]


def test_refusals(node, capsys, monkeypatch):
    run, platform, workspace, tmp = node
    (workspace / ".env").write_text("SECRET=1")
    (workspace / "empty").touch()
    for args in (
        ["put", ".env"],
        ["put", ".env", "--name", "notes.txt"],
        ["put", "."],
        ["put", "missing"],
        ["put", "empty"],
        ["get", "missing"],
    ):
        assert run(*args) == 1, args
    assert not platform.stored and "SECRET" not in capsys.readouterr().err
    platform.enabled = False
    assert run("list") == 1
    assert "outputs/" in capsys.readouterr().err
    monkeypatch.delenv(scratch.WORKSPACE_ENV)
    assert run("list") == 1


def test_file_changed_while_storing_is_not_completed(node, monkeypatch):
    run, platform, workspace, _tmp = node
    source = workspace / "log.txt"
    source.write_bytes(b"01234567")
    original = Platform.put

    def put(url, data, **kwargs):
        source.write_bytes(b"98765432")
        return original(platform, url, data, **kwargs)

    monkeypatch.setattr(requests.Session, "put", lambda _self, *a, **k: put(*a, **k))
    assert run("put", "log.txt") == 1
    assert not platform.stored


def test_guide_needs_no_platform(node, capsys):
    run, platform, *_ = node
    platform.enabled = False
    assert run("guide") == 0
    assert "coreman-files put" in capsys.readouterr().out


def test_scratch_is_stable_per_workspace_and_short(tmp_path):
    one = scratch.turn_env(tmp_path, Path("/w/a"), "a", "claude")
    assert one["TMPDIR"] == scratch.turn_env(tmp_path, Path("/w/a"), "a", "codex")["TMPDIR"]
    assert one["TMPDIR"] != scratch.turn_env(tmp_path, Path("/w/b"), "b", "claude")["TMPDIR"]
    assert os.stat(one["TMPDIR"]).st_mode & 0o777 == 0o700
    home = "/home/longusername/.local/share/coreman-runtime"
    assert len(str(scratch.directory(Path(home), Path("/w/a")))) < 80


def test_clean_removes_only_idle_entries(tmp_path):
    env = scratch.turn_env(tmp_path, Path("/w/a"), "a", "claude")
    tmp, now = Path(env["TMPDIR"]), time.time()
    old = now - 8 * DAY

    def age(path):
        os.utime(path, (old, old), follow_symlinks=False)

    (tmp / "idle").mkdir()
    (tmp / "idle/f").touch()
    (tmp / "busy").mkdir()
    (tmp / "busy/f").touch()  # 目录旧、里面新
    (tmp / "old.txt").touch()
    (tmp / "new.txt").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    (tmp / "link").symlink_to(outside)
    for path in (tmp / "idle/f", tmp / "idle", tmp / "busy", tmp / "old.txt", tmp / "link"):
        age(path)
    cache = Path(env["PYTHONPYCACHEPREFIX"])
    (cache / "p").mkdir(parents=True)
    (cache / "p/old.pyc").touch()
    (cache / "p/new.pyc").touch()
    age(cache / "p/old.pyc")
    assert scratch.clean(tmp_path, now) == 3
    assert sorted(p.name for p in tmp.iterdir()) == ["busy", "new.txt"]
    assert (outside / "keep").exists()
    assert [p.name for p in (cache / "p").iterdir()] == ["new.pyc"]


def test_command_script_runs_release_python(tmp_path):
    script = files.command_script(tmp_path / "config.json", tmp_path / "release")
    assert script.startswith("#!/bin/sh")
    assert "runtime_daemon.files import main" in script
    assert str(tmp_path / "release/.venv/bin/python") in script
    assert str(tmp_path / "config.json") in script


def test_slow_network_can_upload_a_part_longer_than_the_connect_timeout(node, monkeypatch):
    """真的走一次 HTTP：对端收得慢，整个分片比连接超时久也传得完。"""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    _run, _platform, workspace, tmp = node
    got, pause = [], threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            left, digest = int(self.headers["Content-Length"]), hashlib.sha256()
            while left:
                block = self.rfile.read(min(left, 1024 * 1024))
                if not block:
                    return
                digest.update(block)
                left -= len(block)
                pause.wait(0.1)  # 夹具把 time.sleep 换成了空操作
            got.append(digest.hexdigest())
            self.send_response(200)
            self.send_header("ETag", "e1")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def put(session, url, data, timeout, **kwargs):
        assert timeout[0] == 10
        return session.request("PUT", url, data=data, timeout=(1, 30), **kwargs)

    monkeypatch.setattr(requests.Session, "put", put)
    source = workspace / "big.bin"
    source.write_bytes(os.urandom(30 * 1024 * 1024))
    data_dir = tmp.parents[1]
    config = json.loads((data_dir / "config.json").read_text())
    client = files.Client(config, data_dir, "demo", "claude")
    monkeypatch.setattr(
        client, "call", lambda *_: {"url": f"http://127.0.0.1:{server.server_port}/p"}
    )
    try:
        part = client.send_part("x", source, 1, source.stat().st_size)
    finally:
        server.shutdown()
        server.server_close()
    assert part == {"number": 1, "etag": "e1"}
    assert got == [hashlib.sha256(source.read_bytes()).hexdigest()]


@pytest.mark.parametrize("length", [240, 255])
def test_file_with_a_long_name_comes_back(node, length):
    run, _platform, workspace, tmp = node
    name = "b" * length
    (workspace / name).write_bytes(b"0123")
    assert run("put", name) == 0
    assert run("get", name) == 0
    assert (tmp / name).read_bytes() == b"0123"
    assert [p.name for p in tmp.iterdir()] == [name]


@pytest.mark.parametrize("length", [240, 255])
def test_file_with_a_long_name_comes_back(node, length):
    run, _platform, workspace, tmp = node
    name = "b" * length
    (workspace / name).write_bytes(b"0123")
    assert run("put", name) == 0
    assert run("get", name) == 0
    assert (tmp / name).read_bytes() == b"0123"
    assert [p.name for p in tmp.iterdir()] == [name]
