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
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.validators import validator_for
from referencing import Registry
from referencing.exceptions import Unresolvable

from coreman.core.relay.safe_transport import RegisteredTransport
from coreman.core.relay.sse import split_lines

PROTOCOL_VERSION = "2025-06-18"
TIMEOUT = 60.0
TEXT_MAX = 4000
# JSON-RPC 的「内部错误」：和 HTTP 500 一样，不知道执行到哪了。
INTERNAL_ERROR = -32603


class McpError(Exception):
    """没调成（连不上、身份没通过、协议错误）：`reason` 写给人看。

    `unsure`：工具调用已经发出去了、没拿到答复，不知道执行没执行。
    """

    def __init__(self, reason: str, *, unsure: bool = False) -> None:
        self.reason, self.unsure = reason, unsure
        super().__init__(reason)


@dataclass(frozen=True)
class ToolResult:
    """工具的结果：`ok` 为假是工具自己说没做成（isError），`text` 是它的文字说明。
    `unsure`：服务内部出错，不知道执行没执行。"""

    ok: bool
    text: str
    data: dict[str, Any] = field(default_factory=dict)
    unsure: bool = False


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
    """从回应里取出编号是 `want` 的那条 JSON-RPC 回应。两个方向各自编号，对方自己发来的请求
    可能用同一个编号：只认带 `result` 或 `error` 的。"""

    def answers(item: Any) -> bool:
        return (
            isinstance(item, dict)
            and item.get("id") == want
            and ("result" in item or "error" in item)
        )

    kind = response.headers.get("content-type", "")
    if kind.startswith("text/event-stream"):
        for line in split_lines(response.text):
            if not line.startswith("data:"):
                continue
            try:
                item = json.loads(line[5:].strip())
            except ValueError:
                continue
            if answers(item):
                return dict(item)
        raise McpError("MCP 服务没有返回结果")
    try:
        item = response.json()
    except ValueError:
        raise McpError("MCP 服务返回的不是 JSON") from None
    if isinstance(item, list):
        item = next((i for i in item if answers(i)), None)
    if not answers(item):
        raise McpError("MCP 服务没有返回结果")
    return dict(item)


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


def tool_definition(listing: dict[str, Any], name: str) -> dict[str, Any]:
    found = [t for t in listing.get("tools", []) if isinstance(t, dict) and t.get("name") == name]
    if len(found) != 1:
        raise McpError("未找到唯一的工具定义")
    return found[0]


def tool_digest(listing: dict[str, Any], name: str) -> str:
    tool = tool_definition(listing, name)
    return hashlib.sha256(json.dumps(tool, sort_keys=True).encode()).hexdigest()


def check_schema(schema: dict[str, Any]) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise McpError("工具输入必须是对象")
    if not isinstance(schema.get("$schema", ""), str):
        raise McpError("输入定义版本无效")
    validator = validator_for(schema, default=Draft202012Validator)
    meta = validator.META_SCHEMA
    if "$schema" in schema and schema["$schema"].rstrip("#") != str(
        meta.get("$id", meta.get("id"))
    ).rstrip("#"):
        raise McpError("不支持的输入定义版本")
    try:
        validator.check_schema(schema)
    except (SchemaError, RecursionError) as exc:
        raise McpError("工具输入定义无效") from exc


def _strict(schema: Any, *, modern: bool, boundary: bool = True) -> Any:
    """在对象边界拒绝额外字段。组合分支共用一个对象，不能逐个分支封闭。"""
    if not isinstance(schema, dict):
        return schema
    out = dict(schema)
    for key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if key in schema:
            out[key] = {
                k: _strict(v, modern=modern, boundary=key != "dependentSchemas")
                for k, v in schema[key].items()
            }
    for key in ("items", "prefixItems", "allOf", "anyOf", "oneOf", "then", "else"):
        if key in schema:
            value = schema[key]
            nested = key in ("items", "prefixItems")
            if isinstance(value, list):
                out[key] = [_strict(v, modern=modern, boundary=nested) for v in value]
            else:
                out[key] = _strict(value, modern=modern, boundary=nested)
    if boundary and "additionalProperties" not in schema and "unevaluatedProperties" not in schema:
        if modern:
            out["unevaluatedProperties"] = False
        elif "$ref" not in schema:
            out["additionalProperties"] = False
    return out


