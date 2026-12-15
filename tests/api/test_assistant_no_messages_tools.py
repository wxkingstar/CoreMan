"""不授权消息的助理在个人工具 MCP 上：消息类工具不列也调不动，邮件等照常；

平台派的每日整理不带飞书工具。
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from coreman.core.assistants import jobs
from coreman.core.bus import tasks
from coreman.core.db.models import FeishuPersonalGrant
from coreman.core.feishu_personal import permissions, service
from tests.api.test_assistant_approval_gate import EVERY_SCOPE, listed, owner_turn
from tests.api.test_assistant_tool_groups import call
from tests.api.test_feishu_personal import headers
from tests.integration.assistant_helpers import identified
from tests.integration.test_cron_handler import claim

MESSAGE_TOOLS = {
    "feishu_chat_history",
    "feishu_search_messages",
    "feishu_list_chats",
    "feishu_reply_message",
    "feishu_send_message",
}


async def without_messages(session: Any, bot: Any, user: Any) -> FeishuPersonalGrant:
    """改成不授权消息：申请的权限里没有消息权限；飞书发下来的仍带着（本人以前同意过）。"""
    grant = await session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    grant.message_range = "none"
    grant.requested_scopes = permissions.narrow(EVERY_SCOPE, "none")
    await session.commit()
    return grant


async def test_message_tools_are_neither_listed_nor_callable(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    bot, user, task = await owner_turn(db_session, app, assistant=True)
    before = await listed(client, app, task, user)
    assert MESSAGE_TOOLS <= set(before)
    await without_messages(db_session, bot, user)
    listing = await listed(client, app, task, user)
    assert not MESSAGE_TOOLS & set(listing)
    # 少掉的只有消息与群的工具；邮件（含发邮件，仍先过审批）、日程照常。
    gone = set(before) - set(listing)
    assert gone and set(listing) <= set(before)
    assert not [name for name in gone if name.startswith(("feishu_mail", "feishu_calendar"))]
    assert {"feishu_mail_list", "feishu_mail_read", "feishu_calendar_events"} <= set(listing)
    assert "approval" in listing["feishu_mail_send"]["inputSchema"]["properties"]
    auth = await headers(app, task, user)
    out = await call(client, auth, "feishu_chat_history", {"chat_id": "oc_li"})
    assert "error" in out and "items" not in out


async def test_asking_for_messages_sends_no_authorization_card(
    client: httpx.AsyncClient, app: Any, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """助理够不着消息时不能自己把授权卡片发出去：开启消息只能由本人去改范围。"""
    bot, user, task = await owner_turn(db_session, app, assistant=True)
    await without_messages(db_session, bot, user)

    async def app_scopes(*_: Any, **_kw: Any) -> list[str]:
        return list(EVERY_SCOPE)

    monkeypatch.setattr(service.permissions, "app_user_scopes", app_scopes)
    auth = await headers(app, task, user)
    out = await call(client, auth, "feishu_authorize", {"need": "read_messages"})
    assert out["status"] == "messages_not_authorized" and "授权范围" in out["hint"]
    # 够不着消息类接口是本人选的，不算缺权限：不发升级卡片。
    assert await call(client, auth, "feishu_authorize", {}) == {"status": "already_connected"}
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, user.id), populate_existing=True)
    assert (grant.status, grant.message_range) == ("connected", "none")


async def compile_turn(session: Any, app: Any, *, messages: bool) -> tuple[Any, Any, Any]:
    """平台派的每日整理的一轮（已认领）。"""
    bot, user, task = await owner_turn(session, app, assistant=True)
    await identified(
        session, bot, open_id="ou_human", tenant_key="tenant-test", platform_user_id="human"
    )
    await tasks.finish(session, task.id, status="succeeded")
    if not messages:
        await without_messages(session, bot, user)
    await jobs.spawn(
        session, bot, title="整理", brief="把今天的事整理进知识库", origin="system", report=False
    )
    await session.commit()
    return bot, user, await claim(session)


async def test_the_daily_compile_carries_no_feishu_tool(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    _, user, turn = await compile_turn(db_session, app, messages=False)
    listing = await listed(client, app, turn, user)
    assert listing and not [name for name in listing if name.startswith("feishu_")]
    auth = await headers(app, turn, user)
    for name in ("feishu_mail_list", "feishu_calendar_events", "feishu_authorization_status"):
        assert (await call(client, auth, name, {}))["error"] == "invalid_tool_or_arguments"


async def test_with_messages_authorized_the_daily_compile_reads_as_before(
    client: httpx.AsyncClient, app: Any, db_session: Any
) -> None:
    _, user, turn = await compile_turn(db_session, app, messages=True)
    listing = await listed(client, app, turn, user)
    assert {"feishu_chat_history", "feishu_mail_list"} <= set(listing)
