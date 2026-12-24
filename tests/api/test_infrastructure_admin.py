import base64

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.main import create_app
from coreman.core.auth.system_access import token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.config import Settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import ApiClient, AuditLog, BotSystemGrant, BusinessSystem
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_bots import _bot_body


async def test_clients_secret_only_once_and_rotation_invalidates_previous(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    r = await client.post(
        "/api/admin/api-clients", json={"app_key": "test-client", "name": "Test", "scopes": ["org"]}
    )
    assert r.status_code == 201, r.text
    data = r.json()["data"]
    secret = data["secret"]
    assert secret not in (await client.get("/api/admin/api-clients")).text
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    row = await db_session.get(ApiClient, "test-client")
    assert row is not None and cipher.decrypt(row.secret_enc, "api_clients.secret_enc") == secret
    r = await client.post(
        "/api/admin/api-clients/test-client/rotate-secret",
        headers={"If-Match": str(data["version"])},
    )
    assert r.status_code == 200 and r.json()["data"]["secret"] != secret
    await db_session.refresh(row)
    assert cipher.decrypt(row.secret_enc, "api_clients.secret_enc") != secret
    logs = list((await db_session.execute(select(AuditLog))).scalars())
    assert secret not in str([x.diff for x in logs])
    # API 调用方 AI 委员会也能管；JWT 签名密钥只给平台管理员。
    await login_as(client, db_session, role="team_lead")
    assert (await client.get("/api/admin/api-clients")).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get("/api/admin/api-clients")).status_code == 200
    assert (await client.get("/api/admin/api-clients/silent-write-options")).status_code == 200
    assert (await client.get("/api/admin/jwt-keys")).status_code == 403
    assert (await client.post("/api/admin/jwt-keys/rotate")).status_code == 403


