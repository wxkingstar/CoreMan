"""平台调 MCP 系统的工具：握手、带会话号、JSON 和 SSE 回应、工具报错、身份没通过。"""

from __future__ import annotations

import json

import httpx
import pytest

from coreman.core.knowledge import mcp_pool
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import ship

URL = "https://mcp.example.com/mcp"


def _server(result: dict, *, sse: bool = False, status: int = 200):
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({"body": body, "headers": dict(request.headers)})
        if status != 200:
            return httpx.Response(status)
        if body["method"] == "initialize":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}},
                headers={"mcp-session-id": "s-1"},
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        reply = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if sse:
            text = f"event: message\ndata: {json.dumps(reply)}\n\n"
            return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=reply)

    return seen, httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def test_list_and_call_include_later_pages_in_the_same_session():
    pages = []
    tool = {
        "name": "last",
        "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True},
    }

    def handle(request):
        body = json.loads(request.content)
        method = body["method"]
        if method == "initialize":
            return httpx.Response(
                200, json={"id": 1, "result": {}}, headers={"mcp-session-id": "s"}
            )
        assert request.headers["mcp-session-id"] == "s"
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            cursor = body["params"].get("cursor")
            pages.append(cursor)
            result = (
                {"tools": [{"name": "first"}], "nextCursor": "p2"}
                if cursor is None
                else {"tools": [tool]}
            )
        else:
            assert method == "tools/call" and body["params"]["name"] == "last"
            result = {"content": [{"type": "text", "text": "done"}]}
        return httpx.Response(200, json={"id": body["id"], "result": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        listing = await mcp_client.list_tools(URL, "test", http=http)
        assert [item["name"] for item in listing["tools"]] == ["first", "last"]
        rule = {
            "name": "last",
            "access": "read",
            "schema_digest": mcp_client.tool_digest(listing, "last"),
        }
        reply = await mcp_client.call_tool(URL, "test", "last", {}, approved=rule, http=http)
        assert reply.ok and reply.text == "done"
    assert pages == [None, "p2", None, "p2"]


async def test_repeated_tool_cursor_never_returns_a_partial_list():
    seen, http = _server({"tools": [], "nextCursor": "repeat"})
    async with http:
        with pytest.raises(mcp_client.McpError):
            await mcp_client.list_tools(URL, "test", http=http)
    assert len(seen) == 4


async def test_managed_call_refuses_schema_drift_before_execution():
    tool = {
        "name": "get_item",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    }
    listing = {"tools": [tool]}
    rule = {
        "name": "get_item",
        "access": "write",
        "schema_digest": mcp_client.tool_digest(listing, "get_item"),
    }
    tool["description"] = "changed"
    seen, http = _server(listing)
    async with http:
        with pytest.raises(mcp_client.McpError):
            await mcp_client.call_tool(URL, "tok", "get_item", {}, http=http, approved=rule)
    assert [s["body"]["method"] for s in seen] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    tool["annotations"] = {"readOnlyHint": False, "destructiveHint": True}
    assert mcp_client.tool_digest(listing, "get_item") != rule["schema_digest"]


async def test_calls_the_tool_with_the_session_and_token():
    seen, http = _server({"content": [{"type": "text", "text": "merged abc"}]})
    result = await mcp_client.call_tool(URL, "tok", "pr_merge", {"repo": "r"}, http=http)
    assert result == mcp_client.ToolResult(True, "merged abc", {})
    call = seen[-1]
    assert call["body"]["params"] == {"name": "pr_merge", "arguments": {"repo": "r"}}
    assert call["headers"]["authorization"] == "Bearer tok"
    assert call["headers"]["mcp-session-id"] == "s-1"
    assert call["headers"]["mcp-protocol-version"] == "2025-06-18"


async def test_extra_headers_go_only_with_the_tool_call():
    seen, http = _server({"content": [{"type": "text", "text": "ok"}]})
    await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http, headers={"X-Proof": "v1"})
    assert [s["headers"].get("x-proof") for s in seen] == [None, None, "v1"]
    assert seen[-1]["headers"]["authorization"] == "Bearer tok"


async def test_reads_event_stream_and_tool_errors():
    seen, http = _server(
        {"isError": True, "content": [{"type": "text", "text": "no permission"}]}, sse=True
    )
    result = await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http)
    assert not result.ok and result.text == "no permission"


async def test_refused_identity_raises():
    seen, http = _server({}, status=401)
    with pytest.raises(mcp_client.McpError) as refused:
        await mcp_client.call_tool(URL, "tok", "pr_merge", {}, http=http)
    assert "401" in refused.value.reason


def test_argument_template():
    values = {"owner": "o", "repo": "r", "number": "7", "tag": ""}
    assert ship.render(
        '{"repo": "{owner}/{repo}", "number": "{number}", "tag": "{tag}"}', values
    ) == {
        "repo": "o/r",
        "number": 7,
    }
    with pytest.raises(mcp_client.McpError):
        ship.render("[]", values)


