"""授权服务器不该放行的几种情况：管理命令的会话、客户端自报内容里的标签、换令牌与吊销的坏请求。"""

from __future__ import annotations

import html
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AdminSession, AuditLog, AuthNonce
from coreman.core.oauth import server
from tests.api.conftest import login_as
from tests.api.my_assistant_helpers import as_cli
from tests.api.test_oauth_server import (
    authorize_params,
    bearer_client,
    pkce,
    register,
    token,
    tokens,
)

AUTHORIZE = "/api/oauth/authorize"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


async def test_management_command_session_cannot_consent_for_the_member(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """授权换到的令牌能用 30 天并续期，只有本人在浏览器里才能点同意。"""
    user = await login_as(client, db_session)
    client_id = await register(client)
    await as_cli(client, db_session, user)
    params = authorize_params(client_id, pkce()[1])
    page = await client.get(AUTHORIZE, params=params)
    assert page.status_code == 302
    assert urlsplit(page.headers["location"]).path == "/login"

    # 确认凭证绑定的就是这次会话，提交也一样不算数。
    cli = (
        await db_session.scalars(select(AdminSession).where(AdminSession.auth_method == "cli"))
    ).one()
    request = await server.check_authorize(db_session, params)
    ticket = await server.start_consent(db_session, request, user, cli.id)
    await db_session.commit()
    r = await client.post(AUTHORIZE, data={"ticket": ticket, "decision": "allow"})
    assert r.status_code == 400
    assert "location" not in r.headers
    codes = await db_session.scalars(select(AuthNonce).where(AuthNonce.kind == server.CODE_KIND))
    assert codes.all() == []
    assert (await db_session.scalars(select(AuditLog.action))).all() == []


# ---- 授权确认页 ----


def assert_isolated(page: httpx.Response) -> None:
    """页面不能被别的站内嵌，不执行脚本，也不留在浏览器缓存里（里面有一次性凭证）。"""
    policy = [part.strip() for part in page.headers["content-security-policy"].split(";")]
    assert "frame-ancestors 'none'" in policy
    assert "default-src 'none'" in policy
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["cache-control"] == "no-store"


async def test_consent_page_shows_self_reported_text_literally(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """注册客户端不用登录，名字里写什么都行：标签必须原样显示成文字，不能变成页面的一部分。"""
    member = '<i data-x="1">张三</i>'
    name = '<b>Agent</b><form action="https://example.com/x">'
    await login_as(client, db_session, display_name=member)
    client_id = await register(client, client_name=name)
    page = await client.get(AUTHORIZE, params=authorize_params(client_id, pkce()[1]))
    assert page.status_code == 200, page.text
    for text in (name, member):
        assert text not in page.text
        assert html.escape(text) in page.text
    assert page.text.count("<form") == 1
    assert_isolated(page)


async def test_consent_page_shows_document_client_id_literally(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    client_id = "https://agent.example/<u>/client.json"

    async def fetch(url: str) -> Any:
        return {
            "client_id": url,
            "client_name": "Test Agent",
            "redirect_uris": ["http://127.0.0.1:53682/callback"],
        }

    monkeypatch.setattr(server, "fetch_client_document", fetch)
    await login_as(client, db_session)
    page = await client.get(AUTHORIZE, params=authorize_params(client_id, pkce()[1]))
    assert page.status_code == 200, page.text
    assert client_id not in page.text
    assert html.escape(client_id) in page.text


async def test_authorize_error_page_is_isolated_too(client: httpx.AsyncClient) -> None:
    page = await client.get(AUTHORIZE, params=authorize_params("cmc_unknown", pkce()[1]))
    assert page.status_code == 400
    assert_isolated(page)


# ---- 换令牌、吊销 ----

Change = Callable[[dict[str, str]], tuple[bytes, dict[str, str]]]


@pytest.mark.parametrize(
    ("change", "status", "error"),
    [
        (
            lambda form: (urlencode(form).encode(), {"Origin": "https://agent.example"}),
            400,
            "invalid_request",
        ),
        (
            lambda form: (
                urlencode([*form.items(), ("client_id", form["client_id"])]).encode(),
                {},
            ),
            400,
            "invalid_request",
        ),
        (
            lambda form: (urlencode(form | {"client_id": "cmc_unknown"}).encode(), {}),
            401,
            "invalid_client",
        ),
        (
            lambda form: (urlencode(form | {"grant_type": "password"}).encode(), {}),
            400,
            "unsupported_grant_type",
        ),
        (lambda form: (b"client_id=\xff\xfe", {}), 401, "invalid_client"),
    ],
    ids=["browser-page", "repeated", "unregistered-client", "grant-type", "not-utf8"],
)
async def test_token_endpoint_refuses_malformed_requests(
    app: Any,
    db_session: AsyncSession,
    client: httpx.AsyncClient,
    change: Change,
    status: int,
    error: str,
) -> None:
    """错误代码是客户端决定下一步的依据：收到 invalid_client 才会自动重新注册。"""
    issued, client_id, _ = await tokens(client, db_session)
    form = {
        "grant_type": "refresh_token",
        "refresh_token": issued["refresh_token"],
        "client_id": client_id,
    }
    body, headers = change(form)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as agent:
        r = await agent.post("/api/oauth/token", content=body, headers=FORM | headers)
    assert (r.status_code, r.json()["error"]) == (status, error)
    assert r.headers["cache-control"] == "no-store"
    # 被拒绝的请求没有用掉续期令牌。
    assert (await token(client, **form)).status_code == 200


async def test_revoke_from_a_browser_page_leaves_the_grant_alone(
    app: Any, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    issued, _, _ = await tokens(client, db_session, scope="api")
    form = {"token": issued["access_token"]}
    r = await client.post(
        "/api/oauth/revoke", data=form, headers={"Origin": "https://agent.example"}
    )
    assert (r.status_code, r.json()["error"]) == (400, "invalid_request")
    async with bearer_client(app, issued["access_token"]) as api:
        assert (await api.get("/api/admin/auth/me")).status_code == 200
        assert (await client.post("/api/oauth/revoke", data=form)).status_code == 200
        assert (await api.get("/api/admin/auth/me")).status_code == 401
