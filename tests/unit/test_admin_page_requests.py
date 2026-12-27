"""管理页面发出的请求，后端都要有对应的接口。

web/tests/adminRequests.json 是两边共用的一份清单：前端用例（web/tests/adminRequests.spec.ts）
保证页面真的这样发，这里保证后端真的收：地址、方法、查询参数和请求体的字段名都要对得上。
"""

from __future__ import annotations

import base64
import json
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts

from coreman.api.main import create_app
from coreman.core.config import Settings

CONTRACT = Path(__file__).resolve().parents[2] / "web" / "tests" / "adminRequests.json"
CASES: list[dict[str, Any]] = json.loads(CONTRACT.read_text(encoding="utf-8"))


@cache
def backend() -> FastAPI:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL="postgresql+asyncpg://u@db.example.com/coreman",
        PUBLIC_BASE_URL="https://coreman.example.com",
        MASTER_KEY=base64.b64encode(b"k" * 32).decode(),
        SESSION_SECRET="s" * 32,
        COREMAN_ENV="prod",
    )
    return create_app(settings)


def openapi() -> dict[str, Any]:
    return backend().openapi()  # FastAPI 只生成一次


def operation(method: str, path: str) -> dict[str, Any] | None:
    """这个地址真正落到哪个接口：用后端自己的登记顺序与参数类型去匹配。"""
    for route in iter_route_contexts(backend().routes):
        if method in (route.methods or ()) and route.path_regex.match(path):
            found: dict[str, Any] = openapi()["paths"][route.path_format][method.lower()]
            return found
    return None


def fields(schema: dict[str, Any]) -> set[str]:
    """请求体能带的字段名；可空或多选一的取全部。"""
    if ref := schema.get("$ref"):
        return fields(openapi()["components"]["schemas"][ref.rsplit("/", 1)[-1]])
    names = set(schema.get("properties", {}))
    for option in schema.get("anyOf", []):
        names |= fields(option)
    return names


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["call"])
def test_backend_accepts_what_the_page_sends(case: dict[str, Any]) -> None:
    method, url = case["request"].split(" ")
    parts = urlsplit(url)
    op = operation(method, unquote(parts.path))
    assert op is not None, f"后端没有 {method} {parts.path}"

    query = [p for p in op.get("parameters", []) if p["in"] == "query"]
    sent = {name for name, _ in parse_qsl(parts.query)}
    assert sent <= {p["name"] for p in query}
    assert {p["name"] for p in query if p.get("required")} <= sent
    body = op.get("requestBody", {})
    if body.get("required"):
        assert "body" in case
    if isinstance(case.get("body"), dict) and case["body"]:
        assert set(case["body"]) <= fields(body["content"]["application/json"]["schema"])
