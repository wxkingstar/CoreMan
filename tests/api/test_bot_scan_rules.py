"""扫码建应用、补齐权限的规则：谁能发起、向飞书申请哪些权限、密钥换了才让网关重连。"""

from __future__ import annotations

import base64
import gzip
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.bus.notify import Listener, asyncpg_dsn, notify
from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, Bot, FeishuAppRegistration, WecomBotProvision
from coreman.core.feishu_apps import manifest, registration, scope_prompt
from tests.api import test_feishu_app_registrations as feishu_scan
from tests.api import test_feishu_app_scope_prompt as scope_card
from tests.api import test_wecom_bot_provisions as wecom_scan
from tests.api.conftest import MASTER_KEY, login_as

CIPHER = Cipher(base64.b64decode(MASTER_KEY))
FEISHU = "/api/admin/feishu-app-registrations"


async def _feishu_bot(client: httpx.AsyncClient, secret: str) -> str:
    credentials = {"app_id": "cli_bound", "app_secret": secret, "encrypt_key": "ek"}
    body = feishu_scan._body(credentials=credentials)
    r = await client.post("/api/admin/bots", json=body)
    assert r.status_code == 201, r.text
    return str(r.json()["data"]["id"])


# ---- 谁能发起 -------------------------------------------------------------------


async def test_a_member_without_a_team_cannot_start_a_feishu_scan(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = feishu_scan._fake(monkeypatch)
    await login_as(client, db_session, role="member")
    r = await client.post(FEISHU, json={"purpose": "create"})
    assert r.status_code == 403, r.text
    # 二维码一出来就可能被扫，飞书里会多出一个没人接管的应用：所以要在问飞书之前拦下。
    assert fake.begins == []
    assert await db_session.scalar(select(func.count(FeishuAppRegistration.id))) == 0

    # 只拦没有团队的普通成员，管理角色没有团队也能建。
    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(FEISHU, json={"purpose": "create"})).status_code == 201


