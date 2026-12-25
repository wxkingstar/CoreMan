import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, ModelCatalog, PlatformApp, Setting
from tests.api.conftest import login_as


async def test_get_put_defaults_and_guard(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    r = await admin_client.get("/api/admin/settings")
    assert (
        r.status_code == 200
        and r.json()["data"]["session_ttl_hours"] == 72
        and r.json()["data"]["bootstrap_admin_enabled"] is True
    )
    assert (await admin_client.put("/api/admin/settings", json={})).status_code == 422
    r = await admin_client.put(
        "/api/admin/settings", json={"session_ttl_hours": 24, "default_effort_level": "high"}
    )
    assert r.status_code == 200 and r.json()["data"]["session_ttl_hours"] == 24
    # 原值重写仍是 200，但不写第二条审计（下面的 scalar_one 会替我们盯着）
    assert (
        await admin_client.put("/api/admin/settings", json={"session_ttl_hours": 24})
    ).status_code == 200
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "settings.update"))
    ).scalar_one()
    assert audit.diff == {
        "session_ttl_hours": [72, 24],
        "default_effort_level": [None, "high"],
    }
    # 没有登录应用时不能关引导登录
    r = await admin_client.put("/api/admin/settings", json={"bootstrap_admin_enabled": False})
    assert r.status_code == 422 and "登录" in r.json()["message"]
    db_session.add(
        PlatformApp(
            platform="wecom",
            name="login",
            capabilities=["login"],
            corp_id="ww",
            secret_enc="enc:v1:x",
        )
    )
    await db_session.commit()
    assert (
        await admin_client.put("/api/admin/settings", json={"bootstrap_admin_enabled": False})
    ).status_code == 200
    assert (
        await admin_client.post(
            "/api/auth/bootstrap", json={"username": "admin", "password": "pass-1234-bootstrap"}
        )
    ).status_code == 403


async def test_defaults_endpoint_for_member_and_settings_forbidden(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="member")
    r = await client.get("/api/admin/settings/defaults")
    assert r.status_code == 200 and set(r.json()["data"]) == {
        "default_model",
        "default_verbosity_level",
        "default_effort_level",
        "wecom_qr_provisioning_enabled",
    }
    assert (await client.get("/api/admin/settings")).status_code == 403
    assert (
        await client.put("/api/admin/settings", json={"session_ttl_hours": 100})
    ).status_code == 403


