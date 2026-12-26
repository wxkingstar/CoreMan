"""把飞书应用登记成个人助理应用时，正好有人在用同一个应用建普通员工：只能归一边。"""

from __future__ import annotations

import base64

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.platform_account import reserve_feishu_app
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, PlatformApp, User
from coreman.core.db.session import make_session_factory
from tests.api.conftest import MASTER_KEY
from tests.api.test_platform_apps import ASSISTANT_BODY
from tests.integration.queued_behind import commit_once_blocked


@pytest.mark.parametrize("change", ["create", "update"])
async def test_an_app_being_given_to_an_employee_cannot_become_an_assistant_app(
    admin_client: httpx.AsyncClient, db_engine: AsyncEngine, db_session: AsyncSession, change: str
) -> None:
    """两边连同一个应用会抢同一条连接：员工先建成的，登记的一方等到之后被拒绝。"""
    url, plain = "/api/admin/platform-apps", {**ASSISTANT_BODY, "capabilities": ["login"]}
    if change == "create":
        call = admin_client.post(url, json=ASSISTANT_BODY)
    else:
        created = await admin_client.post(url, json=plain)
        assert created.status_code == 201, created.text
        call = admin_client.put(
            f"{url}/{created.json()['data']['id']}",
            json=ASSISTANT_BODY,
            headers={"If-Match": '"1"'},
        )
    creator = User(login_name="creator", display_name="创建人")
    db_session.add(creator)
    await db_session.commit()
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    credentials = {"app_id": ASSISTANT_BODY["app_id"], "app_secret": "x"}

    async with make_session_factory(db_engine)() as ahead:
        await reserve_feishu_app(ahead, cipher, credentials)
        ahead.add(
            Bot(
                bot_key="first",
                platform="feishu",
                name="先提交的",
                created_by=creator.id,
                model="claude-sonnet-5-6",
                working_dir="/data/skills/first",
                credentials_enc=encrypt_json(cipher, credentials, CREDENTIALS_AAD),
            )
        )
        await ahead.flush()
        refused = await commit_once_blocked(db_engine, ahead, call)

    assert refused.status_code == 409, refused.text
    assert "已分配给普通机器人" in refused.json()["message"]
    kept = list(await db_session.scalars(select(PlatformApp.capabilities)))
    assert kept == ([] if change == "create" else [["login"]])
