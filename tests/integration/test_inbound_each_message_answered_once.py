"""平台重推同一条消息不会多做一遍、多回一句；接着来的另一条照样有自己的一份。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import Bot, ChatSession, InboundEvent, OutboxItem, Task
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.test_background_runs import feishu_bot, make_run
from tests.integration.test_busy_merge import _claim, _held, _row, _sent
from tests.integration.test_chat_handler import run
from tests.integration.worker_helpers import seed_bot

CHAT = "oc_chat"


async def _receive(session: AsyncSession, bot: Bot, mid: str, **kw) -> Task | None:
    kind = kw.pop("kind", "message")
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind=kind,
        chat_type=kw.pop("chat_type", "group"),
        chat_id=kw.get("chat", CHAT),
        sender={"platform_user_id": kw.get("user", "ou_other"), "sender_type": "user"},
        message_id=mid,
        mentions_bot=True,
        parts=[{"type": "text", "text": kw.get("text", "看一下")}] if kind == "message" else [],
        reply_context={
            "chat_id": kw.get("chat", CHAT),
            "message_id": mid,
            "thread_id": kw.get("thread"),
        },
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message="你好，我是助手")
    return await enqueue_inbound(session, snapshot, message, lease_generation=1)


async def _main_session(session: AsyncSession, bot: Bot, chat: str) -> None:
    session.add(
        ChatSession(
            bot_id=bot.id,
            session_key=chat,
            relay_session_id=uuid.uuid4(),
            backend="claude",
            last_active_at=datetime.now(UTC),
        )
    )
    await session.commit()


@pytest.mark.parametrize(
    ("first", "second", "kind"),
    [
        ({"text": "/new"}, {"text": "/new"}, "command"),
        (
            {"kind": "enter_chat", "chat_type": "single"},
            {"kind": "enter_chat", "chat_type": "single"},
            "welcome",
        ),
        ({"thread": "omt_1"}, {"thread": "omt_2"}, "topic"),
        ({"user": "ou_li"}, {"user": "ou_wu"}, "background"),
        ({"user": "ou_li"}, {"user": "ou_li"}, "background"),
    ],
    ids=["command", "welcome", "topic", "background", "background-same-person-later"],
)
async def test_redelivery_adds_nothing_and_the_next_message_gets_its_own(
    db_session: AsyncSession, first: dict, second: dict, kind: str
) -> None:
    bot, relay = await feishu_bot(db_session)
    if kind == "background":
        await make_run(db_session, bot, relay)
    if kind == "topic":
        # 群里已经聊过，话题里第一次找它才要问接不接着群里的上下文。
        await _main_session(db_session, bot, CHAT)

    async def answered() -> list[str]:
        """哪几条消息有了自己的一份：命令看任务，其余看发给用户的那一句或那张卡。"""
        if kind == "command":
            return list(
                await db_session.scalars(
                    select(InboundEvent.platform_msg_id)
                    .join(Task, Task.inbound_event_id == InboundEvent.id)
                    .where(Task.kind == "command")
                    .order_by(Task.id)
                )
            )
        sent = list(
            await db_session.scalars(
                select(OutboxItem)
                .where(OutboxItem.kind == ("welcome" if kind == "welcome" else "send"))
                .order_by(OutboxItem.id)
            )
        )
        assert kind == "welcome" or all("card" in item.payload for item in sent)
        return [item.target["message_id"] for item in sent]

    for _ in range(2):
        await _receive(db_session, bot, "om_1", **first)
        await db_session.commit()
        assert await answered() == ["om_1"]
    # 前一条已经有了着落：同一个人再发，不算「连发几条只发一张卡」。
    await db_session.execute(update(Task).values(status="succeeded"))
    await db_session.commit()
    for _ in range(2):
        await _receive(db_session, bot, "om_2", **second)
        await db_session.commit()
        assert await answered() == ["om_1", "om_2"]


async def test_a_message_sent_right_after_dropping_the_old_one_just_runs(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """他刚点「放弃这条」、点击还没落定，新消息就到了：旧的不算在排队，新的不用再问一次。"""
    bot, _relay, _cipher = await seed_bot(db_session)
    head, _merged, relay = await _held(db_engine, db_session, bot)
    async with uncommitted(db_engine) as first:
        await tasks.finish(first, head.id, status="cancelled", error_code="user_dropped")
        newest, _waited = await meanwhile(
            db_engine,
            first,
            lambda s: _receive(s, bot, "m-new", chat="group", user="zs", text="改查本月的"),
        )
    assert newest is not None
    # 员工忙了一阵才轮到它：前面没有要等的，直接做，不发「还要处理吗」。
    await db_session.execute(
        update(InboundEvent)
        .where(InboundEvent.id == newest.inbound_event_id)
        .values(received_at=datetime.now(UTC) - timedelta(minutes=25))
    )
    await db_session.commit()
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == newest.id
    await run(db_engine, claimed, relay)
    assert len(relay.requests) == 1 and "改查本月的" in _sent(relay)
    dropped = await _row(db_session, head)
    assert (dropped.status, dropped.error_code) == ("cancelled", "user_dropped")
