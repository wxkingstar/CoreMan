"""部署配置变了之后：换过主密钥，保存应用能把助理的凭证补好；报云产品缺口按部署实际配置记级别。"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import gap_tools, gaps
from coreman.core.assistants.apps import SECRET_AAD, sync_bot_credentials
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json, encrypt_json
from coreman.core.config import CLOUD_PROXY_PRODUCTS, reset_settings_cache
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, PlatformApp, User
from tests.integration.approval_helpers import assistant_turn
from tests.integration.worker_helpers import MASTER

RETIRED = Cipher(b"\x05" * 32, key_id="k1")
CURRENT = Cipher(b"\x06" * 32, key_id="k2")


async def _app(session: AsyncSession, app_id: str) -> PlatformApp:
    app = PlatformApp(
        platform="feishu",
        name=f"个人助理-{app_id}",
        capabilities=["assistant"],
        app_id=app_id,
        secret_enc=CURRENT.encrypt("s3cret", SECRET_AAD),
    )
    session.add(app)
    await session.flush()
    return app


async def _assistant(session: AsyncSession, app: PlatformApp, credentials_enc: str) -> Bot:
    owner = User(login_name=f"u{uuid.uuid4().hex[:8]}", display_name="所有者")
    session.add(owner)
    await session.flush()
    bot = new_assistant_bot(
        owner,
        app,
        relay_server_id=None,
        model="m",
        working_dir="/w",
        credentials_enc=credentials_enc,
    )
    session.add(bot)
    await session.flush()
    return bot


@pytest.mark.parametrize(
    "unreadable",
    [
        # 旧主密钥加密的那份：旧钥撤掉之后谁也解不开。
        RETIRED.encrypt(json.dumps({"app_id": "cli_one", "app_secret": "s3cret"}), CREDENTIALS_AAD),
        "enc:v2:k2:damaged",
        CURRENT.encrypt("not json", CREDENTIALS_AAD),
    ],
    ids=["retired_key", "damaged", "not_json"],
)
async def test_saving_the_app_repairs_an_assistant_whose_credentials_cannot_be_read(
    db_session: AsyncSession, unreadable: str
) -> None:
    app, other_app = await _app(db_session, "cli_one"), await _app(db_session, "cli_two")
    wanted = {"app_id": "cli_one", "app_secret": "s3cret"}
    healthy_enc = encrypt_json(CURRENT, wanted, CREDENTIALS_AAD)
    healthy = await _assistant(db_session, app, healthy_enc)
    broken = await _assistant(db_session, app, unreadable)
    elsewhere = await _assistant(db_session, other_app, unreadable)

    assert await sync_bot_credentials(db_session, CURRENT, app) == 1

    for bot in (healthy, broken, elsewhere):
        await db_session.refresh(bot)
    assert decrypt_json(CURRENT, broken.credentials_enc, CREDENTIALS_AAD) == wanted
    # 读得出来的那位、别的应用下的助理都不动（动了网关会白白重连）。
    assert healthy.credentials_enc == healthy_enc and elsewhere.credentials_enc == unreadable


# 明写成空而不是删掉变量：开发机上的 `.env` 里可能真配着。
NO_CLOUD_ENV = {
    "TOWER_URL": "",
    "TOWER_CALLBACK_SECRET": "",
    "TOWER_SENDER_KEY": "",
    "TOWER_TARGET_KEYS": "{}",
    "ALIYUN_PROXY_ACCESS_KEY_ID": "",
    "ALIYUN_PROXY_ACCESS_KEY_SECRET": "",
    "CLOUD_PROXY_POLICY": "null",
}
CLOUD_ENV = {
    "TOWER_URL": "https://tower.example.com",
    "TOWER_CALLBACK_SECRET": "callback",
    "TOWER_SENDER_KEY": "sender",
    "TOWER_TARGET_KEYS": json.dumps({key: f"key-{key}" for key in CLOUD_PROXY_PRODUCTS}),
    "ALIYUN_PROXY_ACCESS_KEY_ID": "test-id",
    "ALIYUN_PROXY_ACCESS_KEY_SECRET": "test-secret",
}
MSE_POLICY = json.dumps({"mse": {"endpoint": "mse.us-east-1.aliyuncs.com"}})


@pytest.mark.usefixtures("assistant_master", "runtime_settings")
@pytest.mark.parametrize(
    ("env", "product", "rank"),
    [
        ({}, "alidns", 0),
        (CLOUD_ENV, "alidns", 1),
        # 地域服务还要部署里配了接入点才算放行。
        (CLOUD_ENV, "mse", 0),
        ({**CLOUD_ENV, "CLOUD_PROXY_POLICY": MSE_POLICY}, "mse", 1),
    ],
    ids=["not_configured", "configured", "no_endpoint", "endpoint"],
)
async def test_reporting_a_cloud_gap_records_what_the_deployment_allows_now(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
    product: str,
    rank: int,
) -> None:
    """工具不带部署配置，由平台自己读：读错了，缺口登记不上，或一登记就被当成已经开通。"""
    for name, value in {**NO_CLOUD_ENV, **env}.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    bot, _, scope = await assistant_turn(db_session)
    arguments = {"kind": "cloud_product", "key": product, "need": "改一条配置"}
    out = await gap_tools.dispatch(db_session, Cipher(MASTER), scope, "gap_report", arguments)
    await db_session.commit()
    assert out.get("outcome") == "created", out
    assert (out["gap"]["kind"], out["gap"]["key"]) == ("cloud_product", product)
    row = await gaps.get(db_session, bot.id, 1)
    assert (row.status, row.seen_rank) == ("open", rank)
    listed = await gap_tools.dispatch(db_session, Cipher(MASTER), scope, "gap_list", {})
    assert [gap["id"] for gap in listed["gaps"]] == ["G001"]
