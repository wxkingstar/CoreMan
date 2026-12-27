"""平台应用管理：密钥原样带回不丢、审计不落明文、回调地址可用、测试连接与同步记录的权限。"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, ContactSyncRun, PlatformApp
from coreman.core.platforms import wecom
from tests.api.conftest import MASTER_KEY, login_as
from tests.unit.test_callback_crypto import AES_KEY, encrypted_message

PATH = "/api/admin/platform-apps"
SECRETS = ("secret", "callback_token", "callback_aes_key")
WECOM = {
    "platform": "wecom",
    "name": "求助通知",
    "capabilities": ["notify", "callback"],
    "corp_id": "ww-test",
    "app_id": "1000001",
    "secret": "first-app-secret",
    "callback_token": "first-callback-token",
    "callback_aes_key": AES_KEY,
}
FEISHU = {
    "platform": "feishu",
    "name": "飞书登录",
    "capabilities": ["login"],
    "app_id": "cli_example",
    "secret": "feishu-app-secret",
}


async def _create(client: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    created = await client.post(PATH, json=body)
    assert created.status_code == 201, created.text
    data: dict[str, Any] = created.json()["data"]
    return data


async def _stored_secrets(session: AsyncSession) -> dict[str, str | None]:
    """库里三个密文解密后的值。"""
    session.expire_all()
    app = (await session.scalars(select(PlatformApp))).one()
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    stored = {name: getattr(app, f"{name}_enc") for name in SECRETS}
    return {
        name: cipher.decrypt(value, f"platform_apps.{name}_enc") if value else None
        for name, value in stored.items()
    }


def _put_body(shown: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """页面改名、启停时的请求体：把列表里拿到的整份（密钥是脱敏值）带回来。"""
    return {name: shown[name] for name in (*WECOM, "extra", "enabled")} | changes


async def test_masked_secrets_sent_back_keep_the_stored_values(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    await _create(admin_client, WECOM)
    before = {name: WECOM[name] for name in SECRETS}
    assert await _stored_secrets(db_session) == before
    shown = (await admin_client.get(PATH)).json()["data"]["items"][0]
    assert all("••••" in shown[name] for name in SECRETS)

    renamed = await admin_client.put(
        f"{PATH}/{shown['id']}", json=_put_body(shown, name="改名"), headers={"If-Match": '"1"'}
    )
    assert renamed.status_code == 200, renamed.text
    assert await _stored_secrets(db_session) == before
    audit = (
        await db_session.scalars(select(AuditLog).where(AuditLog.action == "platform_app.update"))
    ).one()
    assert audit.diff == {"name": ["求助通知", "改名"]}


async def test_audit_shows_which_secrets_changed_but_never_their_values(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    shown = await _create(admin_client, WECOM)
    rotated = {
        "secret": "second-app-secret",
        "callback_token": "second-callback-token",
        "callback_aes_key": base64.b64encode(bytes(range(32, 64))).decode().rstrip("="),
    }
    updated = await admin_client.put(
        f"{PATH}/{shown['id']}", json=_put_body(shown, **rotated), headers={"If-Match": '"1"'}
    )
    assert updated.status_code == 200, updated.text
    assert await _stored_secrets(db_session) == rotated

    # AI 委员会能看审计、看不到平台应用，所以从审计接口那一侧核对。
    await login_as(admin_client, db_session, role="ai_committee")
    logs = await admin_client.get("/api/admin/audit-logs", params={"per_page": 100})
    diffs = {
        item["action"]: item["diff"]
        for item in logs.json()["data"]["items"]
        if item["action"].startswith("platform_app.")
    }
    assert set(diffs) == {"platform_app.create", "platform_app.update"}
    for diff in diffs.values():
        assert {name: diff[name] for name in SECRETS} == {name: ["***", "***"] for name in SECRETS}
    assert set(diffs["platform_app.update"]) == set(SECRETS)
    for value in [*(WECOM[name] for name in SECRETS), *rotated.values()]:
        assert str(value) not in logs.text and str(value) not in json.dumps(diffs)


async def test_shown_callback_url_answers_the_platform_challenge(
    admin_client: httpx.AsyncClient,
) -> None:
    created = await _create(admin_client, WECOM)
    url = f"http://testserver/api/callbacks/wecom/{created['id']}"
    listed = (await admin_client.get(PATH)).json()["data"]["items"][0]
    fetched = (await admin_client.get(f"{PATH}/{created['id']}")).json()["data"]
    updated = await admin_client.put(
        f"{PATH}/{created['id']}", json=_put_body(created), headers={"If-Match": '"1"'}
    )
    shown = [created, listed, fetched, updated.json()["data"]]
    assert [app["callback_url"] for app in shown] == [url] * 4

    # 管理员把这个地址填到企业微信后台时，对方会立刻发来一次验证。
    timestamp = str(int(time.time()))
    echostr, _ = encrypted_message(b"challenge")
    parts = sorted((str(WECOM["callback_token"]), timestamp, "nonce", echostr))
    answer = await admin_client.get(
        created["callback_url"],
        params={
            "echostr": echostr,
            "timestamp": timestamp,
            "nonce": "nonce",
            "msg_signature": hashlib.sha1("".join(parts).encode()).hexdigest(),
        },
    )
    assert answer.status_code == 200 and answer.content == b"challenge", answer.text


async def test_callback_url_is_empty_without_a_wecom_callback(
    admin_client: httpx.AsyncClient,
) -> None:
    notify_only = await _create(admin_client, {**WECOM, "capabilities": ["notify"]})
    feishu = await _create(admin_client, {**FEISHU, "capabilities": ["login", "callback"]})
    assert notify_only["callback_url"] is None and feishu["callback_url"] is None


async def test_list_can_be_narrowed_to_one_platform(admin_client: httpx.AsyncClient) -> None:
    ids = {
        "wecom": (await _create(admin_client, WECOM))["id"],
        "feishu": (await _create(admin_client, FEISHU))["id"],
    }
    for platform, app_id in ids.items():
        page = (await admin_client.get(PATH, params={"platform": platform})).json()["data"]
        assert page["total"] == 1 and [app["id"] for app in page["items"]] == [app_id]
    assert (await admin_client.get(PATH)).json()["data"]["total"] == 2


@pytest.mark.parametrize("app_id", [None, ""])
async def test_feishu_app_needs_an_app_id(
    admin_client: httpx.AsyncClient, db_session: AsyncSession, app_id: str | None
) -> None:
    refused = await admin_client.post(PATH, json={**FEISHU, "app_id": app_id})
    assert refused.status_code == 422 and "app_id" in refused.text
    assert await db_session.scalar(select(PlatformApp.id)) is None


@pytest.fixture
def platform_network(monkeypatch: pytest.MonkeyPatch) -> dict[str, Callable[..., httpx.Response]]:
    """替换真实网络那一层：`answer` 决定对方怎么回。测试自己的请求走 ASGI，不受影响。"""
    network: dict[str, Callable[..., httpx.Response]] = {}

    async def handle(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        await request.aread()
        return network["answer"](request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return network


async def test_testing_a_feishu_app_sends_its_app_id_and_secret(
    admin_client: httpx.AsyncClient, platform_network: dict[str, Any]
) -> None:
    app = await _create(admin_client, FEISHU)
    expected = {"app_id": "cli_example", "app_secret": "feishu-app-secret"}

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/open-apis/auth/v3/tenant_access_token/internal"
        if json.loads(request.content) != expected:
            return httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})

    platform_network["answer"] = answer
    result = await admin_client.post(f"{PATH}/{app['id']}/test")
    assert result.status_code == 200
    assert result.json()["data"] == {"ok": True, "message": "access_token 获取成功"}

    # 飞书侧报错时给出错误码，而不是笼统的服务器错误。
    expected["app_secret"] = "rotated-on-feishu-side"
    result = await admin_client.post(f"{PATH}/{app['id']}/test")
    assert result.status_code == 200 and result.json()["data"]["ok"] is False
    assert "10014" in result.json()["data"]["message"]


async def test_testing_a_wecom_app_reports_a_network_failure(
    admin_client: httpx.AsyncClient, platform_network: dict[str, Any]
) -> None:
    wecom.clear_token_cache()
    app = await _create(admin_client, WECOM)
    asked: list[dict[str, str]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={"errcode": 0, "access_token": "t", "expires_in": 7200})

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    platform_network["answer"] = answer
    result = await admin_client.post(f"{PATH}/{app['id']}/test")
    assert result.json()["data"]["ok"] is True
    assert asked == [{"corpid": "ww-test", "corpsecret": "first-app-secret"}]

    # 上一次成功的令牌还在缓存里；测试连接必须真的再连一次，不能拿缓存报成功。
    platform_network["answer"] = unreachable
    result = await admin_client.post(f"{PATH}/{app['id']}/test")
    wecom.clear_token_cache()
    assert result.status_code == 200, result.text
    assert result.json()["data"] == {"ok": False, "message": "连接失败: ConnectError"}


async def test_single_sync_run_is_only_for_the_platform_admin(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    app = PlatformApp(
        platform="wecom", name="同步", capabilities=["contact_sync"], corp_id="ww", secret_enc="x"
    )
    db_session.add(app)
    await db_session.flush()
    run = ContactSyncRun(platform_app_id=app.id, status="failed", error="demo-user 冲突")
    db_session.add(run)
    await db_session.commit()
    path = f"/api/admin/sync-runs/{run.id}"

    assert (await client.get(path)).status_code == 401
    for role in ("member", "team_lead", "ai_committee"):
        await login_as(client, db_session, role=role)
        refused = await client.get(path)
        assert refused.status_code == 403 and "demo-user" not in refused.text, role
    await login_as(client, db_session, role="platform_admin")
    shown = await client.get(path)
    assert shown.status_code == 200 and shown.json()["data"]["error"] == "demo-user 冲突"
