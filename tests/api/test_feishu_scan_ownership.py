"""飞书扫码会话只归发起人：别人再扫，既拿不到他扫好的应用，也不会顶掉他正在扫的二维码。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import BotMember
from coreman.core.feishu_apps import registration
from tests.api.conftest import login_as, login_existing
from tests.api.test_feishu_app_management import _setup
from tests.api.test_feishu_app_registrations import _due, _fake, _member

URL = "/api/admin/feishu-app-registrations"


async def test_someone_elses_scan_leaves_mine_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch)

    async def scan(**options: Any) -> dict[str, Any]:
        response = await client.post(URL, json={"purpose": "create", **options})
        assert response.status_code == 201, response.text
        data: dict[str, Any] = response.json()["data"]
        return data

    first = await _member(client, db_session, "first")
    ready = await scan()
    fake.results.append(registration.Poll("succeeded", "cli_first", "secret", ""))
    await _due(db_session, ready["id"])
    assert (await client.get(f"{URL}/{ready['id']}")).json()["data"]["status"] == "succeeded"
    waiting = await scan(reuse=False)

    # 换成同团队的同事：连自己团队的人也不能共用。
    await login_as(client, db_session, team_id=first.team_id, login_name="second")
    theirs = await scan()
    assert theirs["id"] not in (ready["id"], waiting["id"])
    assert (theirs["reused"], theirs["status"]) == (False, "pending")
    assert "cli_first" not in str(theirs)

    await login_existing(client, db_session, first)
    assert (await client.get(f"{URL}/{waiting['id']}")).json()["data"]["status"] == "pending"
    mine = await scan()
    assert (mine["id"], mine["reused"], mine["app_id"]) == (ready["id"], True, "cli_first")


async def test_topping_up_scopes_is_for_whoever_manages_the_bot(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch)
    _, owner, bot = await _setup(client, db_session, monkeypatch)
    body = {"purpose": "update", "bot_id": str(bot.id)}

    started = await client.post(URL, json=body)
    assert started.status_code == 201, started.text
    owners = f"{URL}/{started.json()['data']['id']}"

    # 岗位再高、同一个团队，也不能替别人的员工重新授权；飞书那边一张二维码都不多要。
    for role in ("member", "team_lead", "ai_committee", "platform_admin"):
        await login_as(client, db_session, role=role, team_id=owner.team_id)
        assert (await client.post(URL, json=body)).status_code == 403, role
    assert len(fake.begins) == 1

    # 协作者可以，而且扫码会话记在他自己名下，不顶掉创建者正在扫的那张。
    colleague = await login_as(client, db_session, login_name="colleague")
    db_session.add(BotMember(bot_id=bot.id, user_id=colleague.id))
    await db_session.commit()
    started = await client.post(URL, json=body)
    assert started.status_code == 201, started.text
    theirs = f"{URL}/{started.json()['data']['id']}"
    assert (await client.get(theirs)).json()["data"]["status"] == "pending"
    assert (await client.get(owners)).status_code == 404

    await login_existing(client, db_session, owner)
    assert (await client.get(owners)).json()["data"]["status"] == "pending"
    assert (await client.get(theirs)).status_code == 404
