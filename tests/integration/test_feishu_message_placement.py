"""飞书消息进来以后归到哪一轮：私聊照常回答；接着聊过的话题直接做；引用别处的话自己排一轮。

都从飞书推来的原始事件走起，经过网关的归一化、准入和入队，和线上走的是同一条路。
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import busy_choice, topics
from coreman.core.db.models import (
    Bot,
    ChatSession,
    GroupObserveState,
    InboundEvent,
    OutboxItem,
    RuntimeNode,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_feishu.inbound import normalize_event
from coreman.runtime.gateway_feishu.reply_buttons import admit
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_busy_merge import _claim, _done, _row
from tests.integration.test_chat_allowlist_scope import _bot_like
from tests.integration.test_chat_handler import run, stream_of
from tests.integration.test_feishu_quote import _delivered_card
from tests.integration.test_feishu_topics import CHAT, THREAD, TOPIC, _click, _main_session
from tests.integration.worker_helpers import seed_bot, user_input
from tests.unit.test_feishu_inbound import KW, RAW


async def _feishu_bot(session: AsyncSession, *, steer: bool = False) -> Bot:
    bot, relay, _cipher = await seed_bot(session)
    bot.platform = "feishu"
    if steer:
        node = await session.get(RuntimeNode, relay.runtime_node_id)
        assert node is not None
        able = {"turn_steer_v1": True, "turn_steer_media_v1": True}
        node.capabilities = {**node.capabilities, "claude": able}
    await session.commit()
    return bot


async def _receive(
    session: AsyncSession,
    bot: Bot,
    text: str,
    *,
    user: str = "zs",
    private: bool = False,
    thread: str | None = None,
    quoting: str | None = None,
    observe: bool = False,
) -> Task | None:
    """飞书推来一条消息；返回它排上的对话任务，只记账没排上的返回 None。"""
    raw = copy.deepcopy(RAW)
    mid = f"om_{uuid.uuid4().hex}"
    raw["event"]["sender"]["sender_id"] = {"user_id": user, "open_id": f"ou_{user}"}
    raw["event"]["message"].update(
        message_id=mid,
        chat_id=f"oc_{user}" if private else CHAT,
        chat_type="p2p" if private else "group",
        content=json.dumps({"text": text if private else f"@_user_1 {text}"}),
        thread_id=thread,
        parent_id=quoting,
        # 话题里 root_id 一直是话题的第一条，不是他引用的那条。
        root_id="om_topic_root" if thread else quoting,
    )
    if private:
        raw["event"]["message"].pop("mentions")
    message = normalize_event(raw, **{**KW, "bot_id": bot.id}, allow_bot=True, observe=observe)
    assert message is not None
    info = SimpleNamespace(
        id=bot.id, bot_key=bot.bot_key, welcome_message=None, observe=observe, dispatch_live=False
    )
    await admit(session, info, message, lease_generation=1)
    await session.commit()
    task: Task | None = await session.scalar(
        select(Task)
        .join(InboundEvent, InboundEvent.id == Task.inbound_event_id)
        .where(InboundEvent.platform_msg_id == mid, Task.kind == "chat")
    )
    return task


async def _topic_cards(session: AsyncSession) -> int:
    keys = await session.scalars(
        select(OutboxItem.dedupe_key).where(OutboxItem.dedupe_key.like("%:topic"))
    )
    return len(list(keys))


async def test_a_bot_that_listens_in_groups_still_answers_private_messages(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _feishu_bot(db_session)
    bot.group_observe = "on"
    await db_session.commit()
    task = await _receive(db_session, bot, "昨天有多少订单", private=True, observe=True)
    assert task is not None and task.session_key == "oc_zs"
    # 旁听的账只记群里的，私聊不排「要不要开口」的判断。
    assert await db_session.scalar(select(GroupObserveState)) is None
    assert await db_session.scalar(select(Task).where(Task.kind == "group_observe")) is None

    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == task.id
    relay = FakeRelay("normal")
    await asyncio.wait_for(run(db_engine, claimed, relay), 20)
    assert user_input(relay.requests[0]) == "昨天有多少订单"
    reply = await stream_of(db_session, task.id)
    assert reply.is_complete and "你好，世界" in (reply.final_text or "")


async def test_a_topic_already_talked_in_is_not_asked_about_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """上一条已经答完、没有别的在排队：这时只靠「话题已有会话」才知道不用再问。"""
    bot = await _feishu_bot(db_session)
    await _main_session(db_session, bot)
    first = await _receive(db_session, bot, "话题里的问题", thread=THREAD)
    assert first is not None and first.payload["topic_hold"] is True
    await _click(db_engine, db_session, bot, first, topics.NEW)
    relay = FakeRelay("normal")
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == first.id
    await asyncio.wait_for(run(db_engine, claimed, relay), 20)
    assert (await _row(db_session, first)).status == "succeeded"
    assert await _topic_cards(db_session) == 1

    again = await _receive(db_session, bot, "接着问", thread=THREAD)
    assert again is not None and again.session_key == TOPIC
    assert "topic_hold" not in again.payload and again.run_after <= datetime.now(UTC)
    assert await _topic_cards(db_session) == 1
    # 马上就能做，接着同一段会话。
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == again.id
    await asyncio.wait_for(run(db_engine, claimed, relay), 20)
    assert relay.requests[1]["session_id"] == relay.requests[0]["session_id"]


@pytest.mark.parametrize("started", [False, True], ids=["still-queued", "being-answered"])
async def test_a_topic_with_an_unanswered_message_is_not_asked_about(
    db_session: AsyncSession, started: bool
) -> None:
    """话题里先问的那条没问过要不要接群里的上下文（当时群里还没聊过），它没答完之前再来一条：
    照常排在后面。挂起来再问一次的话，同一个话题里两条的上下文就对不上了。"""
    bot = await _feishu_bot(db_session)
    first = await _receive(db_session, bot, "话题里的问题", thread=THREAD)
    assert first is not None and "topic_hold" not in first.payload
    if started:
        claimed = await _claim(db_session)
        assert claimed is not None and claimed.id == first.id
    await _main_session(db_session, bot)
    assert await db_session.get(ChatSession, (bot.id, TOPIC)) is None

    second = await _receive(db_session, bot, "补充一句", thread=THREAD)
    assert second is not None and second.session_key == TOPIC
    assert "topic_hold" not in second.payload and second.run_after <= datetime.now(UTC)
    assert await _topic_cards(db_session) == 0
    if not started:
        claimed = await _claim(db_session)
        assert claimed is not None and claimed.id == first.id
    # 前一条做完，马上轮到它，不用等五分钟。
    assert await _claim(db_session) is None
    await _done(db_session, first)
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == second.id


@pytest.mark.parametrize("elsewhere", ["another-topic", "another-bot", "long-finished"])
async def test_only_an_unanswered_message_in_this_very_topic_skips_the_question(
    db_session: AsyncSession, elsewhere: str
) -> None:
    """别的话题、别的机器人手上的消息，和这个话题里早就做完的，都不算「还没答完」：照样先问他。
    不问就从空会话开始，他以为它知道群里聊过什么。"""
    bot = await _feishu_bot(db_session)
    asked = await _bot_like(db_session, bot, "other-bot", []) if elsewhere == "another-bot" else bot
    thread = "omt_another" if elsewhere == "another-topic" else THREAD
    earlier = await _receive(db_session, asked, "先前的问题", thread=thread)
    assert earlier is not None and "topic_hold" not in earlier.payload
    if elsewhere == "long-finished":
        claimed = await _claim(db_session)
        assert claimed is not None and claimed.id == earlier.id
        await _done(db_session, earlier)
    await _main_session(db_session, bot)

    task = await _receive(db_session, bot, "话题里的问题", thread=THREAD)
    assert task is not None and task.payload["topic_hold"] is True
    assert task.run_after > datetime.now(UTC)
    assert await _topic_cards(db_session) == 1


@pytest.mark.parametrize(
    ("quoted", "joins"),
    [
        ("om_answer_here", True),
        ("om_colleague", True),
        ("om_answer_in_group", False),
        ("om_notice", False),
        ("om_answer_of_other_bot", False),
    ],
)
async def test_quoting_something_from_another_talk_gets_a_turn_of_its_own(
    db_session: AsyncSession, quoted: str, joins: bool
) -> None:
    """它正在话题里做这个人的事，他又引用一条消息说话：引用的是这段对话里的，可以补进正在做的这一轮；
    引用的是它在群主聊天区的回答、它发的通知、别的机器人的回答，说的就不是这件事，自己排一轮。"""
    bot = await _feishu_bot(db_session, steer=True)
    other = await _bot_like(db_session, bot, "other-bot", [])
    for owner, message_id, key in (
        (bot, "om_answer_here", TOPIC),
        (bot, "om_answer_in_group", CHAT),
        (other, "om_answer_of_other_bot", TOPIC),
    ):
        await _delivered_card(
            db_session, bot_id=owner.id, message_id=message_id, chat_id=key, final_text="查好了"
        )
    db_session.add(
        OutboxItem(
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="daily-notice",
            target={"chat_id": CHAT},
            payload={"text": "今天的通知", "_feishu_message_id": "om_notice"},
            status="sent",
        )
    )
    db_session.add(
        InboundEvent(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id="om_colleague",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id="ls",
            payload={},
            reply_context={},
        )
    )
    await db_session.commit()
    running = await _receive(db_session, bot, "查订单", thread=THREAD)
    assert running is not None
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == running.id

    said = await _receive(db_session, bot, "这个再细一点", thread=THREAD, quoting=quoted)
    assert said is not None
    cards = [
        item.payload["card"]
        for item in await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
        if "card" in item.payload
    ]
    if joins:
        # 选择卡上有「现在就告诉它」，他点了才送进去。
        assert said.payload["steerable"] is True
        assert busy_choice.STEER in json.dumps(cards)
        return
    assert "steerable" not in said.payload
    assert busy_choice.STEER not in json.dumps(cards)
    assert [card["task_id"] for card in cards] == [busy_choice.card_task_id(said.id)]
    assert cards[0]["header"]["title"]["content"] == msg("busy_title")
    await _done(db_session, running)
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    assert claimed is not None and claimed.id == said.id
