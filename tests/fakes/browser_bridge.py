"""浏览器桥接服务的取密接口（查看、兑换、作废），经 httpx.MockTransport 提供。

按接口约定：三个接口都要服务密钥（`X-Redeem-Key`，缺或错 403）和本人令牌（没有 401）；
令牌的 sub 不是票据主人、票据不存在或已兑换一律 404。每个请求都记下来。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt

BASE_URL = "http://browser-bridge.demo.svc"
MCP_URL = "https://bridge.example.com/mcp"
KEY = "redeem-key-for-tests-0123456789"
PREFIX = "/internal/browser/v1/secrets/"


class FakeBridge:
    def __init__(self) -> None:
        self.tickets: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        # 按顺序先返回这些状态码（再照常处理），模拟 401 / 503 / 403 等。
        self.statuses: list[int] = []

    def add(self, secret_id: str, value: str, *, owner: str = "owner", **extra: Any) -> None:
        now = datetime.now(UTC)
        self.tickets[secret_id] = {
            "id": secret_id,
            "owner": owner,
            "agent": "agent:demo",
            "device": "Laptop",
            "session_id": 123,
            "origin": "https://mail.example.com/settings",
            "label": "Demo 授权码",
            "length": len(value),
            "possibly_exposed": False,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=10)).isoformat(),
            "value": value,
            **extra,
        }

    def calls(self, method: str) -> list[str]:
        return [path for m, path, _ in self.requests if m == method]

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path, dict(request.headers)))
        if self.statuses:
            status = self.statuses.pop(0)
            return httpx.Response(status, json={"code": status, "message": "x"})
        if request.headers.get("x-redeem-key") != KEY:
            return httpx.Response(403, json={"code": 403, "message": "forbidden"})
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return httpx.Response(401, json={"code": 401, "message": "unauthorized"})
        sub = jwt.decode(auth[7:], options={"verify_signature": False}).get("sub")
        rest = path.removeprefix(PREFIX)
        secret_id, _, action = rest.partition("/")
        ticket = self.tickets.get(secret_id)
        if ticket is None or ticket["owner"] != sub:
            return httpx.Response(404, json={"code": 404, "message": "not found"})
        meta = {k: v for k, v in ticket.items() if k != "value"}
        if request.method == "GET" and not action:
            return httpx.Response(200, json={"code": 0, "data": meta})
        if request.method == "POST" and action == "redeem":
            del self.tickets[secret_id]
            return httpx.Response(200, json={"code": 0, "data": {**meta, "value": ticket["value"]}})
        if request.method == "DELETE" and not action:
            del self.tickets[secret_id]
            return httpx.Response(200, json={"code": 0, "data": {"id": secret_id, "deleted": True}})
        return httpx.Response(405, json={"code": 405, "message": "method"})


def install(
    monkeypatch: Any, bridge: FakeBridge, others: dict[str, FakeBridge] | None = None
) -> None:
    """`others`：{主机名: 另一个取密服务}，模拟配了多个取密接口。"""
    from coreman.core.personal_credentials import browser_secret

    hosts = {"browser-bridge.demo.svc": bridge, **(others or {})}

    def factory(url: httpx.URL) -> httpx.AsyncBaseTransport:
        if url.host not in hosts:
            raise AssertionError(f"unexpected host {url.host}")
        return httpx.MockTransport(hosts[url.host].handle)

    monkeypatch.setattr(browser_secret, "transport_factory", factory)
    monkeypatch.setattr(browser_secret, "RETRY_DELAY", 0)