async def test_a_member_without_a_team_cannot_start_a_wecom_scan(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = wecom_scan._fake(monkeypatch)
    await login_as(client, db_session, role="member")
    r = await client.post(wecom_scan.BASE, json={})
    assert r.status_code == 403, r.text
    assert fake.generated == []
    assert await db_session.scalar(select(func.count(WecomBotProvision.id))) == 0

    await login_as(client, db_session, role="ai_committee")
    assert (await client.post(wecom_scan.BASE, json={})).status_code == 201


# ---- 申请哪些权限 ---------------------------------------------------------------


def _requested_scopes(url: str) -> set[str]:
    """飞书确认页要申请的应用身份权限：在链接的 addons 参数里。"""
    packed = parse_qs(urlsplit(url).query)["addons"][0]
    raw = gzip.decompress(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
    return set(json.loads(raw)["scopes"]["tenant"])


async def test_topping_up_from_the_visibility_panel_also_asks_for_visibility_scopes(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def accounts(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "accounts.feishu.cn"
        if parse_qs(request.content.decode())["action"] == ["init"]:
            return httpx.Response(200, json={"supported_auth_methods": ["client_secret"]})
        return httpx.Response(
            200,
            json={
                "device_code": "dc",
                "verification_uri_complete": "https://open.feishu.cn/page/launcher?user_code=AB",
            },
        )

    mock = httpx.MockTransport(accounts)

    async def handle(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return await mock.handle_async_request(request)

    await feishu_scan._member(client, db_session)
    bot_id = await _feishu_bot(client, "s")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)

    async def scopes(**extra: object) -> set[str]:
        r = await client.post(FEISHU, json={"purpose": "update", "bot_id": bot_id, **extra})
        assert r.status_code == 201, r.text
        return _requested_scopes(r.json()["data"]["url"])

    wanted = set(manifest.VISIBILITY_SCOPES)
    plain = await scopes()
    # 这两项能改企业内别的应用，平时补齐不能顺带申请。
    assert plain and not wanted & plain
    assert await scopes(visibility=True) == plain | wanted


# ---- 密钥写回机器人 -------------------------------------------------------------


@pytest.fixture
async def listener(migrated_database: str) -> AsyncIterator[Listener]:
    listener = Listener(asyncpg_dsn(migrated_database), ["config_changed"])
    await listener.start()
    yield listener
    await listener.stop()


async def _changed_bots(listener: Listener, db_session: AsyncSession) -> list[str]:
    """到此刻为止通知过「配置变了」的机器人。

    通知按提交顺序送达：自己再发一条记号，等到它就说明前面的都到齐了，不用靠干等判断「没有」。
    """
    mark = uuid.uuid4().hex
    await notify(db_session, "config_changed", {"mark": mark})
    await db_session.commit()
    seen: list[dict[str, Any]] = []
    for _ in range(10):
        seen += await listener.wait("config_changed", timeout=1.0)
        if {"mark": mark} in seen:
            return [str(item["id"]) for item in seen if item.get("table") == "bots"]
    raise AssertionError("没有收到记号通知")


async def _bot(db_session: AsyncSession, bot_id: str) -> Bot:
    db_session.expire_all()
    bot = await db_session.get(Bot, uuid.UUID(bot_id))
    assert bot is not None
    return bot


async def test_topping_up_reconnects_the_gateway_only_when_the_secret_changed(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    listener: Listener,
) -> None:
    fake = feishu_scan._fake(monkeypatch)
    feishu_scan._decision_service(monkeypatch, False)
    await feishu_scan._member(client, db_session)
    bot_id = await _feishu_bot(client, "old")
    await _changed_bots(listener, db_session)  # 建员工时的通知不算

    async def top_up(secret: str) -> dict[str, Any]:
        r = await client.post(FEISHU, json={"purpose": "update", "bot_id": bot_id})
        started = r.json()["data"]["id"]
        fake.results.append(registration.Poll("succeeded", "cli_bound", secret, "ou"))
        await feishu_scan._due(db_session, started)
        done: dict[str, Any] = (await client.get(f"{FEISHU}/{started}")).json()["data"]
        return done

    assert (await top_up("rotated"))["status"] == "consumed"
    assert await _changed_bots(listener, db_session) == [bot_id]
    bot = await _bot(db_session, bot_id)
    version, stored = bot.version, bot.credentials_enc
    # 只换密钥，管理员另外填的加密密钥要留着。
    credentials = decrypt_json(CIPHER, stored, CREDENTIALS_AAD)
    assert (credentials["app_secret"], credentials["encrypt_key"]) == ("rotated", "ek")

    # 再补一次，飞书给的还是同一个密钥：照样算完成，但不动机器人，网关不断开重连。
    assert (await top_up("rotated"))["status"] == "consumed"
    assert await _changed_bots(listener, db_session) == []
    bot = await _bot(db_session, bot_id)
    assert (bot.version, bot.credentials_enc) == (version, stored)
    diffs = await db_session.scalars(
        select(AuditLog.diff)
        .where(AuditLog.action == "bot.feishu_app_update")
        .order_by(AuditLog.id)
    )
    assert ["credentials" in diff for diff in diffs] == [True, False]


@pytest.mark.parametrize(
    ("secret", "reconnects"), [("rotated-secret", True), ("app-secret", False)]
)
async def test_topping_up_from_a_card_reconnects_the_gateway_only_when_the_secret_changed(
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    listener: Listener,
    secret: str,
    reconnects: bool,
) -> None:
    bot, _, _, fake, row = await scope_card._started(db_session, app, monkeypatch)
    bot_id, version, stored = str(bot.id), bot.version, bot.credentials_enc
    await _changed_bots(listener, db_session)
    fake.results.append(registration.Poll("succeeded", "cli_test", secret, "ou_x"))

    await scope_prompt.sweep(app.state.session_factory, app.state.cipher)
    assert await _changed_bots(listener, db_session) == ([bot_id] if reconnects else [])
    await db_session.refresh(row)
    assert row.status == "consumed"
    bot = await _bot(db_session, bot_id)
    assert ((bot.version, bot.credentials_enc) == (version, stored)) is not reconnects
    assert decrypt_json(app.state.cipher, bot.credentials_enc, CREDENTIALS_AAD)["app_secret"] == (
        secret
    )
