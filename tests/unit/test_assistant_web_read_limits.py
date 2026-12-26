"""助理读网页：出错的页面、读不了的类型、过大的正文、跳转太多与连不上，各给各的原因代码。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.core.assistants import web_access

URL = "https://docs.example.org/page"
LIMIT = 2 * 1024 * 1024


async def _read(
    serve: Callable[[httpx.Request], Any], url: str = URL
) -> tuple[dict[str, str], list[str]]:
    """经模拟传输读一次，返回（结果, 请求过的路径）；域名一律放行。"""
    paths: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        found = serve(request)
        response: httpx.Response = await found if asyncio.iscoroutine(found) else found
        return response

    async def check(_url: httpx.URL) -> bool:
        return True

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        return await asyncio.wait_for(web_access.read(client, url, check), 5), paths


@pytest.mark.parametrize("status", [404, 500])
async def test_an_error_page_is_not_handed_over_as_content(status: int) -> None:
    out, _ = await _read(lambda _r: httpx.Response(status, text="Page not found"))
    assert out == {"error": "web_request_failed"}


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        ({"Content-Type": "image/png"}, b"\x89PNG"),
        ({"Content-Type": "application/pdf"}, b"%PDF"),
        # 没写类型的不猜。
        ({}, b"hello"),
        # 类型对、但正文是压缩过的：解开之后可能很大，不碰。
        ({"Content-Type": "text/plain", "Content-Encoding": "gzip"}, b"\x1f\x8b"),
    ],
)
async def test_only_plain_uncompressed_text_is_read(headers: dict[str, str], body: bytes) -> None:
    async def pieces() -> AsyncIterator[bytes]:
        yield body

    out, _ = await _read(lambda _r: httpx.Response(200, headers=headers, content=pieces()))
    assert out == {"error": "unsupported_content"}


@pytest.mark.parametrize("mime", ["text/plain", "Text/Markdown; charset=utf-8"])
async def test_text_types_are_read_whatever_their_case_and_parameters(mime: str) -> None:
    out, _ = await _read(
        lambda _r: httpx.Response(200, headers={"Content-Type": mime}, content="说明".encode())
    )
    assert (out["source"], out["text"]) == (URL, "说明")


async def test_an_oversized_page_stops_being_read_at_the_limit() -> None:
    """上限按实际收到的字节算（分块传输没有长度头），一超就停，后面的不再收。"""
    chunk, sent = b"x" * (512 * 1024), 0

    async def pieces() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):
            sent += len(chunk)
            yield chunk

    out, _ = await _read(
        lambda _r: httpx.Response(200, headers={"Content-Type": "text/plain"}, content=pieces())
    )
    assert out == {"error": "web_page_too_large"}
    assert sent == LIMIT + len(chunk)


async def test_a_page_right_at_the_limit_is_read_and_its_text_is_cut() -> None:
    body = b"y" * LIMIT
    out, _ = await _read(
        lambda _r: httpx.Response(200, headers={"Content-Type": "text/plain"}, content=body)
    )
    assert out["text"] == "y" * 32000


@pytest.mark.parametrize(("hops", "error"), [(3, None), (4, "too_many_redirects")])
async def test_three_redirects_are_followed_and_a_fourth_is_not(
    hops: int, error: str | None
) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        step = int(request.url.path.removeprefix("/"))
        if step < hops:
            return httpx.Response(302, headers={"Location": f"/{step + 1}"})
        return httpx.Response(200, text="到了")

    out, paths = await _read(serve, "https://docs.example.org/0")
    assert paths == ["/0", "/1", "/2", "/3"]
    if error is None:
        assert (out["source"], out["text"]) == ("https://docs.example.org/3", "到了")
    else:
        assert out == {"error": error}


async def test_a_failed_connection_is_reported_as_a_code() -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert (await _read(serve))[0] == {"error": "web_request_failed"}


async def test_an_unparsable_address_is_reported_as_a_code() -> None:
    out, paths = await _read(
        lambda _r: httpx.Response(200, text="x"), "https://docs.example.org:bad/"
    )
    assert out == {"error": "web_request_failed"} and paths == []


async def test_a_charset_that_is_not_a_text_encoding_is_reported_as_a_code() -> None:
    """对方声明的字符集名字认得、却解不成文字：给原因代码，不往外抛。"""
    out, _ = await _read(
        lambda _r: httpx.Response(
            200, headers={"Content-Type": "text/plain; charset=hex"}, content=b"zz"
        )
    )
    assert out == {"error": "web_request_failed"}


async def test_a_page_that_never_finishes_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """整次读取共用一个总时限：对方一直不给内容也不会挂住这一轮。时限换成立刻到点。"""
    limits: list[float] = []

    def timeout(seconds: float) -> asyncio.Timeout:
        limits.append(seconds)
        return asyncio.timeout(0)

    monkeypatch.setattr(web_access, "asyncio", SimpleNamespace(timeout=timeout))
    out, _ = await _read(lambda _r: asyncio.Event().wait())
    assert out == {"error": "web_request_failed"} and limits == [15]
