"""会话链接预览按查看的人和会话类型决定写什么：管理员、群里的成员、个人助理的所有者。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, ChatLog, User, UserIdentity
from coreman.core.feishu_link_preview import PATH
from tests.api.test_feishu_link_preview import configured, event, people
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.worker_helpers import seed_bot

__all__ = ["configured"]  # 夹具：配好预览应用的校验令牌
GENERIC = "CoreMan 会话记录"

pytestmark = pytest.mark.usefixtures("configured")


async def _session(db_session: AsyncSession, bot: Bot, turns: list[User], **over: Any) -> uuid.UUID:
    """每个发言的人一轮；默认是飞书群聊。"""
    sid: uuid.UUID = over.pop("relay_session_id", None) or uuid.uuid4()
    values = {"platform": "feishu", "chat_type": "group", "private": False, **over}
    db_session.add_all(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            user_id=user.id,
            relay_session_id=sid,
            message_type="text",
            status="success",
            request_at=datetime.now(UTC),
            **values,
        )
        for user in turns
    )
    await db_session.commit()
    return sid


async def _title(client: httpx.AsyncClient, sid: uuid.UUID, viewer: str) -> str:
    url = f"http://testserver/api/admin/runtime-nodes/{uuid.uuid4()}/claude/session/{sid}"
    response = await client.post(PATH, json=event(url, user_id=viewer))
    assert response.status_code == 200, response.text
    title: str = response.json()["inline"]["title"]
    return title


@pytest.mark.parametrize("role", ["ai_committee", "platform_admin"])
async def test_managers_see_group_sessions_but_not_private_ones(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, _relay, _cipher = await seed_bot(db_session)
    owner, manager = await people(db_session)
    manager.role = role

    group = await _session(db_session, bot, [owner, manager, owner])
    assert await _title(client, group, "fs_other") == f"{bot.name} · 会话记录 · 3 轮"
    # 企业微信的私聊会话管理员本来就能打开，预览口径一致。
    wecom = await _session(db_session, bot, [owner], platform="wecom", chat_type="single")
    assert await _title(client, wecom, "fs_other") == f"{bot.name} · 会话记录 · 1 轮"

    private_chat = await _session(db_session, bot, [owner, owner], chat_type="single")
    assert await _title(client, private_chat, "fs_other") == GENERIC
    # 只有一个人的群按私聊对待。
    solo_group = await _session(db_session, bot, [owner], private=True)
    assert await _title(client, solo_group, "fs_other") == GENERIC
    assert await _title(client, solo_group, "fs_owner") == f"{bot.name} · 会话记录 · 1 轮"


async def test_a_session_that_began_privately_stays_generic_after_others_join(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    # 单人群后来加了人：同一会话里既有私聊的几轮，也有别人在场的几轮。
    bot, _relay, _cipher = await seed_bot(db_session)
    owner, manager = await people(db_session)
    manager.role = "platform_admin"
    sid = await _session(db_session, bot, [owner], private=True)
    await _session(db_session, bot, [owner, manager], relay_session_id=sid)
    assert await _title(client, sid, "fs_other") == GENERIC
    assert await _title(client, sid, "fs_owner") == GENERIC


async def test_members_do_not_see_group_sessions_even_after_speaking_there(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _relay, _cipher = await seed_bot(db_session)
    owner, _other = await people(db_session)
    group = await _session(db_session, bot, [owner])
    assert await _title(client, group, "fs_owner") == GENERIC
    assert await _title(client, group, "fs_other") == GENERIC


async def test_assistant_sessions_stay_generic_for_everyone(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    assistant, owner = await seed_assistant(db_session)
    _member, manager = await people(db_session)
    manager.role = "platform_admin"
    db_session.add(
        UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="fs_assistant_owner")
    )
    own = await _session(db_session, assistant, [owner], chat_type="single")
    assert await _title(client, own, "fs_assistant_owner") == GENERIC
    assert await _title(client, own, "fs_other") == GENERIC
    # 会话没带私聊标记时也一样：判断看的是员工类型，不靠会话字段碰巧拦住。
    group = await _session(db_session, assistant, [owner])
    assert await _title(client, group, "fs_other") == GENERIC
