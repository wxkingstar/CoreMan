"""节点一侧用例共用：本机起的假平台，和看一组进程还在不在的探头。"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic, sleep  # 直接绑定：用例拨 time.monotonic 时这里照走真实时间
from typing import Any
from urllib.parse import parse_qs, urlsplit

WORKSPACES = "memories/workspaces"
PREFIX = "/api/infra/"


@dataclass
class Request:
    method: str
    endpoint: str
    query: dict[str, str]
    authorization: str | None
    body: Any = None


@dataclass
class Platform:
    """按接口给准备好的回答（没准备的一律 code=0），并记下节点发来的每个请求。"""

    url: str = ""
    requests: list[Request] = field(default_factory=list)
    answers: dict[str, Callable[[Request], tuple[int, dict[str, str], bytes]]] = field(
        default_factory=dict
    )

    def answer(self, endpoint: str, body: Any, status: int = 200, **headers: str) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answers[endpoint] = lambda request: (status, headers, raw)

    def assign(self, *pages: list) -> None:
        """这个实例分到的工作目录，一个参数一页。"""

        def answer(request: Request) -> tuple[int, dict[str, str], bytes]:
            page = int(request.query["page"])
            data = {"working_dirs": pages[page - 1], "has_more": page < len(pages)}
            return 200, {}, json.dumps({"code": 0, "data": data}).encode()

        self.answers[WORKSPACES] = answer

    def posted(self, endpoint: str) -> list[dict]:
        return [r.body for r in self.requests if r.method == "POST" and r.endpoint == endpoint]

    def wait_posted(self, endpoint: str, seconds: float = 10.0) -> dict:
        """等后台线程的上报到达；等不到时报出收到过哪些。"""
        deadline = monotonic() + seconds
        while monotonic() < deadline:
            if found := self.posted(endpoint):
                return found[0]
            sleep(0.01)
        raise AssertionError(f"没收到 {endpoint}，只有 {[r.endpoint for r in self.requests]}")


@contextlib.contextmanager
def platform_server() -> Iterator[Platform]:
    platform = Platform()

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self) -> None:
            parts = urlsplit(self.path)
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            request = Request(
                self.command,
                parts.path.removeprefix(PREFIX),
                {key: values[-1] for key, values in parse_qs(parts.query).items()},
                self.headers.get("Authorization"),
                json.loads(raw) if raw else None,
            )
            platform.requests.append(request)
            answer = platform.answers.get(request.endpoint)
            status, headers, body = answer(request) if answer else (200, {}, b'{"code": 0}')
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            with contextlib.suppress(OSError):  # 节点嫌太大会提前断开
                self.wfile.write(body)

        do_GET = do_POST = handle_request  # noqa: N815 - http.server naming

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    platform.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield platform
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class ProcessGroupProbe:
    """一组进程还有没有活着的：每个进程都拿着同一根管道的写端，全没了读端才到头。

    不按进程号查：容器里没人收的僵尸，进程号一直都在。
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory / "alive.fifo"
        os.mkfifo(self.path)
        self.fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)

    def gone(self, seconds: float = 5.0) -> bool:
        deadline = monotonic() + seconds
        while monotonic() < deadline:
            try:
                if os.read(self.fd, 4096) == b"":
                    return True
            except BlockingIOError:
                sleep(0.01)
        return False

    def close(self) -> None:
        os.close(self.fd)


def jump_clock_when_ready(monkeypatch, ready: Path, later: float) -> None:
    """被测代码的时钟从 0 起，等对方准备好（ready 文件出现）就跳到 later。

    第一次读总给 0：那次是算截止时间，对方可能比它更早准备好。
    """
    import time

    first = iter([0.0])
    monkeypatch.setattr(time, "monotonic", lambda: next(first, later if ready.exists() else 0.0))


def shorten_grace(monkeypatch) -> None:
    """停进程先给 3 秒收尾再强杀：第一次等的 3 秒换成 0.3 秒，用例不用干等；强杀之后那次照旧。"""
    import subprocess

    original, seen = subprocess.Popen.wait, set()

    def wait(self, timeout=None):
        if timeout == 3 and self.pid not in seen:
            seen.add(self.pid)
            timeout = 0.3
        return original(self, timeout)

    monkeypatch.setattr(subprocess.Popen, "wait", wait)
