"""同一个会话、话题或选择题的状态同时有两处来改：各改各的不丢，只该成一次的只成一次。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import keys, sealed
from coreman.core.bus import tasks
from coreman.core.chat import interactions, sessions, topics
from coreman.core.db.models import ChatSession, InteractionState
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_assistant_sealed_interactions import QUESTIONS, _open
from tests.integration.test_chat_sessions import _bot, _handoff_row, _handoff_turn, _session
from tests.integration.test_feishu_topics import (
    TOPIC,
    _feishu_bot,
    _main_session,
    _refresh,
    _say,
    _topic_session,
)

# ---- 选择题 ----------------------------------------------------------------------


@pytest.mark.usefixtures("assistant_master")
async def test_two_changes_to_an_assistants_question_both_stay(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """个人助理的题目是密文，要整块取出再写回：两处同时各记一样，两样都在。"""
    bot, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    row = await _open(db_session, bot)
    async with uncommitted(db_engine) as click:
        await interactions.patch_state(click, row.id, {"answers": ["甲"]}, bot_id=bot.id)
        await alongside(
            db_engine,
            click,
            lambda session: interactions.patch_state(
                session, row.id, {"waiting_for_text": True}, bot_id=bot.id
            ),
        )
    found = await interactions.find_by_prefix(db_session, bot_id=bot.id, task_id_prefix="ask1")
    assert found is not None
    assert (found.state["answers"], found.state["waiting_for_text"]) == (["甲"], True)
    assert found.state["questions"] == QUESTIONS


async def test_a_question_submitted_at_the_deadline_does_not_expire(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """到点那一刻正在提交、以及早就提交的都算提交了；只有到点没人答的那条过期。"""
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    ids = {}
    for scope, left in (("submitting", -1), ("submitted", -1), ("unanswered", -1), ("not_yet", 60)):
        state = await interactions.open_state(
            db_session,
            bot_id=bot.id,
            kind="choice",
            scope_key=scope,
            state={},
            expires_at=now + timedelta(seconds=left),
        )
        ids[scope] = state.id
    assert await interactions.set_status(db_session, ids["submitted"], "submitted")
    await db_session.commit()
    async with uncommitted(db_engine) as click:
        assert await interactions.set_status(click, ids["submitting"], "submitted")
        expired, _ = await alongside(
            db_engine, click, lambda session: interactions.expire_due(session, now)
        )
    assert expired == 1
    rows = await db_session.execute(select(InteractionState.scope_key, InteractionState.status))
    assert dict(rows.tuples().all()) == {
        "submitting": "submitted",
        "submitted": "submitted",
        "unanswered": "expired",
        "not_yet": "open",
    }


# ---- 会话 ------------------------------------------------------------------------


async def test_only_one_of_two_turns_says_the_model_was_switched(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一会话的两轮同时收尾：换了模型这句话只有先到的那轮说。"""
    bot = await _bot(db_session)
    await _session(db_session, bot)
    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
    await db_session.commit()

    async def take(session: AsyncSession) -> str | None:
        return await sessions.take_switch_notice(session, bot_id=bot.id, session_key="g1")

    async with uncommitted(db_engine) as turn:
        assert await take(turn) == "codex/demo"
        second, _ = await alongside(db_engine, turn, take)
    assert second is None


async def test_a_late_failed_summary_does_not_erase_the_one_being_saved(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """接续摘要一处写成了还没提交、另一处报没写成：写成的留下。"""
    bot = await _bot(db_session)
    behind = (await _handoff_turn(db_session, bot, "claude")).relay_session_id
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    current = (await _handoff_row(db_session, bot)).relay_session_id

    async def note(session: AsyncSession, summary: str | None) -> bool:
        return await sessions.note_handoff(
            session,
            bot_id=bot.id,
            session_key="a",
            relay_session_id=current,
            target=behind,
            summary=summary,
        )

    async with uncommitted(db_engine) as writer:
        assert await note(writer, "摘要一")
        noted, _ = await alongside(db_engine, writer, lambda session: note(session, None))
    assert noted is False
    assert sessions.handoff_of(await _handoff_row(db_session, bot)) == "摘要一"


# ---- 群里的话题 ------------------------------------------------------------------


async def test_choosing_keeps_the_session_the_topic_already_has(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """话题刚有了自己的会话，选择才落下来：沿用那个会话，不报错，也不把已聊的换掉。"""
    bot = await _feishu_bot(db_session)
    main = await _main_session(db_session, bot)
    async with uncommitted(db_engine) as turn:
        opened = await sessions.get_or_create(
            turn,
            bot_id=bot.id,
            session_key=TOPIC,
            backend="claude",
            ttl_hours=72,
            speaker_user_id=None,
        )
        await alongside(
            db_engine, turn, lambda session: topics.choose(session, bot.id, TOPIC, fork=True)
        )
    row = await _topic_session(db_session, bot)
    assert row is not None
    assert (row.relay_session_id, row.forked_from) == (opened.relay_session_id, None)
    kept = set(await db_session.scalars(select(ChatSession.relay_session_id)))
    assert kept == {main.relay_session_id, opened.relay_session_id}


async def test_a_topic_whose_held_message_was_just_dropped_is_asked_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """挂起的那条刚被取消，话题里又来一条：它就是第一条，照样问要不要接着群里聊，不替他选。"""
    bot = await _feishu_bot(db_session)
    await _main_session(db_session, bot)
    held = await _say(db_session, bot, "话题里的问题")
    assert held is not None and held.payload["topic_hold"] is True
    held_id: int = held.id

    async def say_again(session: AsyncSession) -> int:
        task = await _say(session, bot, "换个问法")
        assert task is not None
        return task.id

    async with uncommitted(db_engine) as other:
        await tasks.finish(other, held_id, status="cancelled")
        again_id, _ = await alongside(db_engine, other, say_again)
    again = await tasks.get(db_session, again_id)
    assert again is not None and again.payload.get("topic_hold") is True
    assert await _topic_session(db_session, bot) is None
    assert (await _refresh(db_session, held)).status == "cancelled"
