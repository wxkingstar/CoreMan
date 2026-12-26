"""`coreman-files` 连平台与对象存储：失败时说清下一步怎么办，私有证书与代理的节点也连得上。"""

import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from runtime_daemon import files, scratch
from tests.unit.runtime_daemon_support import make_pki
from tests.unit.test_runtime_files import Platform, Response


class Node:
    """一台节点上某位员工的一轮：命令、配置文件、工作目录与临时区。"""

    def __init__(self, tmp_path, monkeypatch, **config):
        self.data_dir, root = tmp_path / "data", tmp_path / "root"
        self.workspace = root / "demo"
        self.workspace.mkdir(parents=True)
        self.data_dir.mkdir()
        self.config = self.data_dir / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "api_url": "https://platform.example.com",
                    "node_token": "synthetic-node-token",
                    "workspace_root": str(root),
                    "backends": {"claude": {"relay_id": "relay-1"}},
                    **config,
                }
            )
        )
        env = scratch.turn_env(self.data_dir, self.workspace.resolve(), "demo", "claude")
        for key in (scratch.WORKSPACE_ENV, scratch.PROVIDER_ENV):
            monkeypatch.setenv(key, env[key])
        self.tmp = Path(env["TMPDIR"])
        monkeypatch.chdir(self.workspace)

    def run(self, *args):
        return files.main(["--config", str(self.config), *args])


@pytest.fixture
def node(tmp_path, monkeypatch):
    return Node(tmp_path, monkeypatch)


@pytest.fixture
def platform(monkeypatch):
    fake = Platform()
    for name in ("post", "put", "get"):
        method = getattr(fake, name)
        monkeypatch.setattr(requests.Session, name, lambda _self, *a, _m=method, **k: _m(*a, **k))
    monkeypatch.setattr(files, "PART_SIZE", 4)
    monkeypatch.setattr(files.time, "sleep", lambda _seconds: None)
    return fake


@pytest.mark.parametrize(
    "answer,hint",
    [
        (requests.ConnectionError(), "cannot reach the platform (ConnectionError); try again"),
        (requests.ReadTimeout(), "cannot reach the platform (ReadTimeout); try again"),
        # 换走了：再试也没用。
        (Response(409), "this employee is no longer assigned to this runtime"),
        (Response(422), "the name or the file is not accepted"),
        (Response(500), "platform error (HTTP 500); try again later"),
    ],
)
def test_platform_refusal_says_what_to_do_next(node, monkeypatch, capsys, answer, hint):
    def post(_self, *_args, **_kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(requests.Session, "post", post)
    (node.workspace / "a.txt").write_text("hello")
    for command in (["put", "a.txt"], ["list"], ["rm", "a.txt"]):
        assert node.run(*command) == 1
        printed = capsys.readouterr()
        assert printed.err == f"failed: {hint}\n" and printed.out == ""


def test_download_cut_by_the_network_continues_from_where_it_stopped(
    node, platform, monkeypatch, capsys
):
    source = node.workspace / "v.mp4"
    source.write_bytes(b"0123456789")
    assert node.run("put", "v.mp4") == 0
    target = node.workspace / "back.mp4"
    served = platform.get

    class Cut(Response):
        def iter_content(self, _size):
            yield b"012345"
            raise requests.ConnectionError

    monkeypatch.setattr(requests.Session, "get", lambda _self, *_a, **_k: Cut())
    capsys.readouterr()
    assert node.run("get", "v.mp4", "--to", str(target)) == 1
    hint = "download interrupted (ConnectionError); run the same command to resume"
    assert capsys.readouterr().err == f"failed: {hint}\n"
    assert not target.exists()

    # 存储拒绝（地址过期等）：说清原因，已经下到的留着。
    monkeypatch.setattr(requests.Session, "get", lambda _self, *_a, **_k: Response(403))
    assert node.run("get", "v.mp4", "--to", str(target)) == 1
    assert capsys.readouterr().err == "failed: download failed (HTTP 403); try again\n"

    monkeypatch.setattr(requests.Session, "get", lambda _self, *a, **k: served(*a, **k))
    assert node.run("get", "v.mp4", "--to", str(target)) == 0
    assert target.read_bytes() == b"0123456789"
    assert platform.ranges == [6]  # 只补后四个字节
    assert sorted(p.name for p in node.workspace.iterdir()) == ["back.mp4", "v.mp4"]


def test_one_name_for_several_files_is_refused_before_anything_is_stored(node, platform, capsys):
    """几个文件用同一个名字依次存进去，取回时只剩最后一个。"""
    for name in ("a.txt", "b.txt"):
        (node.workspace / name).write_text(name)
    assert node.run("put", "a.txt", "b.txt", "--name", "notes") == 1
    assert capsys.readouterr().err == "failed: --name takes one path\n"
    assert platform.stored == {} and platform.uploads == {} and platform.puts == []
    # 不带名字时几个文件各存各的；一个文件可以带名字。
    assert node.run("put", "a.txt", "b.txt") == 0
    assert node.run("put", "a.txt", "--name", "notes") == 0
    assert sorted(platform.stored) == ["a.txt", "b.txt", "notes"]


class Handler(BaseHTTPRequestHandler):
    """平台（或代理）收到的请求行记在 server.seen 里，一律回一份空列表。"""

    def do_POST(self):  # noqa: N802 - http.server naming
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append(self.path)
        body = json.dumps({"code": 0, "data": {"items": []}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # 不认证书的客户端会中途断开，这正是要测的


@pytest.fixture
def server():
    instance = Server(("127.0.0.1", 0), Handler)
    instance.seen = []
    yield instance
    instance.shutdown()
    instance.server_close()


def start(server):
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    return server.server_address[1]


def test_platform_behind_a_private_certificate_is_trusted_only_with_the_node_ca(
    tmp_path, monkeypatch, server, capsys
):
    pki = make_pki(tmp_path / "pki")
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(pki.cert, pki.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    port = start(server)
    node = Node(tmp_path, monkeypatch, api_url=f"https://127.0.0.1:{port}")
    # 节点没有 CA、或配的是另一份 CA：都不能跳过校验连上去。
    for other in (None, make_pki(tmp_path / "other").ca_pem):
        if other:
            (node.data_dir / "trust.pem").write_text(other)
        assert node.run("list") == 1
        assert "cannot reach the platform (SSLError)" in capsys.readouterr().err
        assert server.seen == []
    (node.data_dir / "trust.pem").write_text(pki.ca_pem)
    assert node.run("list") == 0
    assert capsys.readouterr().out == "no stored files\n"
    assert server.seen == ["/api/infra/workspace-files/list"]


def test_platform_is_reached_through_the_configured_proxy_only(
    tmp_path, monkeypatch, server, capsys
):
    """平台地址只有配置里的代理到得了；员工这一轮自己的代理变量不影响这条命令。"""
    port = start(server)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    node = Node(
        tmp_path,
        monkeypatch,
        api_url="http://platform.invalid",
        control_proxy=f"http://127.0.0.1:{port}",
    )
    assert node.run("list") == 0, capsys.readouterr().err
    assert server.seen == ["http://platform.invalid/api/infra/workspace-files/list"]


def test_proxy_variables_of_the_turn_are_ignored_without_a_configured_proxy(
    tmp_path, monkeypatch, server, capsys
):
    port = start(server)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    node = Node(tmp_path, monkeypatch, api_url=f"http://127.0.0.1:{port}")
    assert node.run("list") == 0, capsys.readouterr().err
    assert server.seen == ["/api/infra/workspace-files/list"]
