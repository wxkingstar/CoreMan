"""管理台前端发出的请求与接口的对照，后端这一侧。

`tests/fixtures/web_api_requests.json` 由前端用例真的调用 `web/src/api` 的每个函数录下来
（`web/tests/apiContract.spec.ts`），`web_page_requests.json` 是页面不经过它直接发出的
（`web/tests/pageRequestContract.spec.ts`）。这里把每条请求原样发给真实的应用：路由匹配、路径与
查询参数解析、请求体模型校验都真的执行，只有处理函数换成「记下收到了什么」。前后端任何一边改了
地址、方法、参数名、字段名或必填项，这里就会对不上。
"""

from __future__ import annotations

import base64
import copy
import inspect
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from pydantic import BaseModel

from coreman.api.main import create_app
from coreman.api.versioning import require_if_match
from coreman.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures"
# 带版本号的请求在前端样例里一律用这个版本。
SAMPLE_VERSION = 7

# 前端送了、接口不认识也不报错的字段：页面照样提示「已保存」，这一项其实没有生效。
# 只有确认没有后果的才登记；新出现的多半是字段名写错或两边改名没跟上。
IGNORED = {
    # 只能在编辑时改：新建表单把整份员工数据都带上，界面上不显示这几项。
    "POST /api/admin/bots": {
        "auto_switch",
        "group_observe",
        "group_observe_scope",
        "group_role",
        "model_pinned",
        "unprompted_system_tokens",
    },
    # 由平台自己维护，页面把读到的整行带回来。
    "POST /api/admin/systems": {"managed_mcp_skill_id"},
    "PUT /api/admin/systems/{key}": {"managed_mcp_skill_id"},
}
# 类型写成可空、接口不收 null 的：业务系统那一行没有技能编号，它自动开放，页面不给生成候选的入口。
NEVER_NULL = {("assistantsAdmin.assistantsAdmin.prepare", "skill_id")}


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


PAGES = _load("web_page_requests.json")
CALLS: dict[str, dict[str, Any]] = {**_load("web_api_requests.json"), **PAGES["requests"]}
Change = Callable[[Any, Any], None]


