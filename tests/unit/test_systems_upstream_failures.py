"""Business systems and MCP services that are down, refuse the handshake or answer with an error:
the caller gets a reason it can show, never a success and never an unhandled exception."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from coreman.core.auth.token_providers import IssuedToken
from coreman.core.systems_catalog import fetch, mcp_client
from tests.fakes.business_system import BASE_URL, SPEC_URL

URL = "https://mcp.example.com/mcp"
TOOL = {"name": "pr_merge", "inputSchema": {"type": "object"}}

Reply = Callable[[httpx.Request, dict[str, Any]], httpx.Response]


# ---- MCP 服务 ------------------------------------------------------------------------------


def service(**special: Reply) -> tuple[list[str], httpx.AsyncClient]:
    """An MCP service that works, except for the methods given in `special` (`tools_call=...`).
    Returns the methods it was asked for, in order, and a client that reaches it."""
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method = body["method"]
        asked.append(method)
        if answer := special.get(method.replace("/", "_")):
            return answer(request, body)
        if method == "notifications/initialized":
            return httpx.Response(202)
        result: dict[str, Any] = {
            "initialize": {"protocolVersion": "2025-06-18"},
            "tools/list": {"tools": [TOOL]},
            "tools/call": {"content": [{"type": "text", "text": "merged"}]},
        }[method]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    return asked, httpx.AsyncClient(transport=httpx.MockTransport(handle))


def error(details: dict[str, Any] | None) -> Reply:
    return lambda request, body: httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "error": details}
    )


def status(code: int) -> Reply:
    return lambda request, body: httpx.Response(code, text="<html>upstream trouble</html>")


def drops(kind: type[httpx.TransportError]) -> Reply:
    def fail(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        raise kind("secret-internal-host:8443", request=request)

    return fail


@pytest.mark.parametrize(
    ("details", "said"),
    [
        ({"code": -32602, "message": "pull request is not mergeable"}, "pull request is not"),
        ({"code": -32603}, "工具调用出错"),
        (None, "工具调用出错"),
    ],
    ids=["with-reason", "without-reason", "empty"],
)
async def test_a_protocol_error_is_a_failure_with_the_services_reason(
    details: dict[str, Any] | None, said: str
) -> None:
    _, http = service(tools_call=error(details))
    async with http:
        result = await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http)
    assert result.ok is False and result.text.startswith(said) and result.data == {}


@pytest.mark.parametrize(
    ("special", "said", "called"),
    [
        (
            {"initialize": error({"code": -32000, "message": "unsupported version"})},
            ["握手失败", "unsupported version"],
            False,
        ),
        ({"initialize": status(502)}, ["出错", "502"], False),
        # 地址写错、被限流也不能当成有结果。
        ({"initialize": status(404)}, ["出错", "404"], False),
        ({"notifications_initialized": status(503)}, ["出错", "503"], False),
        ({"tools_call": status(500)}, ["出错", "500"], True),
        ({"tools_call": status(429)}, ["出错", "429"], True),
        ({"initialize": drops(httpx.ConnectError)}, ["连不上", "ConnectError"], False),
        ({"tools_call": drops(httpx.ReadTimeout)}, ["连不上", "ReadTimeout"], True),
    ],
    ids=[
        "handshake-refused",
        "bad-gateway",
        "not-found",
        "not-ready",
        "call-fails",
        "rate-limited",
        "unreachable",
        "no-answer",
    ],
)
async def test_a_service_in_trouble_says_why(
    special: dict[str, Reply], said: list[str], called: bool
) -> None:
    asked, http = service(**special)
    async with http:
        with pytest.raises(mcp_client.McpError) as failed:
            await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http)
    assert all(word in failed.value.reason for word in said), failed.value.reason
    # 原因会显示给人看：不带服务返回的页面，也不带内部地址。
    assert "html" not in failed.value.reason and "secret" not in failed.value.reason
    assert ("tools/call" in asked) is called


async def test_listing_tools_of_a_service_in_trouble_says_why() -> None:
    _, http = service(tools_list=status(502))
    async with http:
        with pytest.raises(mcp_client.McpError, match="502"):
            await mcp_client.list_tools(URL, "tok", http=http)


async def test_a_rule_reviewed_for_another_tool_does_not_let_this_one_run() -> None:
    reviewed = {
        "name": "pr_merge",
        "access": "write",
        "schema_digest": mcp_client.tool_digest({"tools": [TOOL]}, "pr_merge"),
    }
    for approved in (reviewed, {}):
        asked, http = service()
        async with http:
            with pytest.raises(mcp_client.McpError, match="未审核"):
                await mcp_client.call_tool(
                    URL, "tok", "repo_delete", {}, http=http, approved=approved
                )
        assert "tools/call" not in asked
    asked, http = service()
    async with http:
        assert (
            await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http, approved=reviewed)
        ).ok


# ---- 拉业务系统的接口描述 ------------------------------------------------------------------

BEARER = IssuedToken("bearer-token-value", 300, 2_000_000_000, "bearer")


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_a_description_that_cannot_be_reached_is_reported_as_such(
    monkeypatch: pytest.MonkeyPatch, kind: type[httpx.TransportError]
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise kind("secret-internal-host:8443", request=request)

    monkeypatch.setattr(fetch, "transport_factory", lambda url: httpx.MockTransport(fail))
    with pytest.raises(fetch.FetchError) as failed:
        await fetch.fetch_spec(SPEC_URL, base_url=BASE_URL, token=BEARER, etag=None)
    assert failed.value.code == "unreachable" and "secret" not in str(failed.value)


async def test_a_description_that_never_arrives_is_given_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(fetch, "transport_factory", lambda url: httpx.MockTransport(hang))
    monkeypatch.setattr(fetch, "TIMEOUT_SECONDS", 0.01)
    with pytest.raises(fetch.FetchError) as failed:
        await fetch.fetch_spec(SPEC_URL, base_url=BASE_URL, token=BEARER, etag=None)
    assert failed.value.code == "unreachable"
