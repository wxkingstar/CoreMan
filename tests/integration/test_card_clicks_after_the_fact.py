"""点卡片时情况已经变了：卡上的文字要照实说，不能把没发生的说成发生了。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import quiet_notice, stream_stop, topics
from coreman.core.db.models import ChatSession, InboundEvent
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.stream_stop import handle as handle_stop
from tests.integration.test_background_runs import (
    OWNER,
    feishu_bot,
    feishu_task,
    make_run,
    outbox_items,
    system_task,
    with_delivery,
)
from tests.integration.test_feishu_topics import (
    CHAT,
    _feishu_bot,
    _main_session,
    _refresh,
    _topic_session,
)
from tests.integration.test_feishu_topics import _click as click_topic
from tests.integration.test_feishu_topics import _say as say_in_topic
from tests.integration.test_quiet_notice import _click as click_quiet
from tests.integration.test_quiet_notice import _running as running_turn
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _someone_waits_on_a_lock(engine: AsyncEngine) -> None:
    async with make_session_factory(engine)() as probe, asyncio.timeout(5):
        while not await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ):
            await probe.rollback()
            await asyncio.sleep(0.01)


# ---- 「很久没有新进展」提醒卡 ---------------------------------------------------------


async def test_stopping_with_nothing_queued_does_not_promise_a_next_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """后面没有排着的消息：只说停下了，不说「马上处理你后面发的消息」。"""
    bot, _, _ = await seed_bot(db_session)
    task = await running_turn(db_session, bot)
    card = await click_quiet(db_engine, db_session, bot, task, quiet_notice.STOP)
    assert card is not None
    assert card["main_title"]["title"] == msg("quiet_stopped_title")
    assert card["sub_title_text"] == msg("quiet_stopped_desc")
    await db_session.refresh(task)
    assert task.cancel_reason == "user_stop"


async def test_a_turn_that_ends_just_as_it_is_stopped_is_not_shown_as_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """点停下的同时那一轮正好写完：以写完的为准，卡片说它已经结束。"""
    bot, _, _ = await seed_bot(db_session)
    task = await running_turn(db_session, bot)
    async with make_session_factory(db_engine)() as turn:
        await tasks.finish(turn, task.id, status="succeeded")  # 写完了，还没提交
        click = asyncio.create_task(
            click_quiet(db_engine, db_session, bot, task, quiet_notice.STOP)
        )
        await _someone_waits_on_a_lock(db_engine)
        await turn.commit()
        card = await asyncio.wait_for(click, 10)
    assert card is not None and card["main_title"]["title"] == msg("quiet_late_title")
    await db_session.refresh(task)
    assert task.status == "succeeded" and task.cancel_requested_at is None


async def test_an_unknown_choice_on_the_notice_leaves_the_turn_alone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await running_turn(db_session, bot)
    assert await click_quiet(db_engine, db_session, bot, task, "quiet_other") is None
    await db_session.refresh(task)
    assert task.status == "running" and task.cancel_requested_at is None


# ---- 流式卡片的「停止」 ---------------------------------------------------------------


@pytest.mark.parametrize("ended", ["finished", "stopped"])
async def test_stop_on_a_turn_that_is_already_over_asks_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, ended: str
) -> None:
    """这一轮已经结束或已经停过，后台任务还在跑：不再弹「会连带停掉后台任务」的确认卡。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    target = await feishu_task(db_session, bot, "进展如何", chat_type="group")
    target.payload = {**target.payload, "live_join": run.id}
    if ended == "stopped":
        target.cancel_requested_at, target.cancel_reason = datetime.now(UTC), "timeout"
    await db_session.commit()
    await with_delivery(db_session, target, "om_turn")
    if ended == "finished":
        await tasks.finish(db_session, target.id, status="succeeded")
        await db_session.commit()
    click = await system_task(db_session, bot, "card_action", {"platform_user_id": OWNER})
    ctx = build_ctx(db_engine, click)
    inbound = InboundEvent(chat_id="oc_chat", reply_context={"message_id": "om_turn"})
    action = {"task_id": stream_stop.card_task_id(target.id), "level": ""}
    async with ctx.session_factory() as session:
        assert await handle_stop(session, ctx, bot, inbound, action) == "late"
        await session.commit()
    assert await outbox_items(db_session) == []


# ---- 话题要不要继承群主会话 -------------------------------------------------------------


async def test_carrying_on_a_group_conversation_that_is_gone_says_it_starts_over(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """选卡片的时候群里的会话已经清掉了：照实说只能从头聊，消息照样放行处理。"""
    bot = await _feishu_bot(db_session)
    await _main_session(db_session, bot)
    task = await say_in_topic(db_session, bot, "话题里的问题")
    assert task is not None and task.payload["topic_hold"] is True
    await db_session.execute(delete(ChatSession).where(ChatSession.session_key == CHAT))
    await db_session.commit()
    reply = await click_topic(db_engine, db_session, bot, task, topics.FORK)
    assert reply is not None
    shown = str(reply.payload["card"])
    assert msg("topic_nomain_desc") in shown and msg("topic_new_title") in shown
    assert msg("topic_fork_title") not in shown and msg("topic_fork_desc") not in shown
    assert await _topic_session(db_session, bot) is None
    released = await _refresh(db_session, task)
    assert "topic_hold" not in released.payload and released.run_after <= datetime.now(UTC)
