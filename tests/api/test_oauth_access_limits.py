"""成员授权给本机 Agent 的 OAuth 令牌：只按令牌认人，不算本人在场；授权与撤销都查得到。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import chat_logs
from coreman.core.db.models import OAuthGrant, User, WorkTask, WorkTaskEvent
from tests.api.conftest import login_as, login_existing
from tests.api.test_assistant_chat_logs import _access, _entry
from tests.api.test_oauth_server import REDIRECT, authorize, bearer_client, register, token
from tests.api.test_runtime_nodes import _mock_events, _private_session
from tests.integration.assistant_helpers import SECRET, seed_assistant


async def _api_token(client: httpx.AsyncClient, db_session: AsyncSession, user: User) -> str:
    """本人在页面上同意之后，本机 Agent 换到的 `api` 范围访问令牌。"""
    await login_existing(client, db_session, user)
    client_id = await register(client)
    query, verifier = await authorize(client, client_id, scope="api")
    issued = await token(
        client,
        grant_type="authorization_code",
        code=query["code"][0],
        client_id=client_id,
        redirect_uri=REDIRECT,
        code_verifier=verifier,
    )
    assert issued.status_code == 200, issued.text
    return str(issued.json()["access_token"])


@pytest.mark.usefixtures("assistant_master")
async def test_a_token_of_the_owner_does_not_read_assistant_chats(
    app: Any, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, owner = await seed_assistant(db_session)
    assert await chat_logs.insert_turn(
        db_session, _entry(bot, owner.id, file_info={"filename": f"{SECRET}.pdf"})
    )
    await db_session.commit()
    access = await _api_token(client, db_session, owner)
    async with bearer_client(app, access) as agent:
        listed = await agent.get("/api/admin/chat-logs")
        assert listed.status_code == 200 and SECRET not in listed.text
        (item,) = listed.json()["data"]["items"]
        assert item["content_locked"] is True
        assert item["message_preview"] is None and item["response_preview"] is None
        detail = await agent.get(f"/api/admin/chat-logs/{item['id']}")
        assert detail.status_code == 200 and SECRET not in detail.text
        data = detail.json()["data"]
        assert data["content_locked"] is True
        assert data["message_content"] is None and data["response_content"] is None
    # 不记成本人读过。
    assert await _access(db_session) == [("cli.chatlogs", "rows=1", "system", None)] * 2
    # 同一个人在浏览器里照常读得到（对照）。
    mine = (await client.get("/api/admin/chat-logs")).json()["data"]["items"]
    assert [i["message_preview"] for i in mine] == [f"问：{SECRET}"]


async def test_a_token_of_the_owner_does_not_open_their_private_session(
    app: Any,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """节点上的会话记录是私聊的完整过程，只给在页面上的本人看。"""
    _, _, owner, _, url = await _private_session(client, db_session)
    _mock_events(monkeypatch)
    access = await _api_token(client, db_session, owner)
    for suffix in ("", "/events"):
        assert (await client.get(url + suffix)).status_code == 200
    async with bearer_client(app, access) as agent:
        for suffix in ("", "/events"):
            assert (await agent.get(url + suffix)).status_code == 403


async def test_a_task_answer_by_token_is_not_recorded_as_the_person_on_the_page(
    app: Any, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bob = User(login_name="bob", display_name="bob", source="sync")
    db_session.add(bob)
    await db_session.commit()
    await login_as(client, db_session, display_name="alice")
    made = await client.post(
        "/api/admin/work-tasks",
        json={"title": "整理名单", "assignee": {"type": "human", "id": str(bob.id)}},
    )
    task = made.json()["data"]
    async with bearer_client(app, await _api_token(client, db_session, bob)) as agent:
        answered = await agent.post(
            f"/api/admin/work-tasks/{task['code']}/answer",
            json={"ask_id": task["ask"]["id"], "option": "accept"},
        )
    assert answered.status_code == 200, answered.text
    event = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == "accept_accept")
    )
    assert event is not None and event.agent_detail["channel"] == "api"


@pytest.mark.parametrize(
    "authorization",
    ["Bearer other", "Bearer ", "Bearer cmo_" + "x" * 600, "bearer other", "BEARER cmo_bogus"],
    ids=["not ours", "empty", "too long", "lower case", "upper case"],
)
async def test_an_unrecognised_bearer_never_uses_the_login_cookie(
    client: httpx.AsyncClient, db_session: AsyncSession, authorization: str
) -> None:
    """带 Bearer 的写请求不用 CSRF 头，前提是它绝不按登录 cookie 认人；大小写怎么写都一样。"""
    user = await login_as(client, db_session)
    del client.headers["X-CSRF-Token"]
    headers = {"Authorization": authorization}
    read = await client.get("/api/admin/auth/me", headers=headers)
    assert read.status_code == 401
    assert read.json()["message"] == "访问令牌无效或已过期"
    written = await client.post(
        "/api/admin/work-tasks",
        json={"title": "整理名单", "assignee": {"type": "human", "id": str(user.id)}},
        headers=headers,
    )
    assert written.status_code == 401
    assert await db_session.scalar(select(func.count()).select_from(WorkTask)) == 0


async def test_consent_and_revocation_are_found_in_the_audit_log_by_target(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """事后要查得到：谁在什么时候把哪种权限给了哪个本机应用，又是谁撤销的。"""
    user = await login_as(client, db_session)
    await _api_token(client, db_session, user)
    grant = (await db_session.scalars(select(OAuthGrant))).one()
    revoked = await client.delete(f"/api/me/oauth-grants/{grant.id}")
    assert revoked.status_code == 200, revoked.text
    # 再点一次撤销不多记一条，也不改掉原来的撤销时间。
    await db_session.refresh(grant)
    first = grant.revoked_at
    assert (await client.delete(f"/api/me/oauth-grants/{grant.id}")).status_code == 200
    await db_session.refresh(grant)
    assert first is not None and grant.revoked_at == first
    await login_as(client, db_session, role="platform_admin")

    async def found(target_id: str) -> list[dict[str, Any]]:
        listed = await client.get("/api/admin/audit-logs", params={"target_id": target_id})
        assert listed.status_code == 200, listed.text
        keys = ("action", "actor_id", "actor_login", "target_type", "target_id", "diff", "ip")
        return [{key: row[key] for key in keys} for row in listed.json()["data"]["items"]]

    who = {"actor_id": str(user.id), "actor_login": user.login_name, "ip": "127.0.0.1"}
    assert await found(grant.client_id) == [
        {
            "action": "oauth.authorize",
            "target_type": "oauth_client",
            "target_id": grant.client_id,
            "diff": {"scope": "api"},
            **who,
        }
    ]
    assert await found(str(grant.id)) == [
        {
            "action": "oauth.revoke",
            "target_type": "oauth_grant",
            "target_id": str(grant.id),
            "diff": None,
            **who,
        }
    ]
    assert await found("nothing-has-this-id") == []
