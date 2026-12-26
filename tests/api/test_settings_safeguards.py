"""平台设置的护栏：机器人令牌改不了助理的域名白名单，专属键只有平台管理员能改；配了统一登录才能
关掉其他登录方式；改动会通知其他进程重读。"""

from __future__ import annotations

import base64

import pytest
from pydantic import SecretStr

from coreman.api.routers.settings import ADMIN_ONLY_KEYS
from coreman.core.auth.system_access import PLATFORM_AUDIENCE, token_subject
from coreman.core.auth.tokens import active_key, issue_token
from coreman.core.bus.notify import Listener, asyncpg_dsn, notify
from coreman.core.crypto import Cipher
from tests.api.conftest import MASTER_KEY, login_as

URL = "/api/admin/settings"
DOMAINS = "assistant_web_domains"
LOGIN_OFF = {
    "bootstrap_admin_enabled": False,
    "feishu_login_enabled": False,
    "wecom_login_enabled": False,
}


async def test_a_bot_token_cannot_widen_the_assistants_domains(client, db_session):
    """平台管理员的 AI 员工拿着他的机器人令牌能改别的设置，唯独不能放宽助理能访问的网站。"""
    admin = await login_as(client, db_session, role="platform_admin")
    allowed = await client.put(URL, json={DOMAINS: ["docs.example.com"]})
    assert allowed.status_code == 200 and allowed.json()["data"][DOMAINS] == ["docs.example.com"]
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    token = issue_token(
        await active_key(db_session, cipher),
        cipher,
        issuer="coreman",
        login=await token_subject(db_session, admin),
        name=admin.display_name,
        audience=PLATFORM_AUDIENCE,
        ttl=3600,
    )
    await db_session.commit()
    client.cookies.clear()
    client.cookies.set("bot_token", token)
    # 混在别的设置里一起提交也不行，而且整笔都不生效。
    for body in ({DOMAINS: ["files.example.net"]}, {DOMAINS: [], "max_concurrent_tasks": 7}):
        refused = await client.put(URL, json=body)
        assert refused.status_code == 403 and "域名白名单" in refused.json()["message"], body
    now = (await client.get(URL)).json()["data"]
    assert now[DOMAINS] == ["docs.example.com"] and now["max_concurrent_tasks"] != 7


async def test_every_admin_only_setting_refuses_the_ai_committee(client, db_session):
    wanted = {
        **LOGIN_OFF,
        "session_ttl_hours": 100,
        "jwt_issuer": "other",
        "prompt_security_policy": "放开",
        DOMAINS: ["files.example.net"],
    }
    # 以后加了专属键，这里也要补一个取值。
    assert set(wanted) >= ADMIN_ONLY_KEYS
    await login_as(client, db_session, role="ai_committee")
    before = (await client.get(URL)).json()["data"]
    for key, value in wanted.items():
        assert before[key] != value, key
        refused = await client.put(URL, json={key: value})
        assert refused.status_code == 403 and key in refused.json()["message"], refused.text
    assert (await client.get(URL)).json()["data"] == before


@pytest.mark.parametrize(
    ("oidc", "saved"),
    [
        ({"oidc_client_id": "coreman", "oidc_client_secret": SecretStr("demo-secret")}, True),
        # 只填了一半，登录页上没有统一登录入口：关掉别的就谁都进不来。
        ({"oidc_client_id": "coreman"}, False),
    ],
    ids=["configured", "incomplete"],
)
async def test_other_logins_can_all_be_off_only_with_single_sign_on(
    app, admin_client, api_settings, oidc, saved
):
    app.state.settings = api_settings.model_copy(
        update={"oidc_issuer": "https://sso.example.com", **oidc}
    )
    response = await admin_client.put(URL, json=LOGIN_OFF)
    assert response.status_code == (200 if saved else 422), response.text
    now = (await admin_client.get(URL)).json()["data"]
    assert {key: now[key] for key in LOGIN_OFF} == dict.fromkeys(LOGIN_OFF, not saved)


async def test_a_change_tells_other_processes_to_reload_and_a_rewrite_does_not(
    admin_client, db_session, migrated_database
):
    listener = Listener(asyncpg_dsn(migrated_database), ["config_changed"])
    await listener.start()

    async def reloads() -> list[dict[str, str]]:
        """到此刻为止收到的设置变更：同一通道里的通知按提交顺序到，收到自己发的标记就收齐了。"""
        await notify(db_session, "config_changed", {"table": "marker"})
        await db_session.commit()
        seen: list[dict[str, str]] = []
        for _ in range(10):
            seen += await listener.wait("config_changed", timeout=1.0)
            if any(item["table"] == "marker" for item in seen):
                return [item for item in seen if item["table"] == "settings"]
        raise AssertionError("没有收到标记通知")

    async def save() -> None:
        put = await admin_client.put(URL, json={"max_concurrent_tasks": 7})
        assert put.status_code == 200, put.text

    try:
        await save()
        assert await reloads() == [{"table": "settings", "id": "settings"}]
        # 再存一次同样的值：没有变化，不吵醒别的进程。
        await save()
        assert await reloads() == []
    finally:
        await listener.stop()
