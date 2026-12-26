"""收下一条消息、开轮之前的几个判断：正文拼全、@ 着发的命令、提问卡还挂着时的新问题、
等了很久但没排过队的消息。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import interactions
from coreman.core.db.models import ChatLog, OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.core.wecom.media import MediaFetcher
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_media import FakeMedia
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_busy_merge import _age, _claim, _say
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot, user_input

# ---- 正文 ----


def _text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


async def test_every_piece_of_a_rich_message_reaches_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """富文本消息的标题和每一小段各是一个 part：后面的字一段都不能少。"""
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    parts = [_text("周报"), _text("先列订单"), _text("再列退货")]
    task = await chat_task(db_session, bot, "", parts=parts)
    await run(db_engine, task, relay)
    assert user_input(relay.requests[0]) == "周报\n先列订单\n再列退货"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.message_content == "周报\n先列订单\n再列退货"


async def test_text_after_the_picture_is_kept_when_quoting_a_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """引用一条消息、自己又发了「字 + 图 + 字」：图后面的那句才是要它做的事。"""
    key = "k" * 32
    media = FakeMedia()
    url = media.add("/shot", b"\x89PNG\r\n\x1a\n" + b"\x02" * 30, aeskey=key)
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    parts = [
        _text("看这张图"),
        {"type": "image", "ref": {"url": url, "aeskey": key}},
        _text("把红框里的数改成 73"),
        {"type": "quote", "kind": "text", "text": "昨天的库存表"},
    ]
    task = await chat_task(db_session, bot, "", parts=parts)
    ctx = build_ctx(
        db_engine,
        task,
        relay_client_factory=lambda _r: relay.client(),
        media_fetcher=MediaFetcher(media.client()),
    )
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    (sent, picture) = user_input(relay.requests[0])
    assert "昨天的库存表" in sent["text"]
    assert sent["text"].endswith("看这张图\n把红框里的数改成 73")
    assert picture["type"] == "image_url"


# ---- 命令 ----


async def test_mentioned_reset_in_a_group_starts_over(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """企微群里的「@员工 重置」带着员工的名字，网关认不出是命令，走到对话这条路上才处理：
    不进模型，会话真的清掉，之后的消息在新会话里答。"""
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    group = {"chat_type": "group", "chat_id": "g1"}
    await run(db_engine, await chat_task(db_session, bot, "@销售 周五发版", **group), relay)

    reset = await chat_task(db_session, bot, "@销售 重置", **group)
    await run(db_engine, reset, relay)
    assert (await stream_of(db_session, reset.id)).final_text == msg("session_reset_ok")
    assert len(relay.requests) == 1

    await run(db_engine, await chat_task(db_session, bot, "@销售 哪天发版", **group), relay)
    before, after = relay.requests
    # 交给模型的话里没有 @ 它的那个名字，后面的字原样。
    assert (user_input(before), user_input(after)) == ("周五发版", "哪天发版")
    assert after["session_id"] != before["session_id"]


@pytest.mark.parametrize(
    ("name", "text", "reply"),
    [
        ("销售", "@销售 帮助", "help"),
        ("销售", "帮助 @销售", "help"),
        ("销售(华东)", "@销售(华东) 帮助", "help"),
        ("销售", "@销售 停止", "nothing_running"),
    ],
)
async def test_mentioned_help_and_stop_never_reach_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession, name: str, text: str, reply: str
) -> None:
    """名字写在前面、后面，或者名字里带括号，都认得出是命令。"""
    bot, _, _ = await seed_bot(db_session)
    bot.name = name
    await db_session.commit()
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, text, chat_type="group", chat_id="g1")
    await run(db_engine, task, relay)
    assert (await stream_of(db_session, task.id)).final_text == msg(reply)
    assert relay.requests == []


async def test_mentioned_stop_in_a_group_stops_only_the_senders_own_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    group = {"chat_type": "group", "chat_id": "g1"}
    mine = await chat_task(db_session, bot, "@销售 做个大报表", sender="zs", **group)
    theirs = await chat_task(db_session, bot, "@销售 查库存", sender="ls", **group)
    stop = await chat_task(db_session, bot, "@销售 停止", sender="zs", **group)
    relay = FakeRelay("normal")
    # 没认出是命令的话会去等前两条做完，等一分半：早点报错。
    async with asyncio.timeout(15):
        await run(db_engine, stop, relay)

    assert relay.requests == []
    # 回执也说清楚：别人的还在继续。
    assert (await stream_of(db_session, stop.id)).final_text == msg("stopped_own")
    await db_session.refresh(mine)
    await db_session.refresh(theirs)
    assert mine.cancel_reason == "user_stop"
    assert theirs.cancel_requested_at is None


# ---- 提问卡还挂着 ----


@pytest.mark.parametrize("time_left", [False, True])
async def test_a_new_question_is_not_taken_as_the_answer_of_an_open_card(
    db_engine: AsyncEngine, db_session: AsyncSession, time_left: bool
) -> None:
    """没点「其他」就不等文字，接着发的是新问题，照常回答；卡片留着，之后还能点。等不等只看
    `waiting_for_text`，旁边记着的开始时间不作数。"""
    bot, _, _ = await seed_bot(db_session)
    question = {
        "question": "用哪个？",
        "header": "",
        "options": [{"label": "A", "description": ""}],
        "multiSelect": False,
    }
    state = {
        "questions": [question],
        "answers": [],
        "current_index": 0,
        "waiting_for_text": False,
        "waiting_since": datetime.now(UTC).isoformat() if time_left else None,
        "context": {"chat_id": "zs", "chat_type": "single"},
    }
    card = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind=interactions.KIND_CHOICE,
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state=state,
        task_id_prefix="choice@sales_bot@zs@1x",
    )
    await db_session.commit()
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, "另外，昨天订单多少")
    await run(db_engine, task, relay)

    assert [user_input(body) for body in relay.requests] == ["另外，昨天订单多少"]
    assert "你好，世界" in ((await stream_of(db_session, task.id)).final_text or "")
    await db_session.refresh(card)
    assert (card.status, card.state) == ("open", state)
    submitted = select(Task.id).where(Task.kind == "choice_submit")
    assert await db_session.scalar(submitted) is None


# ---- 等了很久 ----


async def test_a_message_that_never_queued_behind_another_is_answered_however_late(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """「还要处理吗」只问排在上一条后面、等太久的消息。平台自己来晚了（发布、积压）的头一条
    直接答，不能再要用户点一次。"""
    bot, _, _ = await seed_bot(db_session)
    late = await _say(db_session, bot, "昨天订单多少")
    await _age(db_session, late, 25)
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == late.id
    relay = FakeRelay("normal")
    await run(db_engine, claimed, relay)

    assert len(relay.requests) == 1
    done = await tasks.get(db_session, late.id)
    assert done is not None and done.status == "succeeded"
    sent = list(await db_session.scalars(select(OutboxItem)))
    assert not [item.payload for item in sent if "stale_hold" in item.dedupe_key]
