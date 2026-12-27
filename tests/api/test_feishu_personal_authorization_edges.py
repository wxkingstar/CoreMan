"""授权的两头：授权链接只认飞书自己的 https 地址；撤销时应用凭据读不出来，本地令牌照样清掉。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.db.models import FeishuPersonalGrant, OutboxItem
from coreman.core.feishu_personal import permissions, revocation
from coreman.runtime.worker.chat.personal import intercept
from tests.api.conftest import login_existing
from tests.api.test_feishu_personal import URL, grant, headers, rpc, setup, value
from tests.api.test_feishu_personal_worker import intake_for
from tests.integration.worker_helpers import build_ctx

DEVICE = "https://accounts.feishu.cn/oauth/v1/device_authorization"
MINE = "/api/me/feishu-authorizations"


async def _authorize(client, app, db_session, monkeypatch, answer):
    """本人在私聊里用到飞书、平台去要授权链接；返回工具结果与授权行。"""

    async def scopes(*_, **__):
        return ["docx:document", "offline_access"]

    monkeypatch.setattr(permissions, "app_user_scopes", scopes)
    bot, user, task = await setup(db_session, app)
    auth = await headers(app, task, user)
    with respx.mock as mock:
        mock.post(DEVICE).mock(return_value=httpx.Response(200, json=answer))
        out = value(await client.post(URL, headers=auth, json=rpc("feishu_authorize")))
    row = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    return out, row


@pytest.mark.parametrize(
    "answer",
    [
        {"verification_uri_complete": "http://accounts.feishu.cn/verify"},
        {"verification_uri_complete": "https://accounts.example.com/verify"},
        {"verification_uri_complete": "https://accounts.feishu.cn.example.com/verify"},
        {"verification_uri_complete": "https://someone@accounts.feishu.cn/verify"},
        {"verification_uri_complete": "https://accounts.feishu.cn/verify", "device_code": ""},
        {},
    ],
)
async def test_only_feishus_own_link_becomes_an_authorization_card(
    client, app, db_session, monkeypatch, answer
):
    out, row = await _authorize(
        client, app, db_session, monkeypatch, {"device_code": "device", "expires_in": 600, **answer}
    )
    assert out["status"] == "app_permission_missing" and "联系机器人管理员" in out["hint"]
    # 没有卡片发出去，也没有留下等人确认的授权。
    assert not (await db_session.scalars(select(OutboxItem))).all()
    assert row.status != "pending" and row.pending_enc is None


@pytest.mark.parametrize("host", ["accounts.feishu.cn", "open.feishu.cn"])
@pytest.mark.parametrize(("given", "kept"), [(99999, 1800), (600, 600)])
async def test_a_link_lives_at_most_half_an_hour(
    client, app, db_session, monkeypatch, host, given, kept
):
    before = datetime.now(UTC)
    out, row = await _authorize(
        client,
        app,
        db_session,
        monkeypatch,
        {
            "device_code": "device",
            "verification_uri_complete": f"https://{host}/verify",
            "expires_in": given,
        },
    )
    after = datetime.now(UTC)
    assert out["status"] == "authorization_sent" and row.status == "pending"
    lifetime = timedelta(seconds=kept)
    assert before + lifetime <= row.pending_expires_at <= after + lifetime
    # 卡片上的按钮就是飞书给的那个链接。
    card = (await db_session.scalars(select(OutboxItem))).one().payload["card"]
    assert f"https://{host}/verify" in unquote(json.dumps(card))


def _without_secret(app, bot, row):
    bot.credentials_enc = app.state.cipher.encrypt(
        json.dumps({"app_id": "cli_test"}), CREDENTIALS_AAD
    )


def _unreadable_credentials(app, bot, row):
    bot.credentials_enc = app.state.cipher.encrypt("{}", "someone-else")


def _another_app(app, bot, row):
    bot.credentials_enc = app.state.cipher.encrypt(
        json.dumps({"app_id": "cli_other", "app_secret": "other-secret"}), CREDENTIALS_AAD
    )


def _unreadable_token(app, bot, row):
    row.token_enc = app.state.cipher.encrypt("{}", "someone-else")


@pytest.mark.parametrize(
    "damage", [_without_secret, _unreadable_credentials, _another_app, _unreadable_token]
)
async def test_revoking_clears_the_token_even_when_feishu_cannot_be_told(
    client, app, db_session, damage
):
    bot, user, _ = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    damage(app, bot, row)
    await db_session.commit()
    await login_existing(client, db_session, user)
    with respx.mock(assert_all_called=False) as mock:
        told = mock.post(revocation.REVOKE_URL).mock(return_value=httpx.Response(200, json={}))
        response = await client.delete(f"{MINE}/{bot.id}")
    assert response.status_code == 200
    # 飞书那边没撤成，要如实说。
    assert response.json()["data"] == {"ok": True, "remote_revoked": False}
    assert not told.called
    await db_session.refresh(row)
    assert row.status == "revoked" and row.token_enc is None and row.remote_revoked is False


async def test_reconnecting_replaces_a_token_that_can_no_longer_be_read(app, db_session, db_engine):
    bot, user, task = await setup(db_session, app)
    row = await grant(db_session, app, bot, user)
    _unreadable_token(app, bot, row)
    await db_session.commit()
    intake = await intake_for(db_session, bot, task, "连接飞书")
    assert await intercept(db_session, build_ctx(db_engine, task), intake)
    card = (await db_session.scalars(select(OutboxItem))).one().payload["card"]
    # 旧令牌读不出来就撤不了飞书那边的，卡片上要写明没有确认。
    assert "旧授权已停用，飞书端撤销未确认" in json.dumps(card, ensure_ascii=False)
    row = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    assert row.status == "selecting" and row.token_enc is None