async def test_auto_switch_mode_defaults_to_observe_and_is_audited(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["auto_switch_mode"] == "observe"
    for bad in (None, "auto", True):
        assert (await admin_client.put(url, json={"auto_switch_mode": bad})).status_code == 422
    r = await admin_client.put(url, json={"auto_switch_mode": "on"})
    assert r.status_code == 200 and r.json()["data"]["auto_switch_mode"] == "on"
    assert (await admin_client.put(url, json={"auto_switch_mode": "off"})).status_code == 200
    diffs = [
        a.diff
        for a in await db_session.scalars(
            select(AuditLog).where(AuditLog.action == "settings.update").order_by(AuditLog.id)
        )
    ]
    assert diffs == [
        {"auto_switch_mode": ["observe", "on"]},
        {"auto_switch_mode": ["on", "off"]},
    ]


async def test_null_only_allowed_for_effort_level(admin_client: httpx.AsyncClient) -> None:
    # null 会被存成「有值且为 None」：引导登录守卫会被绕过
    for key in ("bootstrap_admin_enabled", "session_ttl_hours"):
        assert (await admin_client.put("/api/admin/settings", json={key: None})).status_code == 422
    assert (
        await admin_client.put("/api/admin/settings", json={"default_effort_level": None})
    ).status_code == 200
    r = await admin_client.post(
        "/api/auth/bootstrap", json={"username": "admin", "password": "pass-1234-bootstrap"}
    )
    assert r.status_code == 200


async def _catalog(db_session: AsyncSession, *rows: tuple[str, str, bool, int]) -> None:
    """把迁移种子全部退役，再放入用例自己的目录行（provider, model, is_default, sort_order）。"""
    await db_session.execute(update(ModelCatalog).values(retired=True, is_default=False))
    db_session.add_all(
        ModelCatalog(provider=p, model=m, is_default=d, sort_order=o) for p, m, d, o in rows
    )
    await db_session.commit()


async def test_default_model_is_derived_from_catalog(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """默认模型只在模型目录维护：claude 的默认优先，其次 codex；settings 表遗留行被忽略。"""
    await _catalog(
        db_session,
        ("claude", "acme/claude-a", False, 20),
        ("claude", "acme/claude-b", True, 10),
        ("codex", "codex/x", True, 10),
    )
    # 旧版本写入的 settings 行不再生效
    db_session.add(Setting(key="default_model", value="legacy/model"))
    await db_session.commit()

    async def current() -> object:
        r = await admin_client.get("/api/admin/settings")
        assert r.status_code == 200, r.text
        return r.json()["data"]["default_model"]

    assert await current() == "acme/claude-b"
    # claude 的默认被退役：回落到 claude 未退役行里排序最前的
    await db_session.execute(
        update(ModelCatalog)
        .where(ModelCatalog.model == "acme/claude-b")
        .values(retired=True, is_default=False)
    )
    await db_session.commit()
    assert await current() == "acme/claude-a"
    # claude 全部退役：取 codex 的默认
    await db_session.execute(
        update(ModelCatalog).where(ModelCatalog.provider == "claude").values(retired=True)
    )
    await db_session.commit()
    assert await current() == "codex/x"
    await db_session.execute(update(ModelCatalog).values(retired=True, is_default=False))
    await db_session.commit()
    assert await current() is None


async def test_default_model_is_not_writable(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _catalog(db_session, ("claude", "acme/claude-a", True, 10))
    for body in (
        {"default_model": "acme/claude-a"},
        {"default_model": "nope/none"},
        {"default_model": None},
        {"default_model": "acme/claude-a", "session_ttl_hours": 24},
    ):
        r = await admin_client.put("/api/admin/settings", json=body)
        assert r.status_code == 422, body
    # 连带的合法键也没有写进去，也没有 settings 行与审计
    data = (await admin_client.get("/api/admin/settings")).json()["data"]
    assert data["session_ttl_hours"] == 72 and data["default_model"] == "acme/claude-a"
    assert (
        await db_session.execute(select(Setting).where(Setting.key == "default_model"))
    ).first() is None
    assert (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "settings.update"))
    ).first() is None
    # PUT 的回显同样带派生值
    r = await admin_client.put("/api/admin/settings", json={"session_ttl_hours": 24})
    assert r.status_code == 200 and r.json()["data"]["default_model"] == "acme/claude-a"


async def test_defaults_endpoint_derives_default_model(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _catalog(db_session, ("codex", "codex/only", True, 10))
    await login_as(client, db_session, role="member")
    r = await client.get("/api/admin/settings/defaults")
    assert r.status_code == 200 and r.json()["data"] == {
        "default_model": "codex/only",
        "default_verbosity_level": 4,
        "default_effort_level": None,
        "wecom_qr_provisioning_enabled": True,
    }


async def test_session_state_mirror_defaults_to_off_and_only_accepts_on_or_off(
    admin_client: httpx.AsyncClient,
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["session_state_mirror"] == "off"
    for bad in (None, "observe", True):
        assert (await admin_client.put(url, json={"session_state_mirror": bad})).status_code == 422
    r = await admin_client.put(url, json={"session_state_mirror": "on"})
    assert r.status_code == 200 and r.json()["data"]["session_state_mirror"] == "on"


async def test_workspace_delta_sync_defaults_to_off_and_only_accepts_on_or_off(
    admin_client: httpx.AsyncClient,
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["workspace_delta_sync"] == "off"
    for bad in (None, "observe", True):
        assert (await admin_client.put(url, json={"workspace_delta_sync": bad})).status_code == 422
    r = await admin_client.put(url, json={"workspace_delta_sync": "on"})
    assert r.status_code == 200 and r.json()["data"]["workspace_delta_sync"] == "on"


async def test_workspace_env_carry_defaults_to_off_and_only_accepts_on_or_off(
    admin_client: httpx.AsyncClient,
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["workspace_env_carry"] == "off"
    for bad in (None, "observe", True):
        assert (await admin_client.put(url, json={"workspace_env_carry": bad})).status_code == 422
    r = await admin_client.put(url, json={"workspace_env_carry": "on"})
    assert r.status_code == 200 and r.json()["data"]["workspace_env_carry"] == "on"


async def test_onboarding_completed_at_default_is_null(admin_client: httpx.AsyncClient) -> None:
    data = (await admin_client.get("/api/admin/settings")).json()["data"]
    assert data["onboarding_completed_at"] is None


async def test_cannot_turn_off_the_last_login_method(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    db_session.add(
        PlatformApp(
            platform="feishu",
            name="login",
            capabilities=["login"],
            app_id="cli_x",
            secret_enc="enc:v1:x",
        )
    )
    await db_session.commit()
    # 只剩飞书登录可用：可以关引导登录，但不能再把飞书登录也关掉
    put = admin_client.put
    assert (
        await put("/api/admin/settings", json={"bootstrap_admin_enabled": False})
    ).status_code == 200
    r = await put("/api/admin/settings", json={"feishu_login_enabled": False})
    assert r.status_code == 422 and "登录" in r.json()["message"]
    # 关企业微信登录不受影响（本来就没配）；一起打开引导登录再关飞书也可以
    assert (
        await put("/api/admin/settings", json={"wecom_login_enabled": False})
    ).status_code == 200
    r = await put(
        "/api/admin/settings",
        json={"bootstrap_admin_enabled": True, "feishu_login_enabled": False},
    )
    assert r.status_code == 200 and r.json()["data"]["feishu_login_enabled"] is False


async def test_ai_committee_reads_all_and_writes_all_but_admin_only_keys(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="ai_committee")
    r = await client.get("/api/admin/settings")
    assert r.status_code == 200 and "jwt_issuer" in r.json()["data"]
    ok = await client.put(
        "/api/admin/settings", json={"max_concurrent_tasks": 12, "auto_switch_mode": "on"}
    )
    assert ok.status_code == 200
    assert ok.json()["data"]["max_concurrent_tasks"] == 12
    assert ok.json()["data"]["auto_switch_mode"] == "on"
    for body in (
        {"session_ttl_hours": 100},
        {"jwt_issuer": "other"},
        {"feishu_login_enabled": False},
        {"bootstrap_admin_enabled": False},
        {"prompt_security_policy": "放开"},
        {"max_concurrent_tasks": 5, "wecom_login_enabled": False},
    ):
        refused = await client.put("/api/admin/settings", json=body)
        assert refused.status_code == 403, body
        assert "只有平台管理员能修改" in refused.json()["message"]
    after = (await client.get("/api/admin/settings")).json()["data"]
    assert after["session_ttl_hours"] == 72 and after["max_concurrent_tasks"] == 12


async def test_max_context_tokens_can_be_set_cleared_and_audited(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    before = (await admin_client.get("/api/admin/settings")).json()["data"]
    assert before["max_context_tokens"] is None
    r = await admin_client.put("/api/admin/settings", json={"max_context_tokens": 400000})
    assert r.status_code == 200 and r.json()["data"]["max_context_tokens"] == 400000
    r = await admin_client.put("/api/admin/settings", json={"max_context_tokens": None})
    assert r.status_code == 200 and r.json()["data"]["max_context_tokens"] is None
    for bad in (15999, 2_000_001, "400000", 400000.5):
        assert (
            await admin_client.put("/api/admin/settings", json={"max_context_tokens": bad})
        ).status_code == 422
    audits = (
        await db_session.scalars(
            select(AuditLog).where(AuditLog.action == "settings.update").order_by(AuditLog.id)
        )
    ).all()
    assert [item.diff for item in audits] == [
        {"max_context_tokens": [None, 400000]},
        {"max_context_tokens": [400000, None]},
    ]


async def test_ai_committee_can_write_max_context_tokens(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await login_as(client, db_session, role="ai_committee")
    r = await client.put("/api/admin/settings", json={"max_context_tokens": 320000})
    assert r.status_code == 200 and r.json()["data"]["max_context_tokens"] == 320000
    assert (
        await client.put("/api/admin/settings", json={"max_context_tokens": None})
    ).status_code == 200
