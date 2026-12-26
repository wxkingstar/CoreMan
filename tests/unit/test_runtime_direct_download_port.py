"""局域网直连的下载口：令牌只发给核对过证书的源节点、起不来时退回中转、有包可下时节点不重启。"""

import fcntl
import json
import os
import shutil
import socket
import ssl
import threading

import pytest

from runtime_daemon import direct_transfer
from runtime_daemon.agent import Agent
from runtime_daemon.daemon import Daemon
from runtime_daemon.direct_transfer import DirectError, DirectTransfer
from tests.unit.test_runtime_direct_transfer import free_port

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="需要 openssl 生成证书")

TOKEN = "a" * 64


class Recorder:
    """一个 TLS 服务：握手之后对方发来的每个字节都记下来，收完一条请求回 404。"""

    def __init__(self, node):
        node.ensure_cert()
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(node.cert, node.key)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self.listener.getsockname()[1]}"
        # 每条连接收到的内容；对方断开（或请求收完）后才放进来。
        self.connections: list[bytes] = []
        self.closed = threading.Semaphore(0)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                return
            raw.settimeout(10)
            got = b""
            try:
                with self.context.wrap_socket(raw, server_side=True) as conn:
                    while b"\r\n\r\n" not in got and (chunk := conn.recv(4096)):
                        got += chunk
                    if got:
                        conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass  # 对方直接断开
            self.connections.append(got)
            self.closed.release()

    def received(self) -> bytes:
        """等一条连接结束，返回它收到的内容。"""
        assert self.closed.acquire(timeout=10)
        return self.connections[-1]


@pytest.fixture
def recorder(tmp_path):
    server = Recorder(DirectTransfer("office", "127.0.0.1:47801", tmp_path / "other"))
    yield server
    server.listener.close()


def test_token_reaches_only_a_source_with_the_registered_certificate(recorder, tmp_path):
    """证书与平台登记的不符：连上就断，令牌一个字节都不发，对方拿不到能去真正源节点下载的凭据。"""
    expected = direct_transfer.fingerprint(tmp_path / "other" / direct_transfer.CERT_NAME)
    dest = tmp_path / "dest"
    with pytest.raises(DirectError, match="证书"):
        direct_transfer.fetch(recorder.address, TOKEN, "0" * 64, 1024, dest)
    assert recorder.received() == b""
    assert len(recorder.connections) == 1 and not dest.exists()
    # 对照：指纹对得上时，同一个服务收得到带令牌的请求。
    with pytest.raises(DirectError, match="拒绝"):
        direct_transfer.fetch(recorder.address, TOKEN, expected, 1024, dest)
    assert f"Authorization: Bearer {TOKEN}".encode() in recorder.received()


@pytest.fixture
def pack(tmp_path):
    path = tmp_path / "pack.tar"
    path.write_bytes(b"x" * 1024)
    return path


@pytest.fixture
def source(tmp_path):
    node = DirectTransfer("office", f"127.0.0.1:{free_port()}", tmp_path / "source")
    yield node
    node.close()


def test_occupied_port_leaves_the_pack_to_the_relay(source, pack, tmp_path):
    taken = socket.create_server(("", source.port))
    try:
        # 平台据此改走中转；包没有登记，不会让节点一直以为有人在下载。
        assert source.serve(TOKEN, pack) is False
        assert source.serving(TOKEN, pack) is False and source.busy() is False
    finally:
        taken.close()
    # 端口让出来之后，下一次换机照常直连。
    assert source.serve(TOKEN, pack) is True
    cap = source.capability()
    dest = tmp_path / "dest"
    direct_transfer.fetch(cap["address"], TOKEN, cap["fingerprint"], 1024, dest)
    assert dest.read_bytes() == pack.read_bytes()


@pytest.mark.parametrize("command", ["missing", "failing"])
def test_node_without_a_certificate_does_not_offer_the_direct_route(
    source, pack, tmp_path, monkeypatch, command
):
    """没装 openssl，或它报错：节点照常答复，只是不报直连这一项。"""
    folder = tmp_path / "bin"
    folder.mkdir()
    if command == "failing":
        (folder / "openssl").write_text("#!/bin/sh\nexit 1\n")
        (folder / "openssl").chmod(0o755)
    root = tmp_path / "root"
    root.mkdir()
    agent = Agent(
        root=root, home=tmp_path, api_url="http://localhost", token="t" * 32, relay_id="relay-1"
    )
    agent.direct = source
    path = os.environ["PATH"]
    monkeypatch.setenv("PATH", str(folder))
    assert source.capability() is None
    answer = agent.dispatch({"type": "ping"})
    assert answer["success"] is True and "workspace_direct" not in answer
    assert source.serve(TOKEN, pack) is False
    # 补上 openssl 后不用重启就能报出来。
    monkeypatch.setenv("PATH", path)
    offered = agent.dispatch({"type": "ping"})["workspace_direct"]
    assert offered == {
        "zone": "office",
        "address": source.address,
        "fingerprint": direct_transfer.fingerprint(source.cert),
    }


async def test_node_does_not_restart_while_a_pack_can_still_be_downloaded(
    tmp_path, pack, monkeypatch
):
    root = tmp_path / "projects"
    root.mkdir()
    config = {
        "workspace_root": str(root),
        "api_url": "http://localhost",
        "node_id": "node-1",
        "network_zone": "office",
        "direct_address": f"127.0.0.1:{free_port()}",
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    node = Daemon(path)
    try:
        with (node.data_dir / "switch.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            assert node.direct.serve(TOKEN, pack)
            # 另一台节点可能正拉着这个包：现在重启会把下载掐断。
            assert not await node.leave_for_switch() and node.leaving is False
            node.direct.withdraw(pack)
            assert await node.leave_for_switch()
            # 换机中途断了、没人来撤的包，到期之后不再挡着升级。
            monkeypatch.setattr(direct_transfer, "TOKEN_TTL", 0)
            assert node.direct.serve(TOKEN, pack)
            assert await node.leave_for_switch()
    finally:
        node.direct.close()
