"""管理台「访问测试」真正发出去的请求，以及没法测试时给管理员的说明。"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select

from coreman.core.db.models import BusinessSystem, BusinessTokenIssue, User
from tests.api.conftest import login_as

URL = "/api/admin/systems/test-access"
HOST = "system.example.com"
ADDRESS = "192.0.2.10"


@pytest.fixture
def wire() -> Iterator[respx.MockRouter]:
    """只在套接字这一层接住请求：客户端、连接固定与跳转处理都是真的。"""
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
async def dns(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """目标域名解析到测试地址；返回每次连接要去的端口。其余域名照常解析（数据库连接要用）。"""
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo
    ports: list[int] = []

    async def resolve(host: Any, port: Any, **kwargs: Any) -> Any:
        if host != HOST:
            return await original(host, port, **kwargs)
        ports.append(port)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ADDRESS, port))]

    monkeypatch.setattr(loop, "getaddrinfo", resolve)
    return ports


async def add_system(db_session: Any, **fields: Any) -> None:
    db_session.add(BusinessSystem(key="example", name="Example", **fields))
    await db_session.commit()


async def issued(db_session: Any) -> int:
    return int(await db_session.scalar(select(func.count()).select_from(BusinessTokenIssue)) or 0)


@pytest.mark.parametrize(
    ("base_url", "port"),
    [
        (f"http://{HOST}/", 80),
        (f"https://{HOST}/", 443),
        (f"http://{HOST}:8080/", 8080),
    ],
)
async def test_the_real_client_reports_the_redirect_instead_of_following_it(
    client, db_session, wire, dns, base_url, port
) -> None:
    await login_as(client, db_session, role="platform_admin")
    await add_system(db_session, base_url=base_url)
    seen: list[tuple[str, bool]] = []

    def target(request: httpx.Request) -> httpx.Response:
        # 连的是解析并校验过的地址，不再按域名解析一次。
        assert request.url.host == ADDRESS
        assert request.headers["host"].split(":")[0] == HOST
        signed_in = "bot_token=" in request.headers.get("cookie", "")
        seen.append((request.url.path, signed_in))
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "/home" if signed_in else "/login"})
        return httpx.Response(200, text="page")

    wire.route().mock(side_effect=target)
    r = await client.post(URL, json={"system_key": "example"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    # 跟着跳转走的话两次都是 200，就看不出令牌有没有被认下来。
    assert (data["baseline_status_code"], data["status_code"]) == (302, 302), data
    assert data["success"] is True and data["redirect"] == "/home"
    assert seen == [("/", False), ("/", True)]
    assert dns == [port, port]


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("slow"),
        httpx.ReadTimeout("slow"),
        # 连上了却没给出完整响应，例如 HTTPS 地址填成了 HTTP。
        httpx.RemoteProtocolError("dropped"),
    ],
    ids=["refused", "connect-timeout", "read-timeout", "dropped"],
)
async def test_an_unreachable_target_is_a_failed_test_not_an_error(
    client, db_session, wire, dns, failure
) -> None:
    await login_as(client, db_session, role="platform_admin")
    await add_system(db_session, base_url=f"http://{HOST}/")
    wire.route().mock(side_effect=failure)
    r = await client.post(URL, json={"system_key": "example"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["success"] is False and data["message"] == "目标连接失败或超时"
    assert (data["baseline_status_code"], data["status_code"]) == (0, 0)


async def test_a_target_lost_between_the_two_requests_keeps_the_first_answer(
    client, db_session, wire, dns
) -> None:
    await login_as(client, db_session, role="platform_admin")
    await add_system(db_session, base_url=f"http://{HOST}/")
    wire.route().mock(side_effect=[httpx.Response(401), httpx.ConnectError("refused")])
    data = (await client.post(URL, json={"system_key": "example"})).json()["data"]
    assert data["success"] is False and data["message"] == "目标连接失败或超时"
    assert (data["baseline_status_code"], data["status_code"]) == (401, 0)


@pytest.mark.parametrize(
    ("fields", "status", "message"),
    [
        (None, 404, "业务系统不存在或未启用"),
        ({"base_url": f"http://{HOST}/", "enabled": False}, 404, "业务系统不存在或未启用"),
        ({}, 422, "业务系统尚未配置地址"),
        # 地址里带账号、指向本机：都不发请求。
        ({"base_url": f"http://user:pass@{HOST}/"}, 422, "业务系统地址不允许访问"),
        ({"base_url": "http://localhost:8080/"}, 422, "业务系统地址不允许访问"),
    ],
    ids=["missing", "disabled", "no-address", "address-with-account", "local-address"],
)
async def test_a_system_that_cannot_be_tested_says_why_and_gets_no_token(
    client, db_session, wire, dns, fields, status, message
) -> None:
    await login_as(client, db_session, role="platform_admin")
    if fields is not None:
        await add_system(db_session, **fields)
    called = wire.route().mock(return_value=httpx.Response(200))
    r = await client.post(URL, json={"system_key": "example"})
    assert r.status_code == status and r.json()["message"] == message, r.text
    assert not called.called and await issued(db_session) == 0


async def test_the_bootstrap_account_cannot_run_the_test(
    admin_client, db_session, wire, dns
) -> None:
    await add_system(db_session, base_url=f"http://{HOST}/")
    called = wire.route().mock(return_value=httpx.Response(200))
    r = await admin_client.post(URL, json={"system_key": "example"})
    assert r.status_code == 403 and r.json()["message"] == "请使用已绑定的真实用户测试"
    assert not called.called and await issued(db_session) == 0


async def _no_email(db_session: Any, user: User) -> None:
    user.email = None


async def _same_prefix(db_session: Any, user: User) -> None:
    user.email = "same.name@example.com"
    db_session.add(User(login_name="other", display_name="另一位", email="same.name@example.org"))


@pytest.mark.parametrize(
    ("prepare", "hint"),
    [(_no_email, "未登记邮箱"), (_same_prefix, "邮箱前缀与其他账号重复")],
    ids=["no-email", "same-prefix"],
)
async def test_an_administrator_without_a_unique_identity_is_told_what_to_fix(
    client,
    db_session,
    wire,
    dns,
    prepare: Callable[[Any, User], Any],
    hint: str,
) -> None:
    user = await login_as(client, db_session, role="platform_admin")
    await prepare(db_session, user)
    await add_system(db_session, base_url=f"http://{HOST}/")
    called = wire.route().mock(return_value=httpx.Response(200))
    r = await client.post(URL, json={"system_key": "example"})
    assert r.status_code == 422 and hint in r.json()["message"], r.text
    assert not called.called and await issued(db_session) == 0


async def test_only_the_callers_own_name_is_accepted(client, db_session, wire, dns) -> None:
    await login_as(client, db_session, role="platform_admin", display_name="张三")
    await add_system(db_session, base_url=f"http://{HOST}/")
    called = wire.route().mock(return_value=httpx.Response(401))
    refused = await client.post(URL, json={"system_key": "example", "user_name": "李四"})
    assert refused.status_code == 403
    assert not called.called and await issued(db_session) == 0
    own = await client.post(URL, json={"system_key": "example", "user_name": "张三"})
    assert own.status_code == 200 and called.call_count == 2