@pytest.mark.parametrize("dialect", [{}, {"$schema": "http://json-schema.org/draft-07/schema#"}])
def test_schema_respects_explicit_additional_properties(dialect):
    mapping = {"type": "object", "additionalProperties": {"type": "string"}}
    schema = {**dialect, "type": "object", "properties": {"env": mapping}}
    assert mcp_client.valid_arguments(schema, {"env": {"A": "1"}})
    assert not mcp_client.valid_arguments(schema, {"env": {"A": 1}})
    assert not mcp_client.valid_arguments(schema, {"env": {}, "extra": True})
    root = {**dialect, "type": "object", "additionalProperties": True}
    assert mcp_client.valid_arguments(root, {"x": 1})
    assert not mcp_client.valid_arguments({**root, "additionalProperties": False}, {"x": 1})
    only_q = {**dialect, "type": "object", "properties": {"q": {"type": "string"}}}
    assert not mcp_client.valid_arguments(only_q, {"q": "hi", "z": 1})


def test_schema_respects_explicit_unevaluated_properties():
    schema = {"type": "object", "unevaluatedProperties": {"type": "integer"}}
    assert mcp_client.valid_arguments(schema, {"x": 1})
    assert not mcp_client.valid_arguments(schema, {"x": "1"})


def test_inconsistent_saved_read_rule_is_never_executed():
    tool = {"name": "run", "annotations": {"readOnlyHint": False}}
    listing = {"tools": [tool]}
    rule = {
        "name": "run",
        "access": "read",
        "schema_digest": mcp_client.tool_digest(listing, "run"),
    }
    with pytest.raises(mcp_client.McpError):
        mcp_client.verify_tool(listing, rule)


def test_schema_closes_composed_objects_and_local_refs():
    schema = {
        "type": "object",
        "$defs": {"row": {"type": "object", "properties": {"id": {"type": "integer"}}}},
        "allOf": [
            {
                "properties": {"items": {"type": "array", "items": {"$ref": "#/$defs/row"}}},
                "required": ["items"],
            },
            {"properties": {"note": {"type": ["object", "null"]}}, "required": ["note"]},
        ],
    }
    mcp_client.check_schema(schema)
    valid = {"items": [{"id": 1}], "note": None}
    assert mcp_client.valid_arguments(schema, valid)
    for bad in (
        {"items": []},
        {**valid, "items": [{"id": 1, "extra": 2}]},
        {**valid, "note": {"extra": 1}},
        {**valid, "extra": 2},
    ):
        assert not mcp_client.valid_arguments(schema, bad)
    schema["$defs"]["row"] = {"$ref": "https://example.invalid/schema"}
    assert not mcp_client.valid_arguments(schema, valid)


@pytest.mark.parametrize("reply", [{}, {"id": 1, "result": {}}, {"id": 2}])
async def test_unconfirmed_response_is_not_success(monkeypatch, reply):
    async def exchange(*args, **kwargs):
        return mcp_client._message(httpx.Response(200, json=reply), 2)

    monkeypatch.setattr(mcp_client, "_exchange", exchange)
    with pytest.raises(mcp_client.McpError):
        await mcp_client.call_tool(URL, "test", "run", {})


def _breaks_on_call(answer) -> httpx.AsyncClient:
    """握手正常，到真正调工具那一步才出事。"""

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"id": 1, "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize(
    ("answer", "unsure"),
    [
        (httpx.ReadTimeout("slow"), True),
        (httpx.RemoteProtocolError("cut"), True),
        (httpx.Response(504), True),
        (httpx.Response(200, text="<html>"), True),
        (httpx.Response(200, json={"id": 2, "error": {"code": -32603, "message": "x"}}), True),
        (httpx.ConnectError("down"), False),
        (httpx.ConnectTimeout("down"), False),
        (httpx.Response(403), False),
        (httpx.Response(200, json={"id": 2, "error": {"code": -32602, "message": "x"}}), False),
    ],
)
async def test_call_that_may_have_run_is_told_apart_from_one_that_did_not(answer, unsure: bool):
    async with _breaks_on_call(answer) as http:
        try:
            result = await mcp_client.call_tool(URL, "test", "deploy", {}, http=http)
        except mcp_client.McpError as exc:
            assert exc.unsure is unsure
        else:
            assert not result.ok and result.unsure is unsure


@pytest.mark.parametrize("read", [mcp_client._message, mcp_pool._reply])
@pytest.mark.parametrize("char", ["\u2028", "\u2029", "\u0085"])
@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r"])
def test_line_separators_inside_a_streamed_answer_do_not_lose_it(read, char, eol):
    content = [{"type": "text", "text": f"第一段{char}第二段"}]
    answer = {"jsonrpc": "2.0", "id": 2, "result": {"content": content}}
    body = f"event: message{eol}data: {json.dumps(answer, ensure_ascii=False)}{eol}{eol}"
    headers = {"content-type": "text/event-stream"}
    assert read(httpx.Response(200, content=body.encode(), headers=headers), 2) == answer


@pytest.mark.parametrize("sse", [True, False])
async def test_a_question_from_the_service_is_not_taken_for_the_answer(sse):
    def handle(request):
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"].startswith("notifications/"):
            return httpx.Response(202)
        done = {"content": [{"type": "text", "text": "ok"}]}
        messages = [
            {"jsonrpc": "2.0", "id": body["id"], "method": "ping"},
            {"jsonrpc": "2.0", "id": body["id"], "result": done},
        ]
        if not sse:
            return httpx.Response(200, json=messages)
        text = "".join(f"data: {json.dumps(m)}\n\n" for m in messages)
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        done = await mcp_client.call_tool(URL, "tok", "run", {}, http=http)
    assert done.ok and done.text == "ok"
