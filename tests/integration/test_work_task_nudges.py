"""不靠模型的提醒：「等你处理」消息流卡片（一天没回再来一次）、任务群每日进展。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import outbox
from coreman.core.db.models import OutboxItem
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import nudges, progress
from tests.integration.test_work_task_group_create import BASE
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


async def test_pending_feed_once_a_day_and_questions_stay_in_the_group(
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
    assert await nudges.pending_tick(db_session, now + timedelta(days=1, minutes=1)) == 1
    items = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("pending-feed:%"))
        )
    )
    first, again = (i.payload["_pending_feed"] for i in items)
    assert first["user"] == "ou_bob" and first["message_id"] == "om_progress"
    assert first["again"] is False and again["again"] is True


async def test_daily_progress_only_in_the_morning_and_only_when_something_moved(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改退货页面", "brief": "b", "assignee": {"type": "bot", "id": str(staff[0].id)}},
    )
    assert made.get("code"), made
    await db_session.flush()
    ten = datetime(2026, 12, 3, 2, 5, tzinfo=UTC)  # 北京时间 10:05
    assert await nudges.daily_tick(db_session, ten - timedelta(hours=1), BASE) == 0
    card = await nudges.daily_card(db_session, row, utcnow() - timedelta(days=1), BASE)
    assert card is not None
    text = card["body"]["elements"][0]["content"]
    assert "正在做" in text and "改退货页面" in text
    # 过去一天什么都没动：不发。
    assert await nudges.daily_card(db_session, row, utcnow() + timedelta(minutes=1), BASE) is None
