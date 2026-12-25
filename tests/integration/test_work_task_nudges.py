"""不靠模型的提醒：「等你处理」消息流卡片，一个问题一次。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import outbox
from coreman.core.db.models import OutboxItem
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import nudges, progress
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use


async def _progress_card_sent(db_session, row) -> None:
    """群里的进展卡发出去了（网关写回消息 ID）。"""
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == progress._key(row))
    )
    if item is None:
        item = await outbox.add(
            db_session,
            bot_id=row.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=progress._key(row),
            target={"chat_id": row.chat_id},
            payload={"card": {}},
        )
    item.payload = {**item.payload, "_feishu_message_id": "om_progress"}
    await db_session.flush()


async def test_pending_feed_once_per_question_and_questions_stay_in_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "退货口径按哪个？",
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(bob.id),
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(
        select(nudges.WorkTask).where(nudges.WorkTask.code == asked["code"])
    )
    # bob 没在群里说过话，但群是调度员建的：问题照样画在群里，不私聊。
    assert await progress.shows_ask(db_session, question, bob.id)
    await _progress_card_sent(db_session, row)
    now = utcnow()
    assert await nudges.pending_tick(db_session, now) == 1
    assert await nudges.pending_tick(db_session, now + timedelta(hours=3)) == 0
    assert await nudges.pending_tick(db_session, now + timedelta(days=1, minutes=1)) == 0
    items = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed:%"))
        )
    )
    (first,) = (i.payload["_pending_feed"] for i in items)
    assert first["user"] == "ou_bob" and first["message_id"] == "om_progress"


async def test_pending_feed_is_cleared_once_nobody_waits_on_that_person(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """问题答过了（或事情结束了）：这个群里已经没有在等他的事，那张「等你处理」删掉。"""
    from coreman.core import feishu_open

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "退货口径按哪个？",
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(bob.id),
        },
    )
    await _progress_card_sent(db_session, row)
    now = utcnow()
    assert await nudges.pending_tick(db_session, now) == 1
    feed = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed:%"))
    )
    feed.status = "sent"
    question = await db_session.scalar(
        select(nudges.WorkTask).where(nudges.WorkTask.code == asked["code"])
    )
    # 还在等他：不删。
    await nudges.pending_tick(db_session, now + timedelta(minutes=1))
    assert (
        await db_session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed-clear:%"))
        )
        is None
    )
    question.status, question.ask = "done", None
    await db_session.flush()
    await nudges.pending_tick(db_session, now + timedelta(minutes=2))
    (clear,) = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed-clear:%"))
        )
    )
    assert clear.payload["_feed_delete"] == {
        "biz": feishu_open.chat_biz(row.chat_id),
        "user": "ou_bob",
    }
    # 再来一轮不重复删。
    await nudges.pending_tick(db_session, now + timedelta(minutes=3))
    cleared = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed-clear:%"))
    )
    assert len(list(cleared)) == 1


@pytest.mark.parametrize("write_card", [True, False])
async def test_a_write_waiting_for_its_card_points_to_that_card(
    db_session, monkeypatch: pytest.MonkeyPatch, write_card: bool
):
    """停在等写操作确认卡：在群里回复不算，进展卡写明在确认卡上点；也不出「等你处理」把他引到没有
    按钮的进展卡上（确认卡自己有提醒）。别的等人处理照旧。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.status, row.ask = "waiting", None
    row.waiting_on = {
        "kind": "human",
        "user_id": str(bob.id),
        "human_text": "等bob在确认卡上确认这一轮的写操作，点了才执行",
        **({"write_card": True} if write_card else {}),
    }
    await _progress_card_sent(db_session, row)
    shown = await progress.render(db_session, row, "https://e.example.com")
    assert ("（请在确认卡上点）" in str(shown.card)) is write_card
    assert ("在群里回复就行" in str(shown.card)) is not write_card
    assert await nudges.pending_tick(db_session, utcnow()) == (0 if write_card else 1)


async def test_confirm_feed_cards_left_for_a_day_are_removed(db_session, monkeypatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    now = utcnow()
    item = await outbox.add(
        db_session,
        bot_id=row.dispatcher_bot_id,
        platform="feishu",
        kind="send",
        dedupe_key="confirm-card-1",
        target={"chat_id": "oc_private"},
        payload={"card": {}, "_feed": {"biz": "biz-1", "user": "ou_alice"}},
    )
    item.status = "sent"
    item.created_at = now - timedelta(hours=1)
    await db_session.flush()
    await nudges.pending_tick(db_session, now)
    assert (
        await db_session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("confirm-feed-ttl:%"))
        )
        is None
    )
    await nudges.pending_tick(db_session, now + timedelta(hours=24))
    (gone,) = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("confirm-feed-ttl:%"))
        )
    )
    assert gone.payload["_feed_delete"] == {"biz": "biz-1", "user": "ou_alice"}
    await db_session.refresh(item)
    assert "_feed" not in item.payload
