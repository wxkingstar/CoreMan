"""登录会话什么时候算数：吊销、过期、停用、登出之后旧 cookie 不再认人；残留的机器人令牌不碍事。"""

from __future__ import annotations

import base64
import time
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.security import SESSION_COOKIE
from coreman.core.auth.system_access import token_subject
from coreman.core.auth.tokens import KEY_AAD, active_key
from coreman.core.chat import chat_logs
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.crypto import Cipher
from coreman.core.db.models import AdminSession, AuditLog, User, WorkTask
from tests.api.conftest import MASTER_KEY, login_as
from tests.integration.assistant_helpers import seed_standard

ME = "/api/admin/auth/me"
EXPIRED = {"code": 401, "message": "未登录或会话已过期"}


async def _login_row(db_session: AsyncSession, user: User) -> AdminSession:
    row = await db_session.scalar(select(AdminSession).where(AdminSession.user_id == user.id))
    assert row is not None
    return row


async def _create_task(client: httpx.AsyncClient, user: User) -> httpx.Response:
    """一次普通成员也能做的写操作，做没做成看任务表。"""
    return await client.post(
        "/api/admin/work-tasks",
        json={"title": "整理名单", "assignee": {"type": "human", "id": str(user.id)}},
    )


async def _tasks(db_session: AsyncSession) -> int:
    return await db_session.scalar(select(func.count()).select_from(WorkTask)) or 0


@pytest.mark.parametrize("ended", ["revoked", "expired"])
async def test_an_ended_session_is_rejected(
    client: httpx.AsyncClient, db_session: AsyncSession, ended: str
) -> None:
    user = await login_as(client, db_session)
    assert (await client.get(ME)).status_code == 200
    row = await _login_row(db_session, user)
    # cookie 的签名还在 7 天有效期内，能拦住它的只有会话表里的这两列。
    if ended == "revoked":
        row.revoked_at = datetime.now(UTC)
    else:
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    read = await client.get(ME)
    assert read.status_code == 401 and read.json() == EXPIRED
    assert (await _create_task(client, user)).status_code == 401
    assert await _tasks(db_session) == 0


async def test_disabling_a_member_ends_the_session_they_are_using(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session)
    assert (await client.get(ME)).status_code == 200
    assert (await _create_task(client, user)).status_code == 200
    row = await _login_row(db_session, user)
    # 拨到该续期的时候：停用之后的访问也不能把会话续下去。
    row.last_seen_at = datetime.now(UTC) - timedelta(minutes=10)
    row.expires_at = expires_at = datetime.now(UTC) + timedelta(days=1)
    user.status = "disabled"
    await db_session.commit()

    read = await client.get(ME)
    assert read.status_code == 401 and read.json() == EXPIRED
    assert "set-cookie" not in read.headers
    assert (await _create_task(client, user)).status_code == 401
    assert await _tasks(db_session) == 1
    await db_session.refresh(row)
    assert row.expires_at == expires_at


async def test_logout_ends_the_session_on_the_server_and_is_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session)
    copied = client.cookies[SESSION_COOKIE]
    assert (await client.post("/api/admin/auth/logout")).status_code == 200
    # 登出前被复制走的 cookie，登出后拿到哪台机器上都不能再用。
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE, copied)
    replayed = await client.get(ME)
    assert replayed.status_code == 401 and replayed.json() == EXPIRED
    row = await _login_row(db_session, user)
    await db_session.refresh(row)
    assert row.revoked_at is not None

    (audit,) = await db_session.scalars(select(AuditLog))
    assert (audit.action, audit.actor_id, audit.actor_login) == (
        "auth.logout",
        user.id,
        user.login_name,
    )
    assert str(audit.ip) == "127.0.0.1"


async def _expired_bot_token(db_session: AsyncSession, user: User) -> str:
    """平台签给本人、一小时前过期的机器人令牌：除了时间，别的都对。"""
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    key = await active_key(db_session, cipher)
    now = int(time.time())
    claims = {
        "iss": "coreman",
        "sub": await token_subject(db_session, user),
        "name": user.display_name,
        "aud": "coreman",
        "scope": "coreman",
        "iat": now - 7200,
        "exp": now - 3600,
        "jti": "stale",
    }
    await db_session.commit()
    pem = cipher.decrypt(key.private_pem_enc, KEY_AAD)
    return jwt.encode(claims, pem, algorithm="ES256", headers={"kid": key.kid})


async def test_a_stale_bot_token_does_not_shut_out_a_logged_in_member(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session)
    client.cookies.set("bot_token", await _expired_bot_token(db_session, user))
    me = await client.get(ME)
    assert me.status_code == 200, me.text
    assert me.json()["data"]["id"] == str(user.id)
    # 本人自己删不掉这枚 cookie，由应答顺手清掉。
    (cleared,) = [c for c in me.headers.get_list("set-cookie") if c.startswith("bot_token=")]
    assert cleared.startswith('bot_token="";') and "Max-Age=0" in cleared and "Path=/" in cleared

    # 写操作照常走 CSRF：带头的成功；不带的被挡下，不因为有一枚机器人令牌就放过。
    assert (await _create_task(client, user)).status_code == 200
    del client.headers["X-CSRF-Token"]
    refused = await _create_task(client, user)
    assert refused.status_code == 403 and refused.json()["message"] == "CSRF 校验失败"
    assert await _tasks(db_session) == 1


async def test_a_stale_bot_token_does_not_hide_the_members_own_private_chats(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """机器人令牌看不到私聊记录；会话认证的本人看得到，不能因为残留 cookie 按令牌的口径来。"""
    user = await login_as(client, db_session)
    bot = await seed_standard(db_session)
    assert await chat_logs.insert_turn(
        db_session,
        ChatLogEntry(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform="feishu",
            chat_type="single",
            message_type="text",
            status="success",
            request_at=datetime.now(UTC),
            user_id=user.id,
            chat_id="oc_1",
            session_key="oc_1",
            task_id=1,
            message_content="只有本人能看的问题",
            response_content="答复",
        ),
    )
    await db_session.commit()
    client.cookies.set("bot_token", await _expired_bot_token(db_session, user))
    listed = await client.get("/api/admin/chat-logs")
    assert listed.status_code == 200, listed.text
    assert [i["message_preview"] for i in listed.json()["data"]["items"]] == ["只有本人能看的问题"]


async def test_a_stale_bot_token_alone_is_not_a_login(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    user = await login_as(client, db_session)
    stale = await _expired_bot_token(db_session, user)
    client.cookies.clear()
    client.cookies.set("bot_token", stale)
    refused = await client.get(ME)
    assert refused.status_code == 401
    assert refused.json()["message"] == "机器人令牌无效或已过期"
