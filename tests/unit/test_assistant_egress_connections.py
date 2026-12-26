"""助理沙箱的放行代理怎么接通与断开：换下一个地址、上游代理拒绝、一端断开另一端马上知道。"""

from __future__ import annotations

import asyncio
import errno
import tempfile
import time
from pathlib import Path

import pytest

from runtime_daemon import egress
from tests.unit.test_assistant_egress import echo_server, keep_writers, request

DESTINATION = ("model.example.com", 443)
CONNECT = b"CONNECT model.example.com:443 HTTP/1.1\r\n\r\n"


@pytest.fixture
async def start():
    """起一个放行代理，用例结束时关掉。"""
    running: list[egress.Egress] = []
    folders: list[tempfile.TemporaryDirectory] = []

    async def begin(upstream: str | None = None) -> tuple[egress.Egress, Path]:
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        folders.append(folder)
        path = Path(folder.name) / "e.sock"
        proxy = egress.Egress(egress.Policy(frozenset({DESTINATION}), {DESTINATION: upstream}))
        await proxy.start(path)
        running.append(proxy)
        return proxy, path

    yield begin
    for proxy in running:
        await proxy.close()
    for folder in folders:
        folder.cleanup()


def resolve_to(monkeypatch, addresses: list[str]) -> None:
    async def resolve(host, port):
        return addresses

    monkeypatch.setattr(egress, "_resolve", resolve)


# ---- 域名有多个地址 ----------------------------------------------------------------


@pytest.mark.parametrize("silent", [False, True], ids=["no-route", "never-answers"])
async def test_the_next_address_is_tried_when_the_first_is_unreachable(monkeypatch, start, silent):
    server, port = await echo_server()
    resolve_to(monkeypatch, ["fc00::1", "10.0.0.2"])
    monkeypatch.setattr(egress, "CONNECT_TIMEOUT", 0.5)

    async def dial(address, _port):
        if address == "fc00::1":
            if silent:
                await asyncio.Event().wait()
            raise OSError(errno.ENETUNREACH, "no route")
        return await asyncio.open_connection("127.0.0.1", port)

    monkeypatch.setattr(egress, "_dial", dial)
    proxy, path = await start()
    try:
        out = await request(path, CONNECT, b"hi")
        assert out.startswith(b"HTTP/1.1 200") and out.endswith(b"echo:hi")
        assert (proxy.allowed, proxy.denied) == (1, 0)
    finally:
        server.close()


async def test_bad_gateway_only_after_every_address_failed(monkeypatch, start):
    resolve_to(monkeypatch, ["10.0.0.1", "10.0.0.2", "10.0.0.3"])
    dialled = []

    async def dial(address, _port):
        dialled.append(address)
        raise OSError(errno.ECONNREFUSED, "refused")

    monkeypatch.setattr(egress, "_dial", dial)
    proxy, path = await start()
    assert (await request(path, CONNECT)).startswith(b"HTTP/1.1 502")
    assert dialled == ["10.0.0.1", "10.0.0.2", "10.0.0.3"]
    # 连不上不是被拦下的：不记进拒绝次数，也不算放行。
    assert (proxy.allowed, proxy.denied) == (0, 0)


# ---- 一端断开 --------------------------------------------------------------------


async def destination(monkeypatch, handle) -> asyncio.AbstractServer:
    """名单里的域名指到本机的一个测试服务。"""
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    resolve_to(monkeypatch, ["10.0.0.1"])

    async def dial(_address, _port):
        return await asyncio.open_connection("127.0.0.1", port)

    monkeypatch.setattr(egress, "_dial", dial)
    return server


async def tunnel(path: Path) -> tuple[bytes, asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_unix_connection(str(path))
    writer.write(CONNECT)
    status = await asyncio.wait_for(reader.read(1024), 2)
    return status, reader, writer


async def test_sandbox_side_ends_as_soon_as_the_destination_hangs_up(monkeypatch, start):
    """不跟着断，沙箱里的 CLI 要等 300 秒空闲超时才知道；名额也一直被占着。"""

    async def hang_up(reader, writer):
        await reader.readexactly(2)
        writer.write(b"bye")
        await writer.drain()
        writer.close()

    server = await destination(monkeypatch, hang_up)
    monkeypatch.setattr(egress, "MAX_CONNECTIONS", 1)
    _proxy, path = await start()
    status, reader, writer = await tunnel(path)
    try:
        assert status.startswith(b"HTTP/1.1 200")
        writer.write(b"hi")
        assert await asyncio.wait_for(reader.read(), 2) == b"bye"
        # 只有一个名额：断掉的隧道让出来，下一条才接得进来。
        deadline = time.monotonic() + 2
        while True:
            status, _, again = await tunnel(path)
            again.close()
            if status.startswith(b"HTTP/1.1 200"):
                break
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
    finally:
        writer.close()
        server.close()


async def test_destination_ends_as_soon_as_the_sandbox_hangs_up(monkeypatch, start):
    ended = asyncio.Event()

    async def wait_for_end(reader, writer):
        await reader.read()
        ended.set()
        writer.close()

    server = await destination(monkeypatch, wait_for_end)
    _proxy, path = await start()
    status, _, writer = await tunnel(path)
    try:
        assert status.startswith(b"HTTP/1.1 200")
        writer.close()
        await asyncio.wait_for(ended.wait(), 2)
    finally:
        server.close()


# ---- 上游代理 --------------------------------------------------------------------


async def upstream_proxy(answer: bytes):
    """上游代理替身：对 CONNECT 回 `answer`，记下收到几条连接、对方什么时候断开。"""
    heads: list[bytes] = []
    closed = asyncio.Event()

    async def handle(reader, writer):
        heads.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(answer)
        await writer.drain()
        await reader.read()
        closed.set()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], heads, closed


@pytest.mark.parametrize(
    "answer",
    [
        b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic\r\n\r\n",
        b"HTTP/1.1 503 Service Unavailable\r\nX-Trace: 200\r\n\r\n",
    ],
    ids=["expired-account", "overloaded"],
)
async def test_refusal_by_the_upstream_proxy_is_a_bad_gateway(monkeypatch, start, answer):
    """不能告诉沙箱「已接通」：CLI 随后只会报一串加密握手错误，看不出是代理拒绝。"""
    kept = keep_writers(monkeypatch)
    server, port, heads, closed = await upstream_proxy(answer)
    proxy, path = await start(f"http://user:expired@127.0.0.1:{port}")
    try:
        assert (await request(path, CONNECT)).startswith(b"HTTP/1.1 502")
        assert len(heads) == 1 and proxy.allowed == 0
        await asyncio.wait_for(closed.wait(), 2)
        assert kept
    finally:
        server.close()


@pytest.mark.parametrize("proxy_url", ["socks5://127.0.0.1:{port}", "http://:{port}"])
async def test_unusable_upstream_settings_fail_without_connecting(start, proxy_url):
    server, port, heads, _closed = await upstream_proxy(b"HTTP/1.1 200 OK\r\n\r\n")
    proxy, path = await start(proxy_url.format(port=port))
    try:
        assert (await request(path, CONNECT)).startswith(b"HTTP/1.1 502")
        assert heads == [] and proxy.allowed == 0
    finally:
        server.close()
