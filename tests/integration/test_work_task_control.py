"""进展卡上的暂停 / 继续推进；问题卡上的「该问别人」。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, Task, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import patrol, progress
from coreman.runtime.worker import work_task_control_cards
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use


async def _click(db_session, bot, cipher, row, user: str, verb: str) -> str:
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="group",
        chat_id=row.chat_id,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": row.chat_id, "message_id": "om_progress"},
    )
    db_session.add(inbound)
    await db_session.flush()
    ctx = SimpleNamespace(
        public_base_url=BASE,
        cipher=cipher,
        task=SimpleNamespace(kind="card_action", status="running", cancel_requested_at=None),
    )
    action = {
        "task_id": f"personal:{row.id}",
        "event_key": progress.CONTROL_EVENT,
        "level": verb,
    }
    out = await work_task_control_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    return out


async def test_pause_and_resume_from_the_progress_card(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改页面", "brief": "b", "assignee": {"type": "bot", "id": str(staff[0].id)}},
    )
    assert made.get("code"), made
    rendered = await progress.render(db_session, row, BASE)
    assert "暂停" in json.dumps(rendered.card, ensure_ascii=False)

    assert await _click(db_session, lead, cipher, row, "carol", "pause") == "ignored"
    assert await _click(db_session, lead, cipher, row, "alice", "pause") == "work_task_paused"
    await db_session.refresh(row)
    assert progress.is_paused(row)
    live = list(
        await db_session.scalars(select(Task).where(Task.session_key == f"work:{row.code}"))
    )
    assert all(t.cancel_requested_at is not None for t in live if t.status == "queued")
    # 暂停中：巡检不叫它，卡上换成「继续推进」。
    assert await patrol.judge(db_session, row, utcnow()) is None
    rendered = await progress.render(db_session, row, BASE)
    assert "继续推进" in json.dumps(rendered.card, ensure_ascii=False)

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    await db_session.refresh(row)
    assert not progress.is_paused(row)
    newest = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    assert newest.payload.get("work_trigger") == "patrol"


async def test_questions_offer_to_forward_to_someone_else(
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
            "question": "按哪个口径？",
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(bob.id),
        },
    )
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    keys = [o["key"] for o in question.ask["options"]]
    assert keys == ["o1", "o2", "forward"]
