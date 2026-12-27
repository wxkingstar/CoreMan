"""旁听的员工：群里说「安静」就真的不插话，说「可以说话了」恢复；读卡片太慢时不耽误判断。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.bus import instances, tasks
from coreman.core.chat import group_observe
from coreman.core.db.models import GroupObserveDecision, GroupObserveState, Task, TaskStream
from coreman.core.i18n.messages import msg
from coreman.core.platforms.feishu_content import UPGRADE_PLACEHOLDER
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_group_observe import (
    CARD_2,
    CHAT,
    FakeDecider,
    api_card,
    observing_bot,
    quiet_down,
    run_observe,
    say,
    say_card,
    tasks_of,
    with_feishu_app,
)
from tests.integration.worker_helpers import build_ctx


async def run_chat(db_engine, session, turn):
    """跑一轮对话，返回（回在群里的话，运行时收到的请求）。"""
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, turn, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    stream = await session.scalar(select(TaskStream).where(TaskStream.task_id == turn.id))
    done = await session.get(Task, turn.id, populate_existing=True)
    assert done.status == "succeeded", (done.error_code, done.error_message)
    return stream.final_text, relay.requests


async def tell(db_engine, session, bot, mid, text):
    """有人在群里 @ 它说一句，跑完那一轮。"""
    await say(session, bot, mid, text, mentions_bot=True)
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await session.commit()
    turn = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert turn is not None and turn.kind == "chat"
    return await run_chat(db_engine, session, turn)


async def judge(db_engine, session, bot, mid, text, decider):
    """群里又有人说话、安静了一会儿之后，到点判断这一批。"""
    await say(session, bot, mid, text)
    observe = (await tasks_of(session, bot, "group_observe"))[-1]
    await quiet_down(session, bot)
    return await run_observe(db_engine, session, observe, decider)


async def state_of(session, bot):
    return await session.get(GroupObserveState, (bot.id, CHAT), populate_existing=True)


async def outcomes(session):
    rows = await session.scalars(select(GroupObserveDecision).order_by(GroupObserveDecision.id))
    return [row.outcome for row in rows]


async def test_quiet_word_silences_interjections_until_told_to_speak(db_engine, db_session):
    bot = await observing_bot(db_session)
    before = datetime.now(UTC)
    said, requests = await tell(db_engine, db_session, bot, "om1", "@销售 安静")
    # 平台自己回执，不交给模型。
    assert said == msg("observe_muted") and requests == []
    until = (await state_of(db_session, bot)).muted_until
    assert before + timedelta(hours=2) <= until <= datetime.now(UTC) + timedelta(hours=2)

    decider = FakeDecider(0.9)
    turns = len(await tasks_of(db_session, bot, "chat"))
    done = await judge(db_engine, db_session, bot, "om2", "上周退货率多少？", decider)
    assert done.result == {"skipped": "muted"} and decider.calls == []
    assert await outcomes(db_session) == ["muted"]
    assert len(await tasks_of(db_session, bot, "chat")) == turns

    said, requests = await tell(db_engine, db_session, bot, "om3", "@销售 可以说话了")
    assert said == msg("observe_unmuted") and requests == []
    assert (await state_of(db_session, bot)).muted_until is None
    done = await judge(db_engine, db_session, bot, "om4", "那上上周呢？", decider)
    assert done.result["outcome"] == "interject" and len(decider.calls) == 1
    turn = (await tasks_of(db_session, bot, "chat"))[-1]
    assert turn.payload["origin"] == "observe" and turn.status == "queued"


async def test_quiet_wears_off_by_itself(db_engine, db_session):
    bot = await observing_bot(db_session)
    await tell(db_engine, db_session, bot, "om1", "@销售 安静")
    await db_session.execute(
        update(GroupObserveState).values(muted_until=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()
    decider = FakeDecider(0.9)
    done = await judge(db_engine, db_session, bot, "om2", "上周退货率多少？", decider)
    assert done.result["outcome"] == "interject" and len(decider.calls) == 1


@pytest.mark.parametrize(
    ("mode", "chat_type"), [("off", "group"), ("on", "single")], ids=["not_observing", "private"]
)
async def test_quiet_word_is_ordinary_chat_where_nobody_is_listening_in(
    db_engine, db_session, mode, chat_type
):
    """没开旁听，或是在私聊里：没有插话可静，这句话照常交给模型。"""
    bot = await observing_bot(db_session, mode=mode)
    turn = await chat_task(db_session, bot, "安静", sender="u1", chat_type=chat_type, chat_id=CHAT)
    said, requests = await run_chat(db_engine, db_session, turn)
    assert len(requests) == 1 and msg("observe_muted") not in said
    assert await state_of(db_session, bot) is None


async def test_a_card_feishu_is_slow_to_return_does_not_lose_the_batch(
    db_engine, db_session, monkeypatch
):
    """有张卡片一直没回来：到点放弃，它留着占位，读到了的照用，照常判断，连接也收掉。"""
    group_observe._CARDS.clear()
    asked, opened = [], []

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        mid = request.url.path.rsplit("/", 1)[1]
        asked.append(mid)
        if mid == "om_quick":
            return httpx.Response(200, json={"code": 0, "data": {"items": [api_card(mid, CARD_2)]}})
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    real = httpx.AsyncClient

    def client(**kw):
        opened.append(real(**kw, transport=httpx.MockTransport(answer)))
        return opened[-1]

    bot = await with_feishu_app(db_session, await observing_bot(db_session))
    await say_card(db_session, bot, "om_quick")
    await say_card(db_session, bot, "om_slow")
    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(group_observe, "CARD_READ_TIMEOUT_SECONDS", 0.5)
    decider = FakeDecider(0.9)
    done = await judge(db_engine, db_session, bot, "om1", "这个字段你们那边怎么定的？", decider)
    assert sorted(asked) == ["om_quick", "om_slow"]
    assert done.status == "succeeded" and done.result["outcome"] == "interject"
    texts = [m["text"] for m in decider.calls[0]["recent_messages"]]
    assert texts == ["接口对齐\nsku_id 用字符串", UPGRADE_PLACEHOLDER, "这个字段你们那边怎么定的？"]
    assert opened and all(http.is_closed for http in opened)
