"""飞书、企业微信、OIDC 登录走不通时的去向：回登录页给出对应原因，不建会话，还能马上重试。

平台接口在 HTTP 层用假服务端代替，客户端到回调的整段逻辑照常执行。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from coreman.core.auth import oidc
from coreman.core.db.models import AdminSession, AuditLog, User
from coreman.core.platforms import wecom
from tests.api.test_auth_feishu import seed as seed_feishu
from tests.api.test_auth_feishu import start as start_feishu
from tests.api.test_auth_oidc import CLIENT_ID, ISSUER, KEY, OTHER_KEY, FakeIdP, id_token, jwk
from tests.api.test_auth_oidc import member as oidc_member
from tests.api.test_auth_oidc import start as start_oidc
from tests.api.test_auth_wecom import _seed as seed_wecom
from tests.api.test_login_session import assert_login_cookies, https_client

FEISHU = "https://open.feishu.cn/open-apis"
WECOM = "https://qyapi.weixin.qq.com/cgi-bin"
Failure = Callable[[httpx.Request], httpx.Response]


def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


def answer(status: int, **kwargs: Any) -> Failure:
    return lambda request: httpx.Response(status, **kwargs)


@pytest.fixture
def platform() -> Iterator[respx.MockRouter]:
    """外部平台的假服务端：没登记过的地址一律报错，不会连到真实平台。"""
    wecom.clear_token_cache()
    with respx.mock(assert_all_called=False) as router:
        yield router
    wecom.clear_token_cache()


class FakeFeishu:
    """换身份的三步：应用令牌 → 用 code 换用户令牌 → 取用户信息。"""

    def __init__(self, router: respx.MockRouter) -> None:
        self.failure: Failure | None = None
        self.info: dict[str, Any] = {"user_id": "employee1", "open_id": "ou_1"}
        router.post(f"{FEISHU}/auth/v3/app_access_token/internal").respond(
            json={"code": 0, "app_access_token": "app-token", "expire": 7200}
        )
        router.post(f"{FEISHU}/authen/v1/oidc/access_token").mock(side_effect=self.exchange)
        router.get(f"{FEISHU}/authen/v1/user_info").mock(
            side_effect=lambda request: httpx.Response(200, json={"code": 0, "data": self.info})
        )

    def exchange(self, request: httpx.Request) -> httpx.Response:
        if self.failure is not None:
            return self.failure(request)
        return httpx.Response(200, json={"code": 0, "data": {"access_token": "user-token"}})


async def feishu_scan(client: httpx.AsyncClient, **params: str) -> str:
    """扫一次码（每次都是新的 state），返回浏览器被带去的地址。"""
    state = await start_feishu(client)
    r = await client.get("/api/auth/feishu/callback", params={"state": state, **params})
    assert r.status_code == 302, r.text
    return r.headers["location"]


async def wecom_scan(client: httpx.AsyncClient, state: str | None = None) -> str:
    state = state or await start_wecom(client)
    r = await client.get("/api/auth/wecom/callback", params={"code": "code-1", "state": state})
    assert r.status_code == 302, r.text
    return r.headers["location"]


async def start_wecom(client: httpx.AsyncClient) -> str:
    r = await client.get("/api/auth/wecom/start", params={"mode": "qr", "redirect": "/bots"})
    return parse_qs(urlsplit(r.headers["location"]).query)["state"][0]


def fake_wecom(router: respx.MockRouter, identity: Failure) -> respx.Route:
    router.get(f"{WECOM}/gettoken").respond(
        json={"errcode": 0, "access_token": "corp-token", "expires_in": 7200}
    )
    return router.get(f"{WECOM}/auth/getuserinfo").mock(side_effect=identity)


WECOM_MEMBER = answer(200, json={"errcode": 0, "userid": "zhangsan"})


async def signed_in(client: httpx.AsyncClient, db_session: AsyncSession) -> bool:
    """有没有登录成功：浏览器能不能用，和库里建没建会话，两边必须一致。"""
    usable = (await client.get("/api/admin/auth/me")).status_code == 200
    rows = (await db_session.scalars(select(AdminSession.id))).all()
    assert usable == bool(rows)
    return usable


# ---- 飞书 ----


@pytest.mark.parametrize(
    "failure",
    [answer(200, json={"code": 20003, "message": "code expired"}), answer(502), timeout],
    ids=["code-rejected", "gateway-error", "timeout"],
)
async def test_feishu_api_failure_goes_back_to_login_and_can_be_retried(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    platform: respx.MockRouter,
    failure: Failure,
) -> None:
    await seed_feishu(db_session)
    feishu = FakeFeishu(platform)
    feishu.failure = failure
    assert await feishu_scan(client, code="code-1") == "/login?error=feishu_error"
    assert not await signed_in(client, db_session)
    feishu.failure = None
    # 失败的那次没有用掉 code：平台恢复后同一个 code 还能登录。
    assert await feishu_scan(client, code="code-1") == "/bots"
    assert await signed_in(client, db_session)


@pytest.mark.parametrize("code", ["", "x" * 2049], ids=["missing", "oversized"])
async def test_feishu_callback_without_a_plausible_code_never_calls_the_platform(
    client: httpx.AsyncClient, db_session: AsyncSession, platform: respx.MockRouter, code: str
) -> None:
    """在授权页点了取消，飞书带回来的回调就没有 code。"""
    await seed_feishu(db_session)
    FakeFeishu(platform)
    params = {"code": code} if code else {}
    assert await feishu_scan(client, **params) == "/login?error=feishu_error"
    assert platform.calls.call_count == 0


async def test_feishu_identity_without_user_id_is_not_a_member(
    client: httpx.AsyncClient, db_session: AsyncSession, platform: respx.MockRouter
) -> None:
    await seed_feishu(db_session)
    FakeFeishu(platform).info = {"open_id": "ou_outsider", "name": "访客"}
    assert await feishu_scan(client, code="code-1") == "/login?error=not_member"
    assert not await signed_in(client, db_session)
    assert (await db_session.scalars(select(User.login_name))).all() == ["employee1"]


async def test_feishu_member_of_another_tenant_is_not_a_member(
    client: httpx.AsyncClient, db_session: AsyncSession, platform: respx.MockRouter
) -> None:
    """登录应用限定了企业：别的企业里恰好同名的 user_id 不能登进来。"""
    login_app, _ = await seed_feishu(db_session)
    login_app.corp_id = "tenant-1"
    await db_session.commit()
    feishu = FakeFeishu(platform)
    for foreign in ({"tenant_key": "tenant-2"}, {}):
        feishu.info = {"user_id": "employee1", "open_id": "ou_1", **foreign}
        assert await feishu_scan(client, code="code-1") == "/login?error=not_member"
        assert not await signed_in(client, db_session)
    feishu.info = {"user_id": "employee1", "open_id": "ou_1", "tenant_key": "tenant-1"}
    assert await feishu_scan(client, code="code-1") == "/bots"


async def test_feishu_code_works_only_once(
    client: httpx.AsyncClient, db_session: AsyncSession, platform: respx.MockRouter
) -> None:
    """state 是新的、code 是用过的：不再登录第二次。"""
    await seed_feishu(db_session)
    FakeFeishu(platform)
    assert await feishu_scan(client, code="code-1") == "/bots"
    assert await feishu_scan(client, code="code-1") == "/login?error=code_replayed"
    assert len((await db_session.scalars(select(AdminSession))).all()) == 1
    assert await feishu_scan(client, code="code-2") == "/bots"


async def test_disabled_member_cannot_sign_in_with_feishu(
    client: httpx.AsyncClient, db_session: AsyncSession, platform: respx.MockRouter
) -> None:
    _, user = await seed_feishu(db_session)
    FakeFeishu(platform)
    user.status = "disabled"
    await db_session.commit()
    assert await feishu_scan(client, code="code-1") == "/login?error=user_disabled"
    assert not await signed_in(client, db_session)
    assert (await db_session.scalars(select(AuditLog.action))).all() == []
    # 管理员重新启用后，手里这个 code 仍然能用，不必重新扫码。
    user.status = "active"
    await db_session.commit()
    assert await feishu_scan(client, code="code-1") == "/bots"
    assert await signed_in(client, db_session)


# ---- 企业微信 ----


@pytest.mark.parametrize(
    "failure",
    [answer(200, json={"errcode": 40029, "errmsg": "invalid code"}), answer(502)],
    ids=["code-rejected", "gateway-error"],
)
async def test_wecom_api_failure_goes_back_to_login_and_can_be_retried(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    platform: respx.MockRouter,
    failure: Failure,
) -> None:
    await seed_wecom(db_session)
    identity = fake_wecom(platform, failure)
    assert await wecom_scan(client) == "/login?error=wecom_error"
    assert not await signed_in(client, db_session)
    identity.mock(side_effect=WECOM_MEMBER)
    assert await wecom_scan(client) == "/bots"
    assert await signed_in(client, db_session)


async def test_wecom_login_can_be_switched_off(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, platform: respx.MockRouter
) -> None:
    await seed_wecom(db_session)
    fake_wecom(platform, WECOM_MEMBER)
    not_configured = "/login?error=wecom_not_configured"
    earlier = await start_wecom(client)
    await app.state.settings_store.set("wecom_login_enabled", False)
    providers = (await client.get("/api/auth/providers")).json()["data"]
    assert providers["wecom"] is False
    for mode in ("qr", "oauth"):
        r = await client.get("/api/auth/wecom/start", params={"mode": mode})
        assert r.headers["location"] == not_configured
    assert (await client.post("/api/auth/wecom/qr")).status_code == 404
    # 关之前已经领到的二维码也不能再用来登录。
    assert await wecom_scan(client, earlier) == not_configured
    assert not await signed_in(client, db_session)
    await app.state.settings_store.set("wecom_login_enabled", True)
    assert await wecom_scan(client) == "/bots"


# ---- OIDC ----


@pytest.fixture
def oidc_on(app: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    settings = app.state.settings
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "oidc_client_secret", SecretStr("client-secret"))
    oidc._providers.clear()
    oidc._keys.clear()
    yield
    oidc._providers.clear()
    oidc._keys.clear()


async def oidc_login(client: httpx.AsyncClient, idp: FakeIdP) -> str:
    params = await start_oidc(client)
    idp.token = {"id_token": id_token(params["nonce"])}
    return await oidc_callback(client, code="code-1", state=params["state"])


async def oidc_callback(client: httpx.AsyncClient, **params: str) -> str:
    r = await client.get("/api/auth/oidc/callback", params=params)
    assert r.status_code == 302, r.text
    return r.headers["location"]


@pytest.mark.parametrize(
    "returned",
    [
        {"error": "access_denied"},
        {"error": "access_denied", "code": "code-1"},
        {},
        {"code": "x" * 4097},
    ],
    ids=["cancelled", "error-with-code", "nothing", "oversized-code"],
)
async def test_cancelled_oidc_login_never_exchanges_a_token(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    oidc_on: None,
    platform: respx.MockRouter,
    returned: dict[str, str],
) -> None:
    await oidc_member(db_session)
    idp = FakeIdP(platform)
    params = await start_oidc(client)
    idp.token = {"id_token": id_token(params["nonce"])}
    location = await oidc_callback(client, state=params["state"], **returned)
    assert location == "/login?error=oidc_error"
    assert idp.requests == []
    assert not await signed_in(client, db_session)
    assert await oidc_login(client, idp) == "/bots"


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (answer(401, json={"error": "invalid_client"}), "401"),
        (answer(200, json={"access_token": "x", "token_type": "Bearer"}), "openid"),
        (answer(200, text="<html>maintenance</html>"), ""),
        (timeout, "timed out"),
    ],
    ids=["wrong-secret", "no-id-token", "not-json", "timeout"],
)
async def test_failed_oidc_token_exchange_goes_back_to_login(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    oidc_on: None,
    platform: respx.MockRouter,
    reply: Failure,
    reason: str,
) -> None:
    """浏览器只看到登录失败；日志里要分得清是密钥填错、scope 少了 openid，还是连不上。"""
    await oidc_member(db_session)
    idp = FakeIdP(platform)
    params = await start_oidc(client)
    exchange = platform.post(f"{ISSUER}/oauth/token").mock(side_effect=reply)
    with capture_logs() as logs:
        location = await oidc_callback(client, code="code-1", state=params["state"])
    assert location == "/login?error=oidc_error"
    (failed,) = [line for line in logs if line["event"] == "oidc_login_failed"]
    assert reason in failed["error"]
    assert not await signed_in(client, db_session)
    exchange.mock(side_effect=idp.exchange)
    assert await oidc_login(client, idp) == "/bots"


def signed_by(key: ec.EllipticCurvePrivateKey, kid: str, nonce: str) -> dict[str, str]:
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "sub": "zhangsan",
        "email": "zhangsan@example.test",
        "iat": now,
        "exp": now + 300,
        "nonce": nonce,
    }
    return {"id_token": jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})}


async def test_oidc_login_survives_signing_key_rotation(
    client: httpx.AsyncClient, db_session: AsyncSession, oidc_on: None, platform: respx.MockRouter
) -> None:
    await oidc_member(db_session)
    idp = FakeIdP(platform)
    keys = platform.get(f"{ISSUER}/.well-known/jwks.json").respond(json={"keys": [jwk(KEY, "k1")]})

    async def login_with(key: ec.EllipticCurvePrivateKey, kid: str) -> str:
        params = await start_oidc(client)
        idp.token = signed_by(key, kid, params["nonce"])
        return await oidc_callback(client, code="code-1", state=params["state"])

    assert await login_with(KEY, "k1") == "/bots"
    assert await login_with(KEY, "k1") == "/bots"
    assert keys.call_count == 1  # 公钥有缓存，平时不会每次登录都去取
    keys.respond(json={"keys": [jwk(OTHER_KEY, "k2")]})
    assert await login_with(OTHER_KEY, "k2") == "/bots"
    assert await login_with(OTHER_KEY, "k2") == "/bots"
    assert keys.call_count == 2  # 换了公钥只多取一次，新的也进了缓存


async def test_oidc_token_signed_by_an_unpublished_key_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, oidc_on: None, platform: respx.MockRouter
) -> None:
    """kid 不在公布的公钥里：重新取一次仍没有就拒绝，不拿别的公钥去试。"""
    await oidc_member(db_session)
    idp = FakeIdP(platform)
    keys = platform.get(f"{ISSUER}/.well-known/jwks.json").respond(json={"keys": [jwk(KEY, "k1")]})
    params = await start_oidc(client)
    idp.token = signed_by(KEY, "k9", params["nonce"])
    location = await oidc_callback(client, code="code-1", state=params["state"])
    assert location == "/login?error=oidc_error"
    assert keys.call_count == 2
    assert not await signed_in(client, db_session)


# ---- 三种登录方式登录成功后留下的东西 ----


async def provider_login(
    browser: httpx.AsyncClient, db_session: AsyncSession, router: respx.MockRouter, provider: str
) -> httpx.Response:
    """用指定的登录方式走完一次，返回回调的应答。"""
    if provider == "feishu":
        await seed_feishu(db_session)
        FakeFeishu(router)
        state = await start_feishu(browser)
    elif provider == "wecom":
        await seed_wecom(db_session)
        fake_wecom(router, WECOM_MEMBER)
        state = await start_wecom(browser)
    else:
        await oidc_member(db_session)
        idp = FakeIdP(router)
        params = await start_oidc(browser)
        idp.token = {"id_token": id_token(params["nonce"])}
        state = params["state"]
    response = await browser.get(
        f"/api/auth/{provider}/callback", params={"code": "code-1", "state": state}
    )
    assert response.status_code == 302, response.text
    assert response.headers["location"] == "/bots"
    return response


@pytest.mark.parametrize("provider", ["feishu", "wecom", "oidc"])
async def test_https_provider_login_cookies_are_protected(
    app: Any,
    db_session: AsyncSession,
    oidc_on: None,
    platform: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    async with https_client(app, monkeypatch) as browser:
        response = await provider_login(browser, db_session, platform, provider)
        assert_login_cookies(response, secure=True)
        assert (await browser.get("/api/admin/auth/me")).status_code == 200


@pytest.mark.parametrize("provider", ["feishu", "wecom", "oidc"])
async def test_provider_login_survives_an_invalid_source_address(
    app: Any, db_session: AsyncSession, oidc_on: None, platform: respx.MockRouter, provider: str
) -> None:
    """代理传来的来源地址不是 IP 时，扫码和 OIDC 登录同样照常成功，会话与审计里存空值。"""
    transport = httpx.ASGITransport(app=app, client=("not-an-ip", 1), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as browser:
        await provider_login(browser, db_session, platform, provider)
        assert await signed_in(browser, db_session)
    assert (await db_session.scalars(select(AdminSession.ip))).all() == [None]
    actions = (await db_session.execute(select(AuditLog.action, AuditLog.ip))).all()
    assert (f"auth.{provider}_login", None) in [tuple(row) for row in actions]