class Contract:
    """把请求发给应用，看哪个接口收到、解析成了什么。"""

    def __init__(self, app: FastAPI) -> None:
        self.received: list[tuple[Any, dict[str, Any]]] = []
        for context in iter_route_contexts(app.routes):
            if isinstance(context.original_route, APIRoute):
                context.dependant.call = self._recorder(context)
                for dependant in _tree(context.dependant):
                    # 登录、权限、数据库这些依赖不从请求里取参数，整个换掉；分页等照常解析。
                    if dependant.call is not None and not _declares(dependant):
                        app.dependency_overrides[dependant.call] = lambda: None
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )

    def _recorder(self, context: Any) -> Callable[..., Any]:
        async def accept(**values: Any) -> Response:
            self.received.append((context, values))
            return Response(status_code=204)

        return accept

    async def send(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        """发一条请求，返回校验没通过的明细。"""
        self.received.clear()
        url = request["path"] + (f"?{request['query']}" if request.get("query") else "")
        extra: dict[str, Any] = {}
        if "form" in request:
            files = {k: v[1:] for k, v in request["form"].items() if v.startswith("@")}
            extra["files"] = {k: (name, b"x") for k, name in files.items()}
            extra["data"] = {k: v for k, v in request["form"].items() if k not in files}
        elif "body" in request:
            extra["json"] = request["body"]
        response = await self.client.request(request["method"], url, **extra)
        return response.json()["errors"] if response.status_code == 422 else []


def _tree(dependant: Dependant) -> Iterator[Dependant]:
    for child in dependant.dependencies:
        yield child
        yield from _tree(child)


def _params(dependant: Dependant, kind: str) -> set[str]:
    own = {field.alias for field in getattr(dependant, f"{kind}_params")}
    return own.union(*(_params(child, kind) for child in dependant.dependencies))


def _declares(dependant: Dependant) -> bool:
    return any(_params(dependant, kind) for kind in ("path", "query", "header", "cookie", "body"))


def _ignored(raw: Any, parsed: Any, at: str = "") -> set[str]:
    """请求体里有、模型不认识的字段。"""
    found: set[str] = set()
    if isinstance(raw, dict) and isinstance(parsed, BaseModel):
        fields = type(parsed).model_fields
        names = {n: n for n in fields} | {f.alias: n for n, f in fields.items() if f.alias}
        for key, value in raw.items():
            if key in names:
                found |= _ignored(value, getattr(parsed, names[key]), f"{at}{key}.")
            elif key not in (parsed.model_extra or {}):
                found.add(f"{at}{key}")
    elif isinstance(raw, dict) and isinstance(parsed, dict):
        for key in raw.keys() & parsed.keys():
            found |= _ignored(raw[key], parsed[key], f"{at}{key}.")
    elif isinstance(raw, list) and isinstance(parsed, list | tuple):
        for value, item in zip(raw, parsed, strict=False):
            found |= _ignored(value, item, f"{at.rstrip('.')}[].")
    return found


def _ignored_body(dependant: Dependant, values: dict[str, Any], raw: Any) -> set[str]:
    fields = {field.alias: values[field.name] for field in dependant.body_params}
    embedded = [getattr(f.field_info, "embed", None) for f in dependant.body_params]
    if len(fields) == 1 and not any(embedded):
        return _ignored(raw, next(iter(fields.values())))
    found = set(raw) - set(fields)
    for key in set(raw) & set(fields):
        found |= _ignored(raw[key], fields[key], f"{key}.")
    return found


def _edit(value: Any, path: str, change: Change) -> None:
    """对 `a[].b`、`a[]` 这样的路径指到的每一处调用 change(所在的字典或列表, 键或下标)。"""
    name, _, rest = path.replace("[]", ".[]").lstrip(".").partition(".")
    keys: list[Any] = []
    if name == "[]":
        keys = list(range(len(value))) if isinstance(value, list) else []
    elif isinstance(value, dict) and name in value:
        keys = [name]
    for key in keys:
        if rest:
            _edit(value[key], rest, change)
        else:
            change(value, key)


def _varied(request: dict[str, Any], paths: list[str], change: Change) -> dict[str, Any]:
    """同一条请求，只改请求体和查询参数里指定的字段。"""
    out = copy.deepcopy(request)
    query = dict(parse_qsl(request.get("query", "")))
    for path in paths:
        _edit(out.get("body"), path, change)
        _edit(query, path, change)
    if "query" in request:
        out["query"] = urlencode(query)
    return out


def _about(errors: list[dict[str, Any]], paths: list[str]) -> list[dict[str, Any]]:
    """只留字段自己的问题；「至少改一项」「范围与目标不匹配」这类几个字段之间的规则不算。"""
    names = {re.split(r"[.\[]", path.removesuffix("[]"))[-1] for path in paths}
    return [e for e in errors if e["type"] != "value_error" or e["loc"][-1] in names]


def _calls() -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    for name, call in CALLS.items():
        for request in call["requests"]:
            yield name, call, request


def _checks_version(function: Any, seen: set[Any] | None = None) -> bool:
    """处理函数（或它调用的接口层函数）里核对了 If-Match。"""
    seen = set() if seen is None else seen
    function = inspect.unwrap(function)
    if function in seen or not inspect.isfunction(function):
        return False
    seen.add(function)
    named = [function.__globals__.get(name) for name in function.__code__.co_names]
    return require_if_match in [f for f in named if inspect.isfunction(f)] or any(
        _checks_version(f, seen)
        for f in named
        if inspect.isfunction(f) and f.__module__.startswith("coreman.api.")
    )


def _app() -> FastAPI:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL="postgresql+asyncpg://u@db.example.com/coreman",
        PUBLIC_BASE_URL="http://testserver",
        MASTER_KEY=base64.b64encode(b"k" * 32).decode(),
        SESSION_SECRET="s" * 32,
        # 前端打包时原样带上的静态文件。
        WEB_DIST_DIR=str(ROOT / "web/public"),
        COREMAN_ENV="prod",
    )
    app = create_app(settings)
    # 不启动应用：只看路由和参数解析，不连库。
    app.state.settings = settings
    return app


