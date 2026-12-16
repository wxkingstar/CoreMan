"""平台自己调一个已登记的 MCP 系统（token_delivery=mcp）的工具：Streamable HTTP，一次只调一个工具。

握手（initialize → notifications/initialized）后发 tools/call，回应是 JSON 或 SSE 都认。
令牌由调用方按要代表的那个人签发，只放在请求头里；只向系统登记的那个地址发请求
（`RegisteredTransport`），不跟随跳转。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from coreman.core.relay.safe_transport import RegisteredTransport

PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 60.0
TEXT_MAX = 4000


class McpError(Exception):
    """没调成（连不上、身份没通过、协议错误）：`reason` 写给人看。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ToolResult:
    """工具的结果：`ok` 为假是工具自己说没做成（isError），`text` 是它的文字说明。"""

    ok: bool
    text: str
    data: dict[str, Any] = field(default_factory=dict)


def make_http(url: str, *, timeout: float = TIMEOUT) -> httpx.AsyncClient:
    target = httpx.URL(url)
    if target.scheme not in ("http", "https") or not target.host or target.userinfo:
        raise McpError("MCP 地址不对")
    port = target.port or (443 if target.scheme == "https" else 80)
    return httpx.AsyncClient(
        transport=RegisteredTransport(target.host, port, scheme=target.scheme),
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
    )


def _message(response: httpx.Response, want: int) -> dict[str, Any]:
    """从回应里取出编号是 `want` 的那条 JSON-RPC 消息。"""
    kind = response.headers.get("content-type", "")
    if kind.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                item = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("id") == want:
                return item
        raise McpError("MCP 服务没有返回结果")
    try:
        item = response.json()
    except ValueError:
        raise McpError("MCP 服务返回的不是 JSON") from None
    if isinstance(item, list):
        item = next((i for i in item if isinstance(i, dict) and i.get("id") == want), None)
    if not isinstance(item, dict):
        raise McpError("MCP 服务没有返回结果")
    return item


def _check(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        raise McpError(f"MCP 服务没认下这个身份（HTTP {response.status_code}）")
    if response.status_code >= 400:
        raise McpError(f"MCP 服务出错（HTTP {response.status_code}）")


def _text(result: dict[str, Any]) -> str:
    parts = [
        str(item.get("text") or "")
        for item in result.get("content") or []
        if isinstance(item, dict) and item.get("type") == "text"
    ]
    text = "\n".join(p for p in parts if p).strip()
    if not text and isinstance(result.get("structuredContent"), dict):
        text = json.dumps(result["structuredContent"], ensure_ascii=False)
    return text[:TEXT_MAX]


def tool_digest(listing: dict[str, Any], name: str, fields: list[str]) -> str:
    """管理员核准精确名称及字段，校验工具的只读声明、必填项和完整定义。"""
    found = [t for t in listing.get("tools", []) if isinstance(t, dict) and t.get("name") == name]
    if len(found) != 1:
        raise McpError("未找到唯一的工具定义")
    tool = found[0]
    flags = tool.get("annotations") or {}
    schema = tool.get("inputSchema") or {}
    if (
        not isinstance(flags, dict)
        or flags.get("readOnlyHint") is not True
        or flags.get("destructiveHint")
        or not isinstance(schema, dict)
        or schema.get("type") != "object"
        or not isinstance(schema.get("properties", {}), dict)
        or not set(fields) <= set(schema.get("properties", {}))
        or not set(schema.get("required", [])) <= set(fields)
    ):
        raise McpError("只允许声明只读且参数范围匹配的工具")
    return hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()


def verify_tool(listing: dict[str, Any], rule: dict[str, Any]) -> None:
    if tool_digest(listing, rule["name"], rule["fields"]) != rule["schema_digest"]:
        raise McpError("工具定义已变更，需重新审核")


async def _exchange(
    url: str,
    token: str,
    *,
    name: str | None = None,
    arguments: dict[str, Any] | None = None,
    approved: dict[str, Any] | None = None,
    http: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    client = http or make_http(url)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    try:
        hello = await client.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "coreman", "version": "1"},
                },
            },
        )
        _check(hello)
        greeting = _message(hello, 1)
        if "error" in greeting:
            raise McpError(f"MCP 握手失败：{(greeting['error'] or {}).get('message') or ''}")
        version = str((greeting.get("result") or {}).get("protocolVersion") or PROTOCOL_VERSION)
        headers["MCP-Protocol-Version"] = version
        session_id = hello.headers.get("mcp-session-id")
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        ready = await client.post(
            url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        _check(ready)
        if name is None or approved is not None:
            response = await client.post(
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            _check(response)
            listing = _message(response, 3).get("result")
            if not isinstance(listing, dict):
                raise McpError("读取工具清单失败")
            if name is None:
                return listing
            if not approved or approved["name"] != name:
                raise McpError("未审核的工具")
            verify_tool(listing, approved)
        response = await client.post(
            url,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        _check(response)
        return _message(response, 2)
    except httpx.HTTPError as exc:
        raise McpError(f"连不上 MCP 服务（{type(exc).__name__}）") from None
    finally:
        if http is None:
            await client.aclose()


async def list_tools(
    url: str, token: str, *, http: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    return await _exchange(url, token, http=http)


async def call_tool(
    url: str,
    token: str,
    name: str,
    arguments: dict[str, Any],
    *,
    http: httpx.AsyncClient | None = None,
    approved: dict[str, Any] | None = None,
) -> ToolResult:
    """调一次工具。指定审核规则时，在同一上游会话中复查清单。"""
    reply = await _exchange(
        url, token, name=name, arguments=arguments, http=http, approved=approved
    )
    if "error" in reply:
        error = reply["error"] or {}
        return ToolResult(False, str(error.get("message") or "工具调用出错")[:TEXT_MAX])
    result = reply.get("result") or {}
    data = result.get("structuredContent")
    return ToolResult(
        not bool(result.get("isError")), _text(result), data if isinstance(data, dict) else {}
    )
