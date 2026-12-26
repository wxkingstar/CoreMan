"""同事引用求助通知回的内容平台收不全、或来路不对时：不记成答复，交给普通对话去说清楚。

记成了答复，求助就显示「已回复」，AI 会拿着缺了一半的内容往下做。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import Escalation, InboundEvent, Task, TaskStream, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.platforms.feishu_media import FeishuMediaFetcher
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.api.test_escalations import setup
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, user_input

QUESTION = "请发一下两张截图"


async def asked(
    client: Any, session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Any]:
    """AI 员工向同事求助，飞书通知已经送到（om_notification），等他引用回复。"""
    bot, recipient, app, cipher = await setup(client, session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": "cli_test", "app_secret": "synthetic"}, CREDENTIALS_AAD
    )
    app.platform, app.app_id = "feishu", "cli_test"
    session.add(UserIdentity(user_id=recipient.id, platform="feishu", platform_user_id="recipient"))
    await session.commit()
    created = await client.post(
        "/api/infra/escalations",
        json={
            "bot_key": bot.bot_key,
            "platform": "feishu",
            "target_user_ids": [str(recipient.id)],
            "question": QUESTION,
        },
    )
    assert created.status_code == 200, created.text

    async def notify(*args: Any, **kwargs: Any) -> str:
        return "om_notification"

    async def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        """普通对话会去取被引用的那条消息：就是这条通知。"""
        notice = {
            "message_id": "om_notification",
            "msg_type": "text",
            "chat_id": "recipient",
            "sender": {"sender_type": "app", "id": "cli_test"},
            "body": {"content": json.dumps({"text": QUESTION}, ensure_ascii=False)},
        }
        return {"data": {"items": [notice]}}

    monkeypatch.setattr(FeishuClient, "notify_user", notify)
    monkeypatch.setattr(FeishuClient, "call", fetch)
    assert await deliver_one(make_session_factory(engine), cipher)
    return bot, recipient, cipher


async def reply(
    session: AsyncSession,
    engine: AsyncEngine,
    bot: Any,
    cipher: Any,
    parts: list[dict[str, Any]],
    sent_at: datetime,
) -> tuple[FakeRelay, Task]:
    """同事在飞书上引用那条通知回了一句，worker 处理完。"""
    task = await chat_task(session, bot, "", sender="recipient", parts=parts)
    inbound = await session.get(InboundEvent, task.inbound_event_id)
    assert inbound is not None
    inbound.platform_msg_id = "om_reply"
    inbound.reply_context = {
        "chat_id": inbound.chat_id,
        "message_id": "om_reply",
        "parent_id": "om_notification",
        "create_time": str(int(sent_at.timestamp() * 1000)),
    }
    await session.commit()
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _: relay.client())
    ctx.cipher = cipher
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    return relay, task


def image(key: str) -> dict[str, Any]:
    return {"type": "image", "ref": {"message_id": "om_reply", "file_key": key, "type": "image"}}


TEXT = {"type": "text", "text": "见附件"}
VIDEO = {"type": "video", "ref": {"message_id": "om_reply", "file_key": "file_v", "type": "file"}}


@pytest.mark.parametrize(
    "case", ["two_pictures", "text_and_two_pictures", "text_and_video", "disabled", "future"]
)
async def test_a_reply_that_cannot_be_taken_whole_is_left_to_the_conversation(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    bot, recipient, cipher = await asked(client, db_session, db_engine, monkeypatch)
    parts = {
        "two_pictures": [image("img_1"), image("img_2")],
        "text_and_two_pictures": [TEXT, image("img_1"), image("img_2")],
        "text_and_video": [TEXT, VIDEO],
    }.get(case, [TEXT])
    sent_at = datetime.now(UTC)
    if case == "disabled":
        recipient.status = "disabled"
    elif case == "future":
        # 平台给的发送时间比现在晚这么多，说明这条消息的来路不对。
        sent_at += timedelta(hours=1)
    await db_session.commit()

    async def picture(*args: Any, **kwargs: Any) -> tuple[bytes, dict[str, str]]:
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, {"content-type": "image/png"}

    monkeypatch.setattr(FeishuMediaFetcher, "_resource", picture)
    relay, task = await reply(db_session, db_engine, bot, cipher, parts, sent_at)

    async with make_session_factory(db_engine)() as session:
        row = (await session.scalars(select(Escalation))).one()
        assert row.replies == [] and row.status == "pending"
        assert not await session.scalar(select(Task.id).where(Task.kind == "escalation_media"))
        # 他在私聊里得到了回话，不是石沉大海。
        answer = await session.get(TaskStream, task.id)
        assert answer is not None and answer.is_complete and answer.final_text
    if case == "text_and_video":
        assert relay.requests == []
        return
    [request] = relay.requests
    content = user_input(request)
    pictures = [p for p in content if p["type"] == "image_url"] if isinstance(content, list) else []
    assert len(pictures) == sum(p["type"] == "image" for p in parts)


async def test_a_reply_from_a_slightly_fast_clock_is_still_taken(
    client: Any, db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两边时钟差一两分钟很正常，不能因此把同事的答复丢给普通对话。"""
    bot, _, cipher = await asked(client, db_session, db_engine, monkeypatch)
    relay, _ = await reply(
        db_session, db_engine, bot, cipher, [TEXT], datetime.now(UTC) + timedelta(minutes=2)
    )

    async with make_session_factory(db_engine)() as session:
        row = (await session.scalars(select(Escalation))).one()
        assert row.status == "replied"
        assert [r["content"] for r in row.replies] == ["见附件"]
    assert relay.requests == []
