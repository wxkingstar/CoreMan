"""接口的「谁能用」：每条接口都登记在 tests/fixtures/route_access.toml，这里逐条真的发请求核对。

新增接口没登记、登记的要求和实际不符，都会变红：先想清楚这条接口给谁用，再改登记表。
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from starlette.routing import BaseRoute, Route

from coreman.api.infra_auth import INFRA_SCOPES
from coreman.core.auth.signatures import sign_request
from coreman.core.config import CLOUD_PROXY_PRODUCTS
from coreman.core.db.models import Setting
from tests.api.route_access_helpers import (
    AGENT_USERS,
    CLIENT_SECRET,
    LET_IN,
    PEOPLE,
    Entry,
    World,
    add_client,
    build_world,
    registry,
    undone,
)

pytestmark = pytest.mark.usefixtures("assistant_master")
ENTRIES = registry()


def _routes(routes: list[BaseRoute]) -> Iterator[Route]:
    """展平路由表，连框架自带的接口文档页也算。"""
    for route in routes:
        nested = getattr(getattr(route, "original_router", None), "routes", None)
        if nested is not None:
            yield from _routes(nested)
        else:
            assert isinstance(route, Route), f"没见过的路由类型：{route!r}"
            yield route


def test_every_route_is_registered(app: FastAPI) -> None:
    actual = Counter()
    for route in _routes(app.routes):
        module = route.endpoint.__module__
        section = module.rsplit(".", 1)[1] if module.startswith("coreman.api.routers.") else "main"
        actual.update((section, f"{method} {route.path}") for method in route.methods or ())
    actual = Counter(key for key in actual if not key[1].startswith("HEAD "))
    listed = Counter((entry.module, entry.route) for entry in ENTRIES)
    missing, gone = sorted(actual - listed), sorted(listed - actual)
    assert not missing, f"接口没有登记谁能用，登记到 route_access.toml：{missing}"
    assert not gone, f"登记表里有已经不存在（或换了文件）的接口：{gone}"


@pytest.fixture
async def world(app: FastAPI, db_session: AsyncSession, tmp_path: Path) -> World:
    # 可选功能全部配上：没配时直接回「未启用」，看不出有没有认人。
    secret = SecretStr("synthetic")
    app.state.settings = app.state.settings.model_copy(
        update={
            "object_storage_root": str(tmp_path / "objects"),
            "tower_url": "https://tower.example.com",
            "tower_sender_key": secret,
            "tower_target_keys": dict.fromkeys(CLOUD_PROXY_PRODUCTS, secret),
            "tower_callback_secret": secret,
            "approval_callback_secret": secret,
            "github_webhook_secret": secret,
            "aliyun_proxy_access_key_id": secret,
            "aliyun_proxy_access_key_secret": secret,
            "feishu_preview_app_id": "cli_preview",
            "feishu_preview_verification_token": secret,
        }
    )
    db_session.add(Setting(key="knowledge.members_can_browse", value=True))
    # 启动时的后台补算先做完，免得算进「被拒的请求改了什么」。
    await asyncio.gather(*app.state.background_tasks)
    return await build_world(app, db_session)


@pytest.fixture(autouse=True)
def offline() -> Iterator[respx.MockRouter]:
    """外部平台一律连不上；被拒的请求本来就不该连。"""
    with respx.mock(assert_all_called=False) as net:
        net.route().mock(side_effect=httpx.ConnectError("offline"))
        yield net


class Caller:
    """以某个身份逐条发请求，记下返回码不对的。"""

    def __init__(
        self, app: FastAPI, client: httpx.AsyncClient, world: World, net: respx.MockRouter
    ) -> None:
        self.app, self.client, self.world, self.net = app, client, world, net
        self.wrong: list[str] = []

    async def _send(self, entry: Entry, headers: dict[str, str]) -> httpx.Response:
        method, path, options = self.world.build(entry)
        headers = options.pop("headers", {}) | headers
        if entry.scope and "X-App-Key" in headers:
            headers = headers | _signature(headers["X-App-Key"], method, path, options)
        try:
            async with asyncio.timeout(30):
                return await self.client.request(method, path, headers=headers, **options)
        except TimeoutError:
            pytest.fail(f"{entry.route} 一直没有返回")
        finally:
            self.client.cookies.clear()  # 登录只看这一次带的请求头

    async def refused(self, entry: Entry, who: str, headers: dict[str, str], *codes: int) -> None:
        response = await self._send(entry, headers)
        said = response.text
        if response.status_code not in codes or entry.refused_text not in said or "CSRF" in said:
            self._note(entry, who, f"应被拒 {codes}", response)

    async def allowed(self, entry: Entry, who: str, headers: dict[str, str]) -> None:
        async with undone(self.app):
            response = await self._send(entry, headers)
        # 看归属的接口回 404 就是当他看不到；只看角色的，占位对象本来就不存在。
        denied = (401, 403, 404) if entry.owned else (401, 403)
        if response.status_code == entry.anonymous and entry.refused_text in response.text:
            self._note(entry, who, "应能用", response)
        elif response.status_code in denied:
            self._note(entry, who, "应能用", response)

    def _note(self, entry: Entry, who: str, want: str, response: httpx.Response) -> None:
        got = f"{response.status_code} {response.text[:120]}"
        self.wrong.append(f"{entry.route} [{' '.join(entry.needs)}] {who} {want}，实际 {got}")


@pytest.fixture
def caller(
    app: FastAPI, client: httpx.AsyncClient, world: World, offline: respx.MockRouter
) -> Caller:
    return Caller(app, client, world, offline)


def _signature(key: str, method: str, path: str, options: dict[str, Any]) -> dict[str, str]:
    params = {**options.get("params", {}), **options.get("json", {})}
    now = str(int(time.time()))
    signature = sign_request(method, path, params, now, key, CLIENT_SECRET)
    return {"X-Timestamp": now, "X-Signature": signature}


@asynccontextmanager
async def _nothing_happens(caller: Caller, engine: AsyncEngine) -> AsyncIterator[None]:
    """里面全是该被拒的请求：库里一行都不能变，也不能往外发东西。"""
    before, sent = await _rows(engine), len(caller.net.calls)
    yield
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)
    after = await _rows(engine)
    changed = sorted(table for table in before if before[table] != after[table])
    assert not changed, f"请求被拒了却改了库里的 {changed}"
    assert len(caller.net.calls) == sent, "请求被拒了却向外部发了请求"


async def _rows(engine: AsyncEngine) -> dict[str, str]:
    """每张表全部内容的摘要。"""
    async with engine.connect() as conn:
        tables = await conn.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        )
        digests = " UNION ALL ".join(
            f"SELECT '{table}', md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), ''))"
            f' FROM "{table}" t'
            for table in tables
        )
        return {table: digest for table, digest in await conn.execute(text(digests))}


async def test_requests_without_a_login_are_refused(
    caller: Caller, world: World, db_engine: AsyncEngine
) -> None:
    # 跨站校验只比对两边是否相等，没登录的人也能过，挡不住未登录。
    nobody = {"Cookie": "coreman_csrf=csrf", "X-CSRF-Token": "csrf"}
    async with _nothing_happens(caller, db_engine):
        for entry in ENTRIES:
            if "public" not in entry.needs:
                await caller.refused(entry, "没登录", nobody, entry.anonymous)
            if not entry.for_people and "public" not in entry.needs:
                # 给机器用的接口不认登录：管理员的也不行。
                await caller.refused(entry, "admin", world.headers["admin"], entry.anonymous)
    for entry in ENTRIES:
        if "public" in entry.needs:
            await caller.allowed(entry, "没登录", nobody)
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)


@pytest.mark.parametrize("who", PEOPLE)
async def test_members_reach_only_what_is_registered(
    caller: Caller, world: World, db_engine: AsyncEngine, who: str
) -> None:
    mine = [entry for entry in ENTRIES if entry.for_people and entry.scope is None]
    async with _nothing_happens(caller, db_engine):
        for entry in mine:
            if who not in entry.let_in:
                await caller.refused(entry, who, world.headers[who], *entry.refusals(who))
    # 反过来：有权的人确实能用，上面被拒才是因为权限，不是请求本身不对。
    # 登录就能用的只拿权限最少的人核对一遍。
    for entry in mine:
        if who in entry.let_in and (entry.needs != ("login",) or who == "outsider"):
            await caller.allowed(entry, who, world.headers[who])
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)


# 不是本人在网页上：管理命令建的会话、授权给本机工具的令牌、机器人令牌 → 各自不满足的要求。
LOGINS = {
    "cli": ("in_person",),
    "oauth": ("in_person", "page"),
    "bot": ("in_person", "page", "not_bot"),
}


@pytest.mark.parametrize("login", LOGINS)
async def test_logins_held_by_agents_are_limited(
    caller: Caller, world: World, db_engine: AsyncEngine, login: str
) -> None:
    async with _nothing_happens(caller, db_engine):
        for entry, who in _agent_calls():
            if set(entry.needs) & set(LOGINS[login]):
                headers = world.headers[f"{login}:{who}"]
                await caller.refused(entry, f"{who} 用 {login}", headers, 403, entry.anonymous)
    # 能用的一侧拿授权令牌、机器人令牌全走一遍，接口悄悄多拦了登录方式也会发现；
    # 命令行会话和授权令牌是同一处判的，只核对登记了限制的。
    for entry, who in _agent_calls():
        limits = set(entry.needs) & set(LOGINS["bot"])
        if not limits & set(LOGINS[login]) and (limits or login != "cli"):
            await caller.allowed(entry, f"{who} 用 {login}", world.headers[f"{login}:{who}"])
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)


def _agent_calls() -> Iterator[tuple[Entry, str]]:
    """每条接口配一个在网页上本来能用的人：再被拒就只能是因为登录方式。"""
    for entry in ENTRIES:
        if not entry.for_people or entry.scope is not None:
            continue
        able = [who for who in AGENT_USERS if who in entry.let_in]
        if able:
            yield entry, able[0]


@pytest.mark.parametrize("who", PEOPLE)
async def test_lists_show_only_what_is_registered(caller: Caller, world: World, who: str) -> None:
    for entry in ENTRIES:
        if not entry.lists:
            continue
        response = await caller._send(entry, world.headers[who])
        assert response.status_code == 200, f"{entry.route} {response.text[:120]}"
        for name, need in entry.lists.items():
            seen, wanted = world.objects[name] in response.text, who in LET_IN[need]
            if seen != wanted:
                caller.wrong.append(
                    f"{entry.route} {who} {'看到了不该看的' if seen else '看不到'} {name}"
                )
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)


# 不是登录的几种令牌，值就是登记表里的要求名。
MACHINE_LOGINS = ("node", "relay", "token", "mcp")


async def test_machine_credentials_open_only_their_own_routes(
    caller: Caller, world: World, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    for scope in INFRA_SCOPES:
        await add_client(caller.app, db_session, f"only-{scope}", [scope])
        await add_client(caller.app, db_session, f"not-{scope}", sorted(INFRA_SCOPES - {scope}))
    await db_session.commit()
    machines = [entry for entry in ENTRIES if set(entry.needs) & set(MACHINE_LOGINS)]
    signed = [entry for entry in ENTRIES if entry.scope]
    async with _nothing_happens(caller, db_engine):
        for entry in ENTRIES:
            # 给人用的接口：节点、实例的令牌和个人令牌在同一处被拦，核对一种就够；
            # 查业务系统的令牌认得出是谁，另走一处。
            for kind in ("token", "mcp") if entry.for_people else MACHINE_LOGINS:
                needs = " ".join(entry.needs).replace("|", " ").split()
                if kind not in needs and "public" not in needs:
                    codes = (401, 403, entry.anonymous)
                    await caller.refused(entry, kind, world.headers[kind], *codes)
        for entry in signed:
            admin = world.headers["admin"]
            client = {"X-App-Key": f"not-{entry.scope}"}
            await caller.refused(entry, f"没开 {entry.scope} 的外部系统", admin | client, 403)
    for entry in machines:
        for kind in MACHINE_LOGINS:
            if kind in " ".join(entry.needs).replace("|", " ").split():
                await caller.allowed(entry, kind, world.headers[kind])
    for entry in signed:
        client = {"X-App-Key": f"only-{entry.scope}"}
        if entry.for_people:
            for who in PEOPLE:
                check = caller.allowed if who in entry.let_in else caller.refused
                codes = () if who in entry.let_in else entry.refusals(who)
                await check(entry, who, world.headers[who] | client, *codes)
        else:
            await caller.allowed(entry, f"开了 {entry.scope} 的外部系统", client)
    assert not caller.wrong, "与登记表不一致：\n" + "\n".join(caller.wrong)
