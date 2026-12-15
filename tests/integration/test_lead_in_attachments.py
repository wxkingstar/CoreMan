"""飞书群里先发附件、再单独 @：@ 之前同一个人刚发的图片、文件带进这一轮。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot, InboundEvent
from coreman.core.i18n.messages import msg
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.chat import lead_in
from tests.fakes.fake_media import FakeMedia
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_chat_handler_media import PNG, run_with_media
from tests.integration.worker_helpers import seed_bot, user_input

CHAT = "oc_group"


def _event(
    bot: Bot,
    mid: str,
    parts: list[dict[str, Any]],
    *,
    sender: str = "u1",
    mentions: bool = False,
    ago: timedelta = timedelta(seconds=20),
    thread: str | None = None,
) -> InboundEvent:
    return InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=mid,
        kind="message",
        chat_type="group",
        chat_id=CHAT,
        sender_platform_user_id=sender,
        payload={"mentions_bot": mentions, "parts": parts},
        reply_context={"message_id": mid, **({"thread_id": thread} if thread else {})},
        received_at=utcnow() - ago,
    )


def _file(mid: str, name: str) -> dict[str, Any]:
    return {
        "type": "file",
        "ref": {"message_id": mid, "file_key": f"file_{mid}", "type": "file"},
        "filename": name,
    }


def _image(mid: str) -> dict[str, Any]:
    return {"type": "image", "ref": {"message_id": mid, "file_key": f"img_{mid}", "type": "image"}}


async def _mention(session: AsyncSession, bot: Bot, **kw: Any) -> InboundEvent:
    event = _event(
        bot, "om_at", [{"type": "text", "text": ""}], mentions=True, ago=timedelta(0), **kw
    )
    session.add(event)
    await session.flush()
    return event


async def test_finds_attachments_sent_right_before_the_mention(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    db_session.add_all(
        [
            # 上一次 @ 之前的附件属于上一轮。
            _event(bot, "om_old", [_file("om_old", "旧.pdf")], ago=timedelta(minutes=3)),
            _event(
                bot,
                "om_prev_at",
                [{"type": "text", "text": "看下"}],
                mentions=True,
                ago=timedelta(minutes=2),
            ),
            _event(bot, "om_f1", [_file("om_f1", "a.pdf")], ago=timedelta(seconds=30)),
            _event(bot, "om_f2", [_file("om_f2", "b.pdf")], ago=timedelta(seconds=29)),
            _event(bot, "om_i1", [_image("om_i1")], ago=timedelta(seconds=28)),
            # 别人发的、别的话题里的、太早的都不算。
            _event(bot, "om_other", [_file("om_other", "x.pdf")], sender="u2"),
            _event(bot, "om_thread", [_file("om_thread", "t.pdf")], thread="omt_1"),
        ]
    )
    await db_session.flush()
    event = await _mention(db_session, bot)
    assert lead_in.wants_lead_in(event, event.payload["parts"])
    found = await lead_in.find(db_session, event)
    assert [p["ref"]["message_id"] for p in found] == ["om_f1", "om_f2", "om_i1"]
    assert [p.get("filename") for p in found] == ["a.pdf", "b.pdf", None]


async def test_window_and_mentions_with_own_media_are_left_alone(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    db_session.add(_event(bot, "om_late", [_file("om_late", "a.pdf")], ago=timedelta(minutes=11)))
    await db_session.flush()
    event = await _mention(db_session, bot)
    assert await lead_in.find(db_session, event) == []
    # 自己带了附件、或是引用：不找。
    assert not lead_in.wants_lead_in(event, [_file("om_at", "c.pdf")])
    event.reply_context = {**event.reply_context, "parent_id": "om_x"}
    assert not lead_in.wants_lead_in(event, [{"type": "text", "text": ""}])
    # 私聊不找：私聊里每个附件自己就是一轮。
    event.reply_context, event.chat_type = {}, "single"
    assert not lead_in.wants_lead_in(event, [{"type": "text", "text": ""}])


async def test_mention_after_attachments_reads_them(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch
) -> None:
    from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
    from coreman.core.platforms.feishu_media import FeishuMediaFetcher
    from coreman.core.wecom.media import Media

    bot, _, cipher = await seed_bot(db_session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": "cli_test", "app_secret": "synthetic"}, CREDENTIALS_AAD
    )
    await db_session.commit()
    task = await chat_task(db_session, bot, "", chat_type="group", chat_id=CHAT, sender="u1")
    at = await db_session.get(InboundEvent, task.inbound_event_id)
    assert at is not None
    at.payload = {**at.payload, "mentions_bot": True}
    db_session.add_all(
        [
            _event(bot, "om_f1", [_file("om_f1", "产品文档.pdf")]),
            _event(bot, "om_i1", [_image("om_i1")], ago=timedelta(seconds=19)),
        ]
    )
    await db_session.commit()
    seen: list[tuple[str, frozenset[str]]] = []

    async def fetch_file(self, ref, *, filename):  # type: ignore[no-untyped-def]
        seen.append((ref["message_id"], frozenset(self.allowed)))
        return Media(b"%PDF-1.5 hi", "application/pdf", filename)

    async def fetch_image(self, ref):  # type: ignore[no-untyped-def]
        seen.append((ref["message_id"], frozenset(self.allowed)))
        return Media(PNG, "image/png", None)

    monkeypatch.setattr(FeishuMediaFetcher, "fetch_file", fetch_file)
    monkeypatch.setattr(FeishuMediaFetcher, "fetch_image", fetch_image)
    monkeypatch.setattr(lead_in, "find", _find_ignoring_order(lead_in.find))
    relay = FakeRelay("normal")
    await run_with_media(db_engine, task, relay, FakeMedia())
    assert [mid for mid, _ in seen] == ["om_f1", "om_i1"]
    assert {"om_f1", "om_i1"} <= seen[0][1]
    content = user_input(relay.requests[0])
    assert {"type": "text", "text": msg("lead_in_attachments")} in content
    assert any(p.get("type") == "file_url" for p in content)
    assert any(p.get("type") == "image_url" for p in content)


def _find_ignoring_order(real):  # type: ignore[no-untyped-def]
    """测试里 @ 那条先建（id 更小）：按「比它晚建的附件消息」改写成在它之前。"""

    async def find(session, event):  # type: ignore[no-untyped-def]
        shifted = InboundEvent(
            id=10**12,
            bot_id=event.bot_id,
            platform=event.platform,
            platform_msg_id=event.platform_msg_id,
            kind=event.kind,
            chat_type=event.chat_type,
            chat_id=event.chat_id,
            sender_platform_user_id=event.sender_platform_user_id,
            payload=event.payload,
            reply_context=event.reply_context,
            received_at=utcnow(),
        )
        return await real(session, shifted)

    return find
