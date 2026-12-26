"""个人令牌什么时候失效、每人能留几枚：过期、所有人停用后一律 401；上限只数还有效的。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.api_tasks import tokens
from coreman.core.db.models import ApiTask, PersonalAccessToken, User
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.test_api_task_clients_api import _setup


async def _token(session, user, bot) -> tuple[PersonalAccessToken, dict[str, str]]:  # type: ignore[no-untyped-def]
    minted = await tokens.mint(session, user, name="脚本", bot_ids=[bot.id], days=30)
    await session.commit()
    return minted.row, {"Authorization": f"Bearer {minted.plaintext}"}


@pytest.mark.parametrize("change", ["expired", "owner_disabled", "owner_is_bootstrap"])
async def test_token_stops_working(client, db_session, change):
    bot = await _setup(client, db_session)
    client.auth = None
    owner = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    row, auth = await _token(db_session, owner, bot)
    body = {"bot_key": "sales_bot", "prompt": "整理今天的告警"}
    started = await client.post("/api/infra/tasks", json=body, headers=auth)
    assert started.status_code == 202, started.text
    task = f"/api/infra/tasks/{started.json()['data']['id']}"
    assert (await client.get(task, headers=auth)).status_code == 200

    if change == "expired":
        row.expires_at = utcnow() - timedelta(seconds=1)
    elif change == "owner_disabled":
        owner.status = "disabled"
    else:
        owner.source = "bootstrap"
    await db_session.commit()
    # 发起、查以前的结果、取消都不行，只回同一句，不透露是哪种原因。
    for denied in (
        await client.post("/api/infra/tasks", json={**body, "prompt": "另一件"}, headers=auth),
        await client.get(task, headers=auth),
        await client.post(f"{task}/cancel", headers=auth),
    ):
        assert denied.status_code == 401
        assert denied.json()["message"] == "令牌无效、已吊销或已过期"
    assert len(list(await db_session.scalars(select(ApiTask.id)))) == 1


async def test_expired_token_is_listed_as_expired(client, db_session):
    bot = await _setup(client, db_session)
    client.auth = None
    owner = await db_session.scalar(select(User).where(User.login_name == "u-alice"))
    row, _ = await _token(db_session, owner, bot)
    await login_existing(client, db_session, owner)
    (shown,) = (await client.get("/api/me/api-tokens")).json()["data"]
    assert shown["status"] == "active"
    row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    (shown,) = (await client.get("/api/me/api-tokens")).json()["data"]
    assert shown["status"] == "expired" and shown["revoked_at"] is None
    # 本人主动吊销过的，后来到期了也还是「已吊销」。
    row.revoked_at = utcnow()
    await db_session.commit()
    (shown,) = (await client.get("/api/me/api-tokens")).json()["data"]
    assert shown["status"] == "revoked"


async def test_each_member_keeps_at_most_twenty_working_tokens(client, db_session):
    bot = await _setup(client, db_session)
    client.auth = None
    people = {u.login_name: u for u in await db_session.scalars(select(User))}
    owner, other = people["u-alice"], people["u-bob"]
    now = utcnow()

    def stored(user, **kw):  # type: ignore[no-untyped-def]
        return PersonalAccessToken(
            user_id=user.id,
            name="旧脚本",
            token_prefix="cmt_old",
            token_hash=uuid.uuid4().hex,
            bot_ids=[bot.id],
            **{"expires_at": now + timedelta(days=30), **kw},
        )

    db_session.add_all([stored(owner) for _ in range(19)])
    # 吊销的、过期的、别人的都不占他的名额。
    db_session.add_all([stored(owner, revoked_at=now) for _ in range(3)])
    db_session.add_all([stored(owner, expires_at=now - timedelta(days=1)) for _ in range(3)])
    db_session.add_all([stored(other) for _ in range(3)])
    await db_session.commit()
    await login_existing(client, db_session, owner)
    body = {"name": "脚本", "bot_ids": [str(bot.id)], "days": 30}
    twentieth = await client.post("/api/me/api-tokens", json=body)
    assert twentieth.status_code == 201, twentieth.text
    refused = await client.post("/api/me/api-tokens", json=body)
    assert refused.status_code == 409 and "每人最多 20 枚" in refused.json()["message"]
    # 按提示吊销一枚，或有一枚到期，就又能建。
    revoked = await client.delete(f"/api/me/api-tokens/{twentieth.json()['data']['id']}")
    assert revoked.status_code == 200
    again = await client.post("/api/me/api-tokens", json=body)
    assert again.status_code == 201
    assert (await client.post("/api/me/api-tokens", json=body)).status_code == 409
    await db_session.execute(
        update(PersonalAccessToken)
        .where(PersonalAccessToken.id == uuid.UUID(again.json()["data"]["id"]))
        .values(expires_at=now - timedelta(seconds=1))
    )
    await db_session.commit()
    assert (await client.post("/api/me/api-tokens", json=body)).status_code == 201
