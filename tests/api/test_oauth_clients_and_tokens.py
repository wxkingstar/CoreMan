"""授权服务器的时限与归属：客户端登记上限、元数据文档、确认凭证、授权码、访问与续期令牌。"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
import socket
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import oauth as oauth_routes
from coreman.api.routers.systems_catalog import PUBLIC_PATH
from coreman.core.db.models import OAuthClient, OAuthGrant, User
from coreman.core.oauth import server
from coreman.core.relay.safe_transport import PublicTransport
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.api.test_oauth_server import (
    DOCUMENT_ID,
    REDIRECT,
    authorize,
    authorize_params,
    bearer_client,
    pkce,
    register,
    token,
    tokens,
)

OTHER_REDIRECT = "http://127.0.0.1:53682/other"
MCP_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


class Clock:
    """授权服务器看到的时间；`later` 往后拨，不用真的等。"""

    def __init__(self) -> None:
        self.later = timedelta()

    def now(self) -> datetime:
        return utcnow() + self.later


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(server, "utcnow", fake.now)
    monkeypatch.setattr(oauth_routes, "utcnow", fake.now)
    return fake


async def exchange(
    client: httpx.AsyncClient,
    client_id: str,
    query: dict[str, list[str]],
    verifier: str,
    redirect_uri: str = REDIRECT,
) -> httpx.Response:
    return await token(
        client,
        grant_type="authorization_code",
        code=query["code"][0],
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_verifier=verifier,
    )


async def refresh(client: httpx.AsyncClient, client_id: str, refresh_token: str) -> httpx.Response:
    return await token(
        client, grant_type="refresh_token", refresh_token=refresh_token, client_id=client_id
    )


async def consent_ticket(client: httpx.AsyncClient, client_id: str) -> str:
    page = await client.get(
        "/api/oauth/authorize", params=authorize_params(client_id, challenge=pkce()[1])
    )
    match = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert match is not None, page.text
    return match.group(1)


async def allow(client: httpx.AsyncClient, ticket: str) -> httpx.Response:
    return await client.post("/api/oauth/authorize", data={"ticket": ticket, "decision": "allow"})


def refused(reply: httpx.Response) -> bool:
    return reply.status_code == 400 and reply.json()["error"] == "invalid_grant"


# ---- 访问令牌与续期令牌的时限 ----


async def test_access_token_stops_working_after_an_hour(
    app: Any, client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock
) -> None:
    issued, client_id, _ = await tokens(client, db_session, scope="api mcp")
    assert issued["expires_in"] == 3600
    async with bearer_client(app, issued["access_token"]) as agent:
        clock.later = timedelta(minutes=59)
        assert (await agent.get("/api/admin/auth/me")).status_code == 200
        assert (await agent.post(PUBLIC_PATH, json=MCP_LIST)).status_code == 200
        clock.later = timedelta(minutes=61)
        assert (await agent.get("/api/admin/auth/me")).status_code == 401
        mcp = await agent.post(PUBLIC_PATH, json=MCP_LIST)
        assert mcp.status_code == 401
        assert 'error="invalid_token"' in mcp.headers["WWW-Authenticate"]
    # 过期的只是访问令牌：客户端拿续期令牌换一枚就能接着用。
    renewed = await refresh(client, client_id, issued["refresh_token"])
    assert renewed.status_code == 200, renewed.text
    async with bearer_client(app, renewed.json()["access_token"]) as agent:
        assert (await agent.get("/api/admin/auth/me")).status_code == 200


async def test_refresh_token_expires_after_thirty_idle_days(
    client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock
) -> None:
    issued, client_id, _ = await tokens(client, db_session)

    async def listed() -> int:
        return len((await client.get("/api/me/oauth-grants")).json()["data"])

    clock.later = timedelta(days=29)
    renewed = await refresh(client, client_id, issued["refresh_token"])
    assert renewed.status_code == 200, renewed.text
    # 每用一次重新算 30 天：离第一次授权 58 天、离上次续期 29 天，仍然有效。
    clock.later = timedelta(days=58)
    assert await listed() == 1
    # 从上次续期算起，不是在原来的到期日上再加 30 天。
    clock.later = timedelta(days=59, hours=12)
    assert refused(await refresh(client, client_id, renewed.json()["refresh_token"]))
    assert await listed() == 0


# ---- 授权码、续期令牌只归申请它的客户端 ----


async def test_code_and_refresh_token_only_work_for_the_client_that_got_them(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session)
    mine = await register(client, redirect_uris=[REDIRECT, OTHER_REDIRECT])
    other = await register(client, redirect_uris=[REDIRECT, OTHER_REDIRECT])

    query, verifier = await authorize(client, mine)
    assert refused(await exchange(client, other, query, verifier))
    # 回调换成同一个客户端登记过的另一个也不行：必须与授权时一致。
    query, verifier = await authorize(client, mine)
    assert refused(await exchange(client, mine, query, verifier, OTHER_REDIRECT))

    query, verifier = await authorize(client, mine)
    issued = await exchange(client, mine, query, verifier)
    assert issued.status_code == 200, issued.text
    refresh_token = issued.json()["refresh_token"]
    assert refused(await refresh(client, other, refresh_token))
    # 别的客户端试过一次，不影响原来的客户端继续用。
    assert (await refresh(client, mine, refresh_token)).status_code == 200


# ---- 确认凭证与授权码：一次性、短时、只认这次登录 ----


async def test_authorization_code_expires_after_a_minute(
    client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock
) -> None:
    await login_as(client, db_session)
    client_id = await register(client)
    query, verifier = await authorize(client, client_id)
    clock.later = timedelta(seconds=45)
    assert (await exchange(client, client_id, query, verifier)).status_code == 200

    clock.later = timedelta()
    query, verifier = await authorize(client, client_id)
    clock.later = timedelta(seconds=75)
    assert refused(await exchange(client, client_id, query, verifier))


async def test_consent_page_expires_after_ten_minutes(
    client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock
) -> None:
    await login_as(client, db_session)
    client_id = await register(client)
    ticket = await consent_ticket(client, client_id)
    clock.later = timedelta(minutes=9)
    assert "code=" in (await allow(client, ticket)).headers["location"]

    clock.later = timedelta()
    ticket = await consent_ticket(client, client_id)
    clock.later = timedelta(minutes=11)
    late = await allow(client, ticket)
    assert late.status_code == 400 and "location" not in late.headers
    assert "授权页已失效" in late.text


async def test_consent_page_can_only_be_submitted_once(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session)
    client_id = await register(client)
    # 点过「拒绝」的页面也算用掉：不能退回去再点「允许」。
    for decision, outcome in (("allow", "code="), ("deny", "error=access_denied")):
        ticket = await consent_ticket(client, client_id)
        first = await client.post(
            "/api/oauth/authorize", data={"ticket": ticket, "decision": decision}
        )
        assert outcome in first.headers["location"]
        again = await allow(client, ticket)
        assert again.status_code == 400 and "location" not in again.headers


async def test_consent_page_dies_with_the_login_that_opened_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session)
    client_id = await register(client)
    ticket = await consent_ticket(client, client_id)
    # 同一个人重新登录：旧页面不能再点同意，重新打开的页面可以。
    await login_existing(client, db_session, user)
    stale = await allow(client, ticket)
    assert stale.status_code == 400 and "location" not in stale.headers
    fresh = await allow(client, await consent_ticket(client, client_id))
    assert "code=" in fresh.headers["location"]


# ---- 停用成员与引导账号 ----


async def test_disabled_member_cannot_redeem_a_code_or_refresh(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    issued, client_id, user = await tokens(client, db_session)
    query, verifier = await authorize(client, client_id)
    await db_session.execute(update(User).where(User.id == user.id).values(status="disabled"))
    await db_session.commit()
    assert refused(await exchange(client, client_id, query, verifier))
    assert refused(await refresh(client, client_id, issued["refresh_token"]))
    # 停用期间没有多出一次授权，原来那次的续期令牌也没有换代。
    grants = list(await db_session.scalars(select(OAuthGrant)))
    assert len(grants) == 1 and grants[0].previous_refresh_hash is None


async def test_bootstrap_account_gets_no_token(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    client_id = await register(admin_client)
    query, verifier = await authorize(admin_client, client_id, scope="api")
    assert refused(await exchange(admin_client, client_id, query, verifier))
    assert await db_session.scalar(select(func.count()).select_from(OAuthGrant)) == 0


# ---- 客户端登记 ----


async def test_one_address_registers_at_most_thirty_clients_an_hour(
    app: Any, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    async def attempt(source: httpx.AsyncClient) -> httpx.Response:
        return await source.post("/api/oauth/register", json={"redirect_uris": [REDIRECT]})

    db_session.add_all(
        OAuthClient(
            client_id=f"cmc_{n}",
            client_name="Test Agent",
            redirect_uris=[REDIRECT],
            created_ip="127.0.0.1",
            created_at=utcnow() - timedelta(minutes=50),
        )
        for n in range(29)
    )
    await db_session.commit()
    assert (await attempt(client)).status_code == 201
    limited = await attempt(client)
    assert limited.status_code == 429
    assert limited.json()["error"] == "invalid_client_metadata"
    # 只限这一个地址，别的地址照常注册。
    elsewhere = httpx.ASGITransport(app=app, client=("198.51.100.7", 40000))
    async with httpx.AsyncClient(transport=elsewhere, base_url="http://testserver") as other:
        assert (await attempt(other)).status_code == 201
    await db_session.execute(update(OAuthClient).values(created_at=utcnow() - timedelta(hours=2)))
    await db_session.commit()
    assert (await attempt(client)).status_code == 201


DOCUMENT = {
    "client_id": DOCUMENT_ID,
    "client_name": "Test Agent",
    "redirect_uris": [REDIRECT],
    "token_endpoint_auth_method": "none",
}


def padded(size: int) -> bytes:
    """一份内容有效、正好 `size` 字节的元数据文档。"""
    return json.dumps(DOCUMENT).encode().ljust(size)


def serve_document(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response]
) -> list[httpx.Request]:
    """元数据地址指到一个假的公网站点，返回它收到的请求；取文档、限长、解析都走真实代码。"""
    seen: list[httpx.Request] = []
    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def getaddrinfo(host: Any, port: Any, **kwargs: Any) -> Any:
        if host == "agent.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return await resolve(host, port, **kwargs)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(
        server, "PublicTransport", lambda: PublicTransport(transport=httpx.MockTransport(handle))
    )
    return seen


def compressed(_: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(padded(1024))
    )


@pytest.mark.parametrize(
    "answer",
    [
        # 正好到 16 KB 上限的文档仍然收。
        pytest.param(lambda _: httpx.Response(200, content=padded(16_384)), id="at-limit"),
        pytest.param(compressed, id="gzip"),
    ],
)
async def test_client_is_authorized_from_the_document_it_publishes(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    seen = serve_document(monkeypatch, answer)
    await login_as(client, db_session)
    query, verifier = await authorize(client, DOCUMENT_ID)
    assert (await exchange(client, DOCUMENT_ID, query, verifier)).status_code == 200
    assert [(r.method, r.headers["host"], r.url.path) for r in seen] == [
        ("GET", "agent.example", "/oauth/client.json")
    ]


def moved(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/oauth/client.json":
        return httpx.Response(302, headers={"Location": "/moved.json"}, content=padded(1024))
    return httpx.Response(200, content=padded(1024))


def timed_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda _: httpx.Response(404, content=padded(1024)), id="not-found"),
        pytest.param(moved, id="redirect"),
        pytest.param(lambda _: httpx.Response(200, content=padded(16_385)), id="too-large"),
        pytest.param(lambda _: httpx.Response(200, content=b"<html></html>"), id="not-json"),
        pytest.param(lambda _: httpx.Response(200, content=b'{"a": "\xff"}'), id="not-utf8"),
        pytest.param(timed_out, id="timeout"),
        pytest.param(unreachable, id="unreachable"),
    ],
)
async def test_unusable_metadata_document_stops_the_authorization(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    seen = serve_document(monkeypatch, answer)
    await login_as(client, db_session)
    page = await client.get(
        "/api/oauth/authorize", params=authorize_params(DOCUMENT_ID, challenge=pkce()[1])
    )
    assert page.status_code == 400 and "location" not in page.headers
    assert "取不到客户端的元数据文档" in page.text
    assert len(seen) == 1
    assert await db_session.get(OAuthClient, DOCUMENT_ID) is None


async def test_oversized_metadata_document_is_not_downloaded_to_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(1000):
            sent += 1
            yield b" " * 4096

    serve_document(monkeypatch, lambda _: httpx.Response(200, content=endless()))
    with pytest.raises(server.OAuthError):
        await server.fetch_client_document(DOCUMENT_ID)
    assert sent <= 5
