"""登录成功之后留下的东西：cookie 属性、会话里的来源地址、最近登录时间，以及登录限流的恢复。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.security import CSRF_COOKIE, SESSION_COOKIE
from coreman.core.db.models import AdminSession, LoginAttempt, User


async def login(client: httpx.AsyncClient, password: str = "pass-1234-bootstrap") -> httpx.Response:
    return await client.post(
        "/api/auth/bootstrap", json={"username": "admin", "password": password}
    )


def cookie_attributes(response: httpx.Response, name: str) -> set[str]:
    """应答里某个 cookie 的属性（小写），例如 {"httponly", "path=/", …}；没下发或下发两次都算错。"""
    (header,) = [
        value
        for value in response.headers.get_list("set-cookie")
        if value.startswith(f"{name}=") and not value.startswith(f'{name}=""')
    ]
    return {part.strip().lower() for part in header.split(";")[1:]}


def assert_login_cookies(response: httpx.Response, *, secure: bool) -> None:
    session = cookie_attributes(response, SESSION_COOKIE)
    assert {"httponly", "samesite=lax", "path=/"} <= session
    csrf = cookie_attributes(response, CSRF_COOKIE)
    assert {"samesite=lax", "path=/"} <= csrf
    # 前端要读出 CSRF 值放进请求头，带了 HttpOnly 就读不到，所有写操作都会 403。
    assert "httponly" not in csrf
    assert ("secure" in session, "secure" in csrf) == (secure, secure)


def https_client(app: Any, monkeypatch: pytest.MonkeyPatch) -> httpx.AsyncClient:
    """部署地址是 https 时的浏览器。"""
    monkeypatch.setattr(app.state.settings, "public_base_url", "https://testserver")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver")


async def _idle_ten_minutes(db_session: AsyncSession) -> None:
    """隔了一阵没访问，下一次请求会触发续期。"""
    await db_session.execute(
        update(AdminSession).values(last_seen_at=datetime.now(UTC) - timedelta(minutes=10))
    )
    await db_session.commit()


async def test_https_login_and_renewal_cookies_are_protected(
    app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with https_client(app, monkeypatch) as browser:
        response = await login(browser)
        assert response.status_code == 200, response.text
        assert_login_cookies(response, secure=True)
        # 续期会重新下发一遍，属性不能比登录时宽。
        await _idle_ten_minutes(db_session)
        renewed = await browser.get("/api/admin/auth/me")
        assert renewed.status_code == 200, renewed.text
        assert_login_cookies(renewed, secure=True)


async def test_http_login_and_renewal_cookies_are_not_marked_secure(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """内网用 http 部署时带 Secure，浏览器会直接丢掉 cookie：登不进去，或用几分钟就掉线。"""
    assert_login_cookies(await login(client), secure=False)
    await _idle_ten_minutes(db_session)
    assert_login_cookies(await client.get("/api/admin/auth/me"), secure=False)


async def _age_failures(db_session: AsyncSession, seconds: int) -> None:
    """等价于过去了这么多秒：把失败记录的时间往前拨。"""
    await db_session.execute(
        update(LoginAttempt).values(
            attempted_at=LoginAttempt.attempted_at - timedelta(seconds=seconds)
        )
    )
    await db_session.commit()


async def test_login_lockout_lifts_after_one_minute(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    for _ in range(5):
        assert (await login(client, "nope")).status_code == 401
    assert (await login(client)).status_code == 429
    await _age_failures(db_session, 30)
    assert (await login(client)).status_code == 429
    await _age_failures(db_session, 31)
    assert (await login(client)).status_code == 200
    # 旧记录还在库里，只是不再计入：接着输错一次不会马上又被锁。
    assert (await login(client, "nope")).status_code == 401
    assert (await login(client)).status_code == 200


@pytest.mark.parametrize(
    ("source", "stored"),
    [("not-an-ip", None), ("192.0.2.7", "192.0.2.7"), ("2001:db8::7", "2001:db8::7")],
)
async def test_login_records_the_source_address_only_when_valid(
    app: Any, db_session: AsyncSession, source: str, stored: str | None
) -> None:
    """代理传来的来源地址可能根本不是 IP：登录照常成功，会话里存空值。"""
    transport = httpx.ASGITransport(app=app, client=(source, 1), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as browser:
        response = await login(browser)
        assert response.status_code == 200, response.text
        assert (await browser.get("/api/admin/auth/me")).status_code == 200
    row = (await db_session.scalars(select(AdminSession))).one()
    assert (str(row.ip) if row.ip is not None else None) == stored


async def test_every_login_refreshes_last_login_time(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """成员列表里的「最近登录」跟着每次登录走，不只是第一次。"""

    async def shown() -> datetime | None:
        client.headers["X-CSRF-Token"] = client.cookies[CSRF_COOKIE]
        r = await client.get("/api/admin/users")
        assert r.status_code == 200, r.text
        (row,) = [u for u in r.json()["data"]["items"] if u["source"] == "bootstrap"]
        return datetime.fromisoformat(row["last_login_at"]) if row["last_login_at"] else None

    for _ in range(2):
        before = datetime.now(UTC)
        assert (await login(client)).status_code == 200
        value = await shown()
        assert value is not None and before <= value <= datetime.now(UTC)
        await db_session.execute(
            update(User).values(last_login_at=datetime(2020, 1, 1, tzinfo=UTC))
        )
        await db_session.commit()