async def test_system_grants_whitelist_reclaim_and_optimistic_lock(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    owner = await login_as(client, db_session, role="team_lead")
    bot = (await client.post("/api/admin/bots", json=_bot_body())).json()["data"]
    manager = await login_as(client, db_session, role="ai_committee")
    r = await client.post(
        "/api/admin/systems", json={"key": "erp", "name": "ERP", "allowed_bot_ids": [bot["id"]]}
    )
    assert r.status_code == 201, r.text
    system = r.json()["data"]
    await login_existing(client, db_session, owner)
    r = await client.put(
        f"/api/admin/bots/{bot['id']}/system-grants",
        json={"system_keys": ["erp"]},
        headers={"If-Match": str(bot["version"])},
    )
    assert r.status_code == 200, r.text
    assert (
        await client.put(
            f"/api/admin/bots/{bot['id']}/system-grants",
            json={"system_keys": []},
            headers={"If-Match": str(bot["version"])},
        )
    ).status_code == 409
    await login_existing(client, db_session, manager)
    assert (await client.get(f"/api/admin/bots/{bot['id']}/system-grants")).status_code == 403
    r = await client.put(
        "/api/admin/systems/erp",
        json={"name": "ERP", "allowed_bot_ids": []},
        headers={"If-Match": str(system["version"])},
    )
    assert r.status_code == 200, r.text
    assert not list((await db_session.execute(select(BotSystemGrant))).scalars())
    # 授权变更只记审计日志；弃用的 system_grant_audit 表不再写入。
    logs = {
        row.action: row.diff
        for row in (await db_session.execute(select(AuditLog))).scalars()
        if row.action in ("bot.system_grants", "system.update")
    }
    assert logs["bot.system_grants"] == {"system_keys": [[], ["erp"]]}
    assert logs["system.update"] == {"granted_bot_ids": [[bot["id"]], []]}
    assert await db_session.scalar(text("SELECT count(*) FROM system_grant_audit")) == 0
    await login_existing(client, db_session, owner)
    version = (await client.get(f"/api/admin/bots/{bot['id']}/system-grants")).json()["data"][
        "version"
    ]
    r = await client.put(
        f"/api/admin/bots/{bot['id']}/system-grants",
        json={"system_keys": ["erp"]},
        headers={"If-Match": str(version)},
    )
    assert r.status_code == 403


async def test_new_systems_default_to_empty_allowlist_and_reserve_platform_key(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """新建系统缺省不对任何机器人开放；coreman 与管理 API 令牌的 audience 冲突，不能登记或授予。"""
    owner = await login_as(client, db_session, role="team_lead")
    bot = (await client.post("/api/admin/bots", json=_bot_body())).json()["data"]
    await login_as(client, db_session, role="ai_committee")
    r = await client.post("/api/admin/systems", json={"key": "coreman", "name": "CoreMan"})
    assert r.status_code == 422 and r.json()["errors"][0]["loc"] == ["body", "key"]
    r = await client.post("/api/admin/systems", json={"key": "oa", "name": "OA"})
    assert r.status_code == 201 and r.json()["data"]["allowed_bot_ids"] == []
    r = await client.post(
        "/api/admin/systems", json={"key": "wiki", "name": "Wiki", "allowed_bot_ids": None}
    )
    assert r.status_code == 201 and r.json()["data"]["allowed_bot_ids"] is None
    # 保存规则收紧前落库的保留 key：即使对全部机器人开放也不能授予。
    db_session.add(BusinessSystem(key="coreman", name="Legacy"))
    await db_session.commit()
    await login_existing(client, db_session, owner)
    path = f"/api/admin/bots/{bot['id']}/system-grants"
    headers = {"If-Match": str(bot["version"])}
    for keys in (["oa"], ["coreman"]):
        r = await client.put(path, json={"system_keys": keys}, headers=headers)
        assert r.status_code == 403, keys
    r = await client.put(path, json={"system_keys": ["wiki"]}, headers=headers)
    assert r.status_code == 200, r.text


async def test_bot_token_role_csrf_and_disabled_user(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session, role="platform_admin")
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    key = await active_key(db_session, cipher)
    # sub 是邮箱前缀，不是 login_name：管理 API 按同一口径反查（见 api/bot_auth）。
    subject = await token_subject(db_session, user)
    token = issue_token(
        key,
        cipher,
        issuer="coreman",
        login=subject,
        name=user.display_name,
        audience="coreman",
        ttl=3600,
    )
    wrong_scope = issue_token(
        key,
        cipher,
        issuer="coreman",
        login=subject,
        name=user.display_name,
        audience="erp",
        ttl=3600,
    )
    await db_session.commit()
    client.cookies.clear()
    client.headers.pop("X-CSRF-Token", None)
    client.cookies.set("bot_token", token)
    assert (await client.get("/api/admin/auth/me")).status_code == 200
    assert (
        await client.post("/api/admin/systems", json={"key": "example", "name": "Example"})
    ).status_code == 201
    # 认不下来的令牌不再豁免 CSRF，而是回落到标准校验：这里既没会话也没 CSRF 头，
    # 于是先被 CSRF 挡下（403）。写操作照样进不来，只是拒绝的理由换了一个。
    client.cookies.set("bot_token", wrong_scope)
    assert (
        await client.post("/api/admin/systems", json={"key": "evil", "name": "Evil"})
    ).status_code == 403
    client.cookies.set("bot_token", token)
    user.status = "disabled"
    await db_session.commit()
    assert (await client.get("/api/admin/auth/me")).status_code == 401
    assert (
        await client.post("/api/admin/systems", json={"key": "evil", "name": "Evil"})
    ).status_code == 403
    # JWKS 不需要登录，且只含公钥。
    r = await client.get("/api/.well-known/jwks.json")
    assert r.status_code == 200 and "d" not in r.json()["keys"][0]


async def test_client_names_trim_and_reject_whitespace_on_create_and_update(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="platform_admin")
    for name in (" ", "\t\n", "\u3000"):
        response = await client.post(
            "/api/admin/api-clients", json={"app_key": "blank-name", "name": name}
        )
        assert response.status_code == 422
    response = await client.post(
        "/api/admin/api-clients", json={"app_key": "trim-name", "name": "  测试  "}
    )
    assert response.status_code == 201
    row = response.json()["data"]
    assert row["name"] == "测试"
    response = await client.put(
        "/api/admin/api-clients/trim-name",
        json={"name": "   "},
        headers={"If-Match": str(row["version"])},
    )
    assert response.status_code == 422
    response = await client.put(
        "/api/admin/api-clients/trim-name",
        json={"name": " 更新 "},
        headers={"If-Match": str(row["version"])},
    )
    assert response.status_code == 200
    assert response.json()["data"]["name"] == "更新"


async def test_retired_cron_scope_is_tolerated_on_read_and_dropped_on_save(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    import pytest

    from coreman.api.infra_auth import INFRA_SCOPES, require_scope
    from coreman.core.db.models import ApiClient

    assert "cron" not in INFRA_SCOPES
    with pytest.raises(ValueError):
        require_scope("cron")
    await login_as(client, db_session, role="platform_admin")
    created = await client.post(
        "/api/admin/api-clients", json={"app_key": "old-cron", "name": "旧", "scopes": ["org"]}
    )
    assert created.status_code == 201
    # 模拟上一版本存下的 cron 接口组。
    row = await db_session.get(ApiClient, "old-cron")
    row.scopes = ["cron", "org"]
    await db_session.commit()
    listed = await client.get("/api/admin/api-clients")
    assert listed.status_code == 200, listed.text
    item = next(i for i in listed.json()["data"]["items"] if i["app_key"] == "old-cron")
    assert item["scopes"] == ["org"]
    response = await client.put(
        "/api/admin/api-clients/old-cron",
        json={"name": "旧", "scopes": ["cron", "org"]},
        headers={"If-Match": str(item["version"])},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["scopes"] == ["org"]
    await db_session.refresh(row)
    assert row.scopes == ["org"]
    response = await client.post(
        "/api/admin/api-clients", json={"app_key": "bad", "name": "坏", "scopes": ["unknown"]}
    )
    assert response.status_code == 422


async def test_external_signing_key_is_published_and_listed(
    api_settings: Settings,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    monkeypatch.setenv("BOT_JWT_PRIVATE_KEY", private.decode())
    monkeypatch.setenv("BOT_JWT_KID", "legacy-2024")
    monkeypatch.setenv("BOT_JWT_ISSUER", "legacy-issuer")
    app = create_app(Settings())  # type: ignore[call-arg]
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        keys = (await client.get("/api/.well-known/jwks.json")).json()["keys"]
        external = [k for k in keys if k["kid"] == "legacy-2024"]
        assert len(external) == 1 and "d" not in external[0]
        await login_as(client, db_session, role="platform_admin")
        listed = (await client.get("/api/admin/jwt-keys")).json()["data"]
        assert listed[0]["kid"] == "legacy-2024" and listed[0]["external"] is True
        assert all(k["external"] is False for k in listed[1:])


async def test_proxy_limits_default_bounded_kept_when_omitted_and_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """代理的批量与调用上限：有默认值、只能在平台规定的范围内调，旧客户端不传时沿用库里的值。"""
    await login_as(client, db_session, role="ai_committee")
    r = await client.post("/api/admin/systems", json={"key": "shop", "name": "Shop"})
    assert r.status_code == 201
    data = r.json()["data"]
    assert (
        data["batch_write_max"],
        data["batch_destructive_max"],
        data["proxy_calls_per_turn"],
        data["batch_interval_ms"],
    ) == (1000, 50, 3000, 0)
    for field, value in (
        ("batch_write_max", 50001),
        ("batch_write_max", 0),
        ("batch_destructive_max", 501),
        ("proxy_calls_per_turn", 20001),
        ("batch_interval_ms", -1),
        ("batch_interval_ms", 60001),
    ):
        r = await client.post(
            "/api/admin/systems", json={"key": "bad", "name": "Bad", field: value}
        )
        assert r.status_code == 422, (field, value)
    path = "/api/admin/systems/shop"
    limits = {
        "batch_write_max": 50000,
        "batch_destructive_max": 500,
        "proxy_calls_per_turn": 20000,
        "batch_interval_ms": 250,
    }
    r = await client.put(
        path, json={"name": "Shop", **limits}, headers={"If-Match": str(data["version"])}
    )
    assert r.status_code == 200, r.text
    saved = r.json()["data"]
    assert {key: saved[key] for key in limits} == limits
    # 不认识这几项的旧管理台只传原有字段：沿用库里的值。
    r = await client.put(path, json={"name": "Shop 2"}, headers={"If-Match": str(saved["version"])})
    assert r.status_code == 200 and {key: r.json()["data"][key] for key in limits} == limits
    audit = await db_session.scalar(
        select(AuditLog)
        .where(AuditLog.action == "system.update", AuditLog.target_id == "shop")
        .order_by(AuditLog.id)
        .limit(1)
    )
    assert audit is not None and audit.diff["batch_write_max"] == [1000, 50000]


async def test_own_approval_is_off_by_default_kept_when_omitted_and_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="ai_committee")
    created = await client.post("/api/admin/systems", json={"key": "shop", "name": "Shop"})
    data = created.json()["data"]
    assert data["own_approval"] is False
    path = "/api/admin/systems/shop"
    r = await client.put(
        path,
        json={"name": "Shop", "own_approval": True},
        headers={"If-Match": str(data["version"])},
    )
    assert r.status_code == 200 and r.json()["data"]["own_approval"] is True
    r = await client.put(
        path, json={"name": "Shop 2"}, headers={"If-Match": str(r.json()["data"]["version"])}
    )
    assert r.status_code == 200 and r.json()["data"]["own_approval"] is True
    audits = list(
        await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "system.update", AuditLog.target_id == "shop")
            .order_by(AuditLog.id)
        )
    )
    assert audits[0].diff is not None and audits[0].diff["own_approval"] == [False, True]


async def test_test_write_confirm_is_off_by_default_kept_when_omitted_and_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="ai_committee")
    created = await client.post(
        "/api/admin/systems", json={"key": "auth_test", "name": "Auth", "environment": "test"}
    )
    data = created.json()["data"]
    assert data["test_write_confirm"] is False
    path = "/api/admin/systems/auth_test"
    r = await client.put(
        path,
        json={"name": "Auth", "test_write_confirm": True},
        headers={"If-Match": str(data["version"])},
    )
    assert r.status_code == 200 and r.json()["data"]["test_write_confirm"] is True
    r = await client.put(
        path, json={"name": "Auth 2"}, headers={"If-Match": str(r.json()["data"]["version"])}
    )
    assert r.status_code == 200 and r.json()["data"]["test_write_confirm"] is True
    audit = await db_session.scalar(
        select(AuditLog)
        .where(AuditLog.action == "system.update", AuditLog.target_id == "auth_test")
        .order_by(AuditLog.id)
    )
    assert audit is not None and audit.diff is not None
    assert audit.diff["test_write_confirm"] == [False, True]


async def test_system_grants_if_match_is_checked_against_the_locked_version(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读出机器人之后、核对 If-Match 之前别处改了版本：按锁住后读到的最新版本核对，拒绝覆盖。"""
    from coreman.api.routers import infrastructure_admin

    await login_as(client, db_session, role="team_lead")
    bot = (await client.post("/api/admin/bots", json=_bot_body())).json()["data"]
    db_session.add(BusinessSystem(key="erp", name="ERP", allowed_bot_ids=None))
    await db_session.commit()
    original = infrastructure_admin.load_bot

    async def load_then_bump(session: AsyncSession, bot_id):  # type: ignore[no-untyped-def]
        row = await original(session, bot_id)
        await db_session.execute(
            text("UPDATE bots SET version = version + 1 WHERE id = :id"), {"id": bot_id}
        )
        await db_session.commit()
        return row

    monkeypatch.setattr(infrastructure_admin, "load_bot", load_then_bump)
    r = await client.put(
        f"/api/admin/bots/{bot['id']}/system-grants",
        json={"system_keys": ["erp"]},
        headers={"If-Match": str(bot["version"])},
    )
    assert r.status_code == 409, r.text
    assert not list((await db_session.execute(select(BotSystemGrant))).scalars())


async def test_system_environment_defaults_filters_kept_when_omitted_and_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """环境：新登记默认线上环境；列表可按环境筛选，不带时列全部；旧客户端不传时沿用库里的值。"""
    await login_as(client, db_session, role="ai_committee")
    r = await client.post("/api/admin/systems", json={"key": "shop", "name": "Shop"})
    assert r.status_code == 201 and r.json()["data"]["environment"] == "production"
    r = await client.post(
        "/api/admin/systems", json={"key": "shop_test", "name": "Shop", "environment": "test"}
    )
    assert r.status_code == 201 and r.json()["data"]["environment"] == "test"
    test_row = r.json()["data"]
    r = await client.post(
        "/api/admin/systems", json={"key": "shop_sand", "name": "Shop", "environment": "sand"}
    )
    assert r.status_code == 201 and r.json()["data"]["environment"] == "sand"
    r = await client.post(
        "/api/admin/systems", json={"key": "bad", "name": "Bad", "environment": "staging"}
    )
    assert r.status_code == 422

    async def keys(**params: str) -> list[str]:
        r = await client.get("/api/admin/systems", params=params)
        assert r.status_code == 200, r.text
        return [row["key"] for row in r.json()["data"]["items"]]

    assert await keys() == ["shop", "shop_sand", "shop_test"]
    assert await keys(environment="sand") == ["shop_sand"]
    assert await keys(environment="production") == ["shop"]
    assert await keys(environment="test") == ["shop_test"]
    assert (await client.get("/api/admin/systems", params={"environment": "x"})).status_code == 422

    path = "/api/admin/systems/shop_test"
    r = await client.put(
        path, json={"name": "Shop 2"}, headers={"If-Match": str(test_row["version"])}
    )
    assert r.status_code == 200 and r.json()["data"]["environment"] == "test"
    r = await client.put(
        path,
        json={"name": "Shop 2", "environment": "production"},
        headers={"If-Match": str(r.json()["data"]["version"])},
    )
    assert r.status_code == 200 and r.json()["data"]["environment"] == "production"
    audit = await db_session.scalar(
        select(AuditLog)
        .where(AuditLog.action == "system.update", AuditLog.target_id == "shop_test")
        .order_by(AuditLog.id.desc())
        .limit(1)
    )
    assert audit is not None and audit.diff["environment"] == ["test", "production"]
