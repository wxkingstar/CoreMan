"""「我的助理」页上和飞书打交道的两处：改授权的消息范围，挑托管范围用的会话清单。

飞书只替换到 HTTP 这一层：授权行的加锁、令牌刷新、限频识别与落库都走真的代码。
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import settings
from coreman.core.db.models import OutboxItem
from coreman.core.feishu_open import webpage
from coreman.core.feishu_personal import permissions, ratelimit
from coreman.core.feishu_personal import service as personal
from coreman.core.feishu_personal.errors import PersonalError
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL, code
from tests.integration import watch_helpers
from tests.integration.test_assistant_message_range import authorizing, grant_row
from tests.integration.watch_helpers import Watched

pytestmark = pytest.mark.usefixtures("assistant_master")
CHATS = f"{URL}/settings/chats"
RANGE = f"{URL}/message-range"
CHAT_LIST = "/im/v1/chats"
TEAM = {"chat_id": "oc_team", "name": "项目群", "chat_mode": "group"}
LI = {"chat_id": "oc_li", "name": "", "chat_mode": "p2p"}


async def signed_in(
    client: httpx.AsyncClient, db_session: AsyncSession, *, expired: bool = False
) -> Watched:
    who = await watch_helpers.assistant(db_session, expired=expired)
    await login_existing(client, db_session, who.owner)
    return who


async def test_changing_the_range_drops_the_old_grant_and_sends_a_new_link(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await signed_in(client, db_session)
    _, revoked = authorizing(monkeypatch, who)
    response = await client.post(RANGE, json={"message_range": "group"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["message_range"] == "group"
    assert data["authorization_url"].startswith("https://accounts.feishu.cn/")
    grant = await grant_row(db_session, who)
    assert (grant.message_range, grant.status, grant.token_enc) == ("group", "pending", None)
    assert permissions.P2P_READ not in grant.requested_scopes
    assert [tokens["access_token"] for tokens in revoked] == [who.token]
    # 页面关掉了也能授权：同一个链接也发到了本人与助理的私聊。
    [sent] = (await db_session.scalars(select(OutboxItem))).all()
    await db_session.refresh(sent)  # 库里是密文，单独读这一条才解开
    assert sent.target == {"chat_id": who.chat_id}
    assert webpage(data["authorization_url"]) in str(sent.payload["card"])


@pytest.mark.parametrize(
    ("raised", "status", "reason"),
    [
        (ratelimit.RateLimited(30), 429, "feishu_busy"),
        (
            permissions.PermissionsError("app_scope_discovery_permission_missing"),
            409,
            "app_scope_discovery_permission_missing",
        ),
    ],
    ids=["busy", "app_permission"],
)
async def test_a_range_change_that_cannot_start_leaves_the_grant_as_it_was(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    status: int,
    reason: str,
) -> None:
    who = await signed_in(client, db_session)
    _, revoked = authorizing(monkeypatch, who)
    before = await watch_helpers.tokens(db_session, who)

    async def refuse(*_: Any, **__: Any) -> list[str]:
        raise raised

    monkeypatch.setattr(permissions, "app_user_scopes", refuse)
    response = await client.post(RANGE, json={"message_range": "group"})
    assert (response.status_code, code(response)) == (status, reason)
    grant = await grant_row(db_session, who)
    assert (grant.message_range, grant.status) == ("all", "connected")
    assert await watch_helpers.tokens(db_session, who) == before
    assert revoked == [] and (await db_session.scalars(select(OutboxItem))).all() == []


async def test_the_owner_picks_from_recent_chats_and_can_search(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await signed_in(client, db_session)
    grant = await grant_row(db_session, who)
    members = "im:chat.members:read"
    grant.scopes = grant.requested_scopes = [*watch_helpers.READ_SCOPES, members]
    # 已经划出去的会话也要列出来，不然没法勾回去。
    await settings.update(db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_team"])
    await db_session.commit()
    api = watch_helpers.install(monkeypatch)
    api.chats = [{"chat_id": who.chat_id, "name": "个人助理", "chat_mode": "p2p"}, TEAM, LI]
    listing = api.http
    searched: list[str] = []

    async def http(method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        path = url.removeprefix(personal.BASE)
        if path == f"{CHAT_LIST}/search":
            searched.append(kwargs["params"]["query"])
            return {"code": 0, "data": {"items": [api.chats[0], TEAM]}}
        if path == f"{CHAT_LIST}/oc_li/members":
            people = [
                {"member_id": who.open_id, "name": "张三"},
                {"member_id": "ou_li", "name": "李四"},
            ]
            return {"code": 0, "data": {"items": people}}
        return await listing(method, url, **kwargs)

    monkeypatch.setattr(personal, "_http", http)
    response = await client.get(CHATS)
    assert response.status_code == 200, response.text
    team = {"chat_id": "oc_team", "name": "项目群", "kind": "group"}
    # 单聊没有名字，用对方的名字；助理自己的私聊不列。
    assert response.json()["data"]["items"] == [
        team,
        {"chat_id": "oc_li", "name": "李四", "kind": "p2p"},
    ]
    assert api.paths() == [CHAT_LIST] and api.hits[0].token == who.token
    response = await client.get(CHATS, params={"query": "项目"})
    assert response.json()["data"]["items"] == [team] and searched == ["项目"]


@pytest.mark.parametrize(
    ("upstream", "status", "reason"),
    [
        (None, 200, None),
        (ratelimit.RateLimited(30), 429, "feishu_busy"),
        (PersonalError("upstream_unavailable"), 502, "feishu_unavailable"),
    ],
    ids=["ok", "busy", "down"],
)
async def test_a_token_refreshed_on_the_way_is_kept_whatever_happens_next(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    upstream: Exception | None,
    status: int,
    reason: str | None,
) -> None:
    """刷新令牌只能用一次：换到的新令牌没存下，本人就得重新授权。"""
    who = await signed_in(client, db_session, expired=True)
    api = watch_helpers.install(monkeypatch)
    api.chats = [TEAM]

    async def before(_hit: Any) -> None:
        if upstream is not None:
            raise upstream

    api.before = before
    response = await client.get(CHATS)
    assert (response.status_code, code(response)) == (status, reason)
    assert api.refreshes == 1
    assert await watch_helpers.tokens(db_session, who) == {
        "access_token": "u-access-r1",
        "refresh_token": "u-refresh-r1",
    }


async def test_a_refresh_that_feishu_refuses_asks_for_a_new_authorization(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await signed_in(client, db_session, expired=True)

    async def http(_method: str, url: str, **_: Any) -> dict[str, Any]:
        assert url == personal.TOKEN_URL
        return {"error": "invalid_grant"}

    monkeypatch.setattr(personal, "_http", http)
    response = await client.get(CHATS)
    assert (response.status_code, code(response)) == (409, "authorization_required")
    assert (await grant_row(db_session, who)).status == "expired"


async def test_chats_are_not_read_for_an_assistant_that_is_being_stopped(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = await signed_in(client, db_session)
    api = watch_helpers.install(monkeypatch)
    who.bot.assistant_state = "deprovisioning"
    await db_session.commit()
    response = await client.get(CHATS)
    assert (response.status_code, code(response)) == (409, "assistant_unavailable")
    assert api.hits == []
