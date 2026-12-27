"""个人文件授权卡：点了「允许」、远端也认了，替他重放之前再核对一次。

等远端答复的这段时间里会话、任务、权限都可能变；变了就不读文件、不接着跑，卡片写「未确认」。
"""

from __future__ import annotations

import copy
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

from coreman.core.auth.token_providers import IssuedToken
from coreman.core.bus import tasks
from coreman.core.db.models import (
    BotAllowedUser,
    BusinessSystem,
    ChatSession,
    InboundEvent,
    OutboxItem,
    Task,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import browser_files
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import browser_file_cards
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value
from tests.integration.worker_helpers import build_ctx

UNCONFIRMED = "授权结果未确认"
REMOTE_ANSWERS = {
    "remote_declined": "已拒绝",
    "remote_expired": confirm.file_card_expiry("consent"),
}


async def change_meanwhile(session: Any, change: str, bot_id: uuid.UUID, task_id: int) -> None:
    """别的进程在远端答复之前提交的变化。"""
    chat = ChatSession.bot_id == bot_id
    if change == "turn_finished":
        await tasks.finish(session, task_id, status="succeeded")
    elif change == "session_replaced":
        await session.execute(update(ChatSession).where(chat).values(relay_session_id=uuid.uuid4()))
    elif change == "session_cleared":
        await session.execute(delete(ChatSession).where(chat))
    elif change == "task_cancelled":
        await session.execute(update(Task).where(Task.id == task_id).values(status="cancelled"))
    elif change == "system_disabled":
        await session.execute(update(BusinessSystem).values(enabled=False))
    elif change == "removed_from_the_allowlist":
        other = User(login_name="colleague", display_name="同事", source="sync")
        session.add(other)
        await session.flush()
        session.add(BotAllowedUser(bot_id=bot_id, user_id=other.id))
    await session.commit()


@pytest.mark.parametrize(
    "change",
    [
        "nothing",
        "turn_finished",
        "session_replaced",
        "session_cleared",
        "task_cancelled",
        "system_disabled",
        "removed_from_the_allowlist",
        "card_expired",
        "remote_declined",
        "remote_expired",
    ],
)
async def test_an_allowed_request_is_replayed_only_if_nothing_changed_meanwhile(
    client: Any, app: Any, db_engine: Any, db_session: Any, monkeypatch: Any, change: str
) -> None:
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    bot, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    db_session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()

    factory = make_session_factory(db_engine)
    called: list[str] = []
    late = timedelta()

    async def remote(request: httpx.Request) -> httpx.Response:
        nonlocal late
        name = request.url.path.rsplit("/", 1)[1]
        called.append(name)
        if name == "personal_file_decide":
            async with factory() as other:
                await change_meanwhile(other, change, bot.id, task.id)
            if change == "card_expired":
                late = timedelta(minutes=10)
            # 他也可能已经在网页上拒绝，或者远端先到期：以远端给出的结局为准。
            state = change.removeprefix("remote_") if change in REMOTE_ANSWERS else "allowed"
            data: dict[str, Any] = {"state": state, "kind": "consent"}
        elif len(called) == 1:
            data = {
                "state": "personal_consent_required",
                "kind": "consent",
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
            }
        else:
            data = {"state": "completed", "files": ["private.txt"]}
        return httpx.Response(200, json={"code": 0, "data": data})

    async def issue(*_args: Any, **_kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(remote)),
    )
    monkeypatch.setattr(browser_file_cards, "utcnow", lambda: utcnow() + late)

    asked = rpc(browser_files.TOOL, {"tool": "personal_file_list", "arguments": {}})
    first = value(await client.post(URL, headers=await headers(app, task, user), json=asked))
    assert first["state"] == "personal_consent_required"
    card = (await db_session.scalars(select(OutboxItem))).one()
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "mid"}
    allow = next(e for e in card.payload["card"]["body"]["elements"] if e["tag"] == "button")
    await db_session.commit()

    click = await clicked(db_session, bot, task, allow["behaviors"][0]["value"])
    ctx = build_ctx(db_engine, click)
    ctx.cipher = app.state.cipher
    await CardActionHandler().run(ctx)

    resumed = list(
        await db_session.scalars(select(Task).where(Task.kind == "chat", Task.id != task.id))
    )
    answer = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert answer is not None
    shown = str(answer.payload["card"])
    # 提问的那一轮在等他点的时候多半已经答完，照样接着办。
    if change in ("nothing", "turn_finished"):
        assert called == ["personal_file_list", "personal_file_decide", "personal_file_list"]
        assert len(resumed) == 1 and "已允许，继续处理" in shown
    else:
        assert called == ["personal_file_list", "personal_file_decide"]
        assert resumed == [] and REMOTE_ANSWERS.get(change, UNCONFIRMED) in shown


async def clicked(session: Any, bot: Any, task: Task, action: dict[str, Any]) -> Task:
    """本人在私聊里点了那张卡片上的按钮；返回认领到的点击任务。"""
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=str(uuid.uuid4()),
        kind="card_action",
        chat_type="group",
        chat_id=task.session_key,
        sender_platform_user_id="human",
        sender_open_id="ou_human",
        reply_context={"chat_id": task.session_key, "message_id": "mid"},
        payload={
            "raw": {
                "header": {
                    "event_type": "card.action.trigger",
                    "app_id": "cli_test",
                    "tenant_key": "tenant-test",
                },
                "event": {
                    "operator": {"user_id": "human", "open_id": "ou_human"},
                    "context": {"open_chat_id": task.session_key, "open_message_id": "mid"},
                    "action": {"value": action},
                },
            }
        },
    )
    session.add(event)
    await session.flush()
    click = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="card_action",
            lane="fast",
            payload={"card_action": action, "platform_user_id": "human"},
            session_key=task.session_key,
            inbound_event_id=event.id,
        ),
    )
    assert click is not None
    click.status = "running"
    await session.commit()
    return click