@pytest.fixture(scope="module")
def contract_app() -> FastAPI:
    return _app()


@pytest.fixture
async def contract(contract_app: FastAPI) -> AsyncIterator[Contract]:
    c = Contract(contract_app)
    async with c.client:
        yield c


async def test_every_request_is_understood_by_its_route(contract: Contract) -> None:
    problems: list[str] = []
    ignored: dict[str, set[str]] = {}
    for name, _, request in _calls():
        errors = await contract.send(request)
        if not contract.received:
            problems.append(f"{name}：{request['method']} {request['path']} 没有接口接受 {errors}")
            continue
        context, values = contract.received[0]
        if re.sub(r"\{[^}]*\}", "{}", context.path) != request["route"]:
            problems.append(f"{name}：{request['route']} 落到了 {context.path}")
        sent = {key for key, _ in parse_qsl(request.get("query", ""), keep_blank_values=True)}
        if unknown := sent - _params(context.dependant, "query"):
            problems.append(f"{name}：接口不认识查询参数 {sorted(unknown)}")
        if unknown := set(request.get("form", {})) - _params(context.dependant, "body"):
            problems.append(f"{name}：接口不认识表单字段 {sorted(unknown)}")
        if isinstance(request.get("body"), dict | list) and (
            extra := _ignored_body(context.dependant, values, request["body"])
        ):
            ignored.setdefault(f"{request['method']} {context.path}", set()).update(extra)
    assert problems == []
    assert ignored == IGNORED


async def test_fields_the_web_may_omit_are_not_required(contract: Contract) -> None:
    problems = []
    for name, call, request in _calls():
        paths = call.get("optional", [])
        errors = await contract.send(_varied(request, paths, lambda place, key: place.pop(key)))
        problems += [(name, error) for error in _about(errors, paths)]
    assert problems == []


async def test_fields_the_web_may_clear_accept_null(contract: Contract) -> None:
    problems = []
    for name, call, request in _calls():
        for path in call.get("nullable", []):

            def clear(place: Any, key: Any) -> None:
                place[key] = None

            errors = await contract.send(_varied(request, [path], clear))
            if _about(errors, [path]) and (name, path) not in NEVER_NULL:
                problems.append((name, path, errors))
    assert problems == []


async def test_every_fixed_value_the_web_declares_is_accepted(contract: Contract) -> None:
    problems = []
    for name, call, request in _calls():
        for path, choices in call.get("values", {}).items():
            for choice in choices:

                def choose(place: Any, key: Any, choice: Any = choice) -> None:
                    place[key] = choice

                errors = await contract.send(_varied(request, [path], choose))
                problems += [(name, path, choice, error) for error in _about(errors, [path])]
    assert problems == []


async def test_requests_carry_a_version_exactly_where_it_is_checked(contract: Contract) -> None:
    wrong = []
    for name, _, request in _calls():
        await contract.send(request)
        context, _ = contract.received[0]
        header = request.get("if_match")
        if _checks_version(context.endpoint) != (header is not None):
            wrong.append((name, request["method"], context.path, header))
        if header is not None:
            sent = Request({"type": "http", "headers": [(b"if-match", header.encode())]})
            require_if_match(sent, SAMPLE_VERSION)
    assert wrong == []


async def test_documents_the_web_links_to_are_served() -> None:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for address in PAGES["documents"]:
            path, _, anchor = address.partition("#")
            response = await client.get(path)
            assert response.status_code == 200, address
            # 不认识的地址会回退成管理台首页，照样是 200。
            is_page = response.headers["content-type"].startswith("text/html")
            assert is_page == path.startswith("/docs/"), address
            assert not anchor or f'id="{anchor}"' in response.text, address