def valid_arguments(schema: dict[str, Any], arguments: Any) -> bool:
    if not isinstance(arguments, dict):
        return False
    try:
        raw = json.dumps(arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode()) > 16384:
            return False
        # 空 registry 不会为上游定义中的引用发起网络请求。
        validator = validator_for(schema, default=Draft202012Validator)
        validator(schema, registry=Registry()).validate(arguments)
        strict = _strict(schema, modern="unevaluatedProperties" in validator.VALIDATORS)
        validator(strict, registry=Registry()).validate(arguments)
    except (TypeError, ValueError, RecursionError, SchemaError, ValidationError, Unresolvable):
        return False
    return True


def requires_write(hints: dict[str, Any]) -> bool:
    return hints.get("readOnlyHint") is False or hints.get("destructiveHint") is True


def verify_tool(listing: dict[str, Any], rule: dict[str, Any]) -> None:
    if rule["access"] == "read":
        tool = tool_definition(listing, rule["name"])
        if requires_write(tool.get("annotations") or {}):
            raise McpError("上游声明会修改数据的工具只能发布为写")
    if tool_digest(listing, rule["name"]) != rule["schema_digest"]:
        raise McpError("工具定义已变更，需重新审核")


async def _list_all(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, Any]:
    """在同一会话中取完工具清单。游标异常时拒绝使用不完整的清单。"""
    tools = []
    seen: set[str] = set()
    params: dict[str, str] = {}
    while True:
        rid = 3 + len(seen)
        response = await client.post(
            url,
            headers=headers,
            json={"jsonrpc": "2.0", "id": rid, "method": "tools/list", "params": params},
        )
        _check(response)
        page = _message(response, rid).get("result")
        if not isinstance(page, dict) or not isinstance(page.get("tools"), list):
            raise McpError("读取工具清单失败")
        tools.extend(page["tools"])
        cursor = page.get("nextCursor")
        if cursor is None:
            return {"tools": tools}
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 99:
            raise McpError("工具清单分页异常，无法读取全部工具")
        seen.add(cursor)
        params = {"cursor": cursor}


async def _exchange(
    url: str,
    token: str,
    *,
    name: str | None = None,
    arguments: dict[str, Any] | None = None,
    approved: dict[str, Any] | None = None,
    extra: dict[str, str] | None = None,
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
            listing = await _list_all(client, url, headers)
            if name is None:
                return listing
            if not approved or approved["name"] != name:
                raise McpError("未审核的工具")
            verify_tool(listing, approved)
        try:
            response = await client.post(
                url,
                headers={**headers, **(extra or {})},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise  # 连接没建起来：没发出去
        except httpx.HTTPError as exc:
            raise McpError(f"连不上 MCP 服务（{type(exc).__name__}）", unsure=True) from None
        try:
            _check(response)
            return _message(response, 2)
        except McpError as exc:
            # 3xx、4xx 是没接这次调用；其余（服务端出错、答复读不懂）可能已经执行了。
            refused = 300 <= response.status_code < 500
            raise McpError(exc.reason, unsure=not refused) from None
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
    headers: dict[str, str] | None = None,
) -> ToolResult:
    """调一次工具。指定审核规则时，在同一上游会话中复查清单。`headers` 只随这次工具调用发。"""
    reply = await _exchange(
        url, token, name=name, arguments=arguments, http=http, approved=approved, extra=headers
    )
    if "error" in reply:
        error = reply["error"] or {}
        return ToolResult(
            False,
            str(error.get("message") or "工具调用出错")[:TEXT_MAX],
            unsure=error.get("code") == INTERNAL_ERROR,
        )
    result = reply.get("result")
    if not isinstance(result, dict):
        raise McpError("MCP 服务没有返回结果", unsure=True)
    data = result.get("structuredContent")
    return ToolResult(
        not bool(result.get("isError")), _text(result), data if isinstance(data, dict) else {}
    )
