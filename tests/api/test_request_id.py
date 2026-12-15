"""请求标识：每个请求一个 `X-Request-ID`，日志里带着它，应答头里回传。"""

from __future__ import annotations

import asyncio
import io
import json
import re
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import structlog
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from starlette.requests import Request
from starlette.routing import Route

from coreman.core.logging import configure_logging, get_logger

GENERATED = re.compile(r"[0-9a-f]{32}")


@pytest.fixture
def log_lines(app: FastAPI) -> Iterator[Any]:
    """应用起来时把日志配到了 stdout：改写到内存里，用例按行读真实格式的日志。"""
    out = io.StringIO()
    configure_logging(service="api", instance="api", stream=out)
    # 只取 JSON 行：`log.exception` 后面还跟着标准库附的一份 traceback。
    yield lambda: [json.loads(x) for x in out.getvalue().splitlines() if x.startswith("{")]
    structlog.reset_defaults()


async def _raw_get(
    app: FastAPI, path: str, headers: list[tuple[bytes, bytes]], *, on_body: Any = None
) -> list[dict[str, Any]]:
    """不经 httpx，直接按 ASGI 调一次，返回应用发出的每条消息：请求头的值可以是任意字节，
    应答体也看得出是不是一段一段发出来的（httpx 会攒齐了才交回来）。"""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()  # 客户端一直连着，不再发东西
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if on_body is not None and message["type"] == "http.response.body":
            on_body(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("192.0.2.1", 50000),
    }
    await asyncio.wait_for(app(scope, receive, send), 10)
    return sent


def _response_ids(sent: list[dict[str, Any]]) -> list[str]:
    start = next(m for m in sent if m["type"] == "http.response.start")
    return [v.decode() for k, v in start["headers"] if k.lower() == b"x-request-id"]


async def test_request_without_an_id_gets_a_generated_one(client: httpx.AsyncClient) -> None:
    first, second = await client.get("/health"), await client.get("/health")
    assert first.status_code == 200
    assert GENERATED.fullmatch(first.headers["x-request-id"])
    assert GENERATED.fullmatch(second.headers["x-request-id"])
    assert first.headers["x-request-id"] != second.headers["x-request-id"]


async def test_callers_id_is_kept(client: httpx.AsyncClient) -> None:
    """上游（网关、调用方）带来的标识原样沿用：两边的日志才能用同一个值对上。"""
    r = await client.get("/health", headers={"X-Request-ID": "Trace_01.a-b"})
    assert r.headers["x-request-id"] == "Trace_01.a-b"
    # 错误应答（这里是没登录的 401）也带。
    denied = await client.get("/api/admin/bots", headers={"X-Request-ID": "abc"})
    assert denied.status_code == 401 and denied.headers["x-request-id"] == "abc"


@pytest.mark.parametrize(
    "given",
    [
        b"a" * 65,  # 超长
        b"abc\r\nX-Injected: 1",  # 带换行：原样回传就成了多出来的应答头，写进日志就是伪造的一行
        b"abc def",
        b'abc"def',
        b"\xe6\xa0\x87\xe8\xaf\x86",
        b"",
    ],
)
async def test_unsafe_id_from_the_caller_is_replaced(app: FastAPI, given: bytes) -> None:
    """调用方带来的标识会进日志和应答头：超长的、带换行或其他特殊字符的不收，换成新生成的。"""
    sent = await _raw_get(app, "/health", [(b"x-request-id", given)])
    (returned,) = _response_ids(sent)
    assert GENERATED.fullmatch(returned)
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert all(b"injected" not in k.lower() for k, _ in start["headers"])


async def test_logs_written_during_the_request_carry_its_id(
    app: FastAPI, client: httpx.AsyncClient, log_lines: Any
) -> None:
    """请求里打的日志自动带上这次请求的标识，和应答头里的是同一个；两个请求各带各的。"""
    log = get_logger("tests.request_id")

    # 用 POST：spa 的 /{full_path:path} 兜底路由会遮蔽其后注册的所有 GET 路由
    @app.post("/api/admin/_logs")
    async def _logs() -> dict[str, object]:
        log.info("probe_handled")
        return {"code": 0}

    given = await client.post("/api/admin/_logs", headers={"X-Request-ID": "caller-1"})
    generated = await client.post("/api/admin/_logs")
    seen = [line.get("http_request_id") for line in log_lines() if line["event"] == "probe_handled"]
    assert seen == ["caller-1", generated.headers["x-request-id"]]
    assert given.headers["x-request-id"] == "caller-1"


async def test_unhandled_error_is_logged_and_answered_with_the_id(
    app: FastAPI, log_lines: Any
) -> None:
    """没接住的异常：500 的应答头和 `unhandled_error` 那行日志都带标识——用户报「出错了」时
    靠它找到这一行。这个应答由最外层的错误中间件发出，不经过请求标识中间件。"""

    @app.post("/api/admin/_boom")
    async def _boom() -> dict[str, object]:
        raise RuntimeError("boom")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.post("/api/admin/_boom", headers={"X-Request-ID": "caller-2"})
    assert r.status_code == 500 and r.headers["x-request-id"] == "caller-2"
    (crash,) = [line for line in log_lines() if line["event"] == "unhandled_error"]
    assert crash["http_request_id"] == "caller-2"


async def test_streamed_response_still_arrives_piece_by_piece(app: FastAPI) -> None:
    """流式应答（SSE）经过中间件后仍是来一段发一段：第二段要等第一段已经送到客户端才产出，
    中间件要是把应答体攒起来，这个请求就永远结束不了。"""
    first_delivered = asyncio.Event()

    async def pieces() -> Any:
        yield b"data: one\n\n"
        await asyncio.wait_for(first_delivered.wait(), 5)
        yield b"data: two\n\n"

    async def stream(_: Request) -> StreamingResponse:
        return StreamingResponse(pieces(), media_type="text/event-stream")

    app.router.routes.insert(0, Route("/_stream", stream))
    sent = await _raw_get(
        app,
        "/_stream",
        [(b"x-request-id", b"caller-3")],
        on_body=lambda message: message.get("body") and first_delivered.set(),
    )
    assert _response_ids(sent) == ["caller-3"]
    bodies = [m["body"] for m in sent if m["type"] == "http.response.body" and m.get("body")]
    assert bodies == [b"data: one\n\n", b"data: two\n\n"]
