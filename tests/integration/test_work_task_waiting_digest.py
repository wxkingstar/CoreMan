"""每天 10 点发给被等的人的「等你处理」汇总卡，和上面的「先放着」。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, OutboxItem, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import nudges, progress, service, waiting_digest
from coreman.runtime.worker import work_task_waiting_cards
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use

TEN = datetime(2099, 12, 3, 2, 5, tzinfo=UTC)  # 北京时间 10:05


async def _ask(db_session, row, lead, turn, person, question="退货口径按哪个？") -> WorkTask:
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": question,
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(person.id),
        },
    )
    assert asked.get("code"), asked
    task = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await _age(db_session, task, 3)
    return task


async def _age(db_session, task, hours: int) -> None:
    """问了这么久了。"""
    asked_at = utcnow() - timedelta(hours=hours)
    task.ask = {**task.ask, "created_at": asked_at.isoformat()}
    await db_session.flush()


async def _cards(db_session) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("waiting-digest:%"))
        )
    )


async def _click(db_session, bot, cipher, user: str, task_id: int) -> tuple[str, str]:
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{uuid.uuid4()}",
        kind="card_action",
        chat_type="single",
        chat_id=f"oc_{user}",
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"message_id": "om_digest"},
    )
    db_session.add(inbound)
    await db_session.flush()
    ctx = SimpleNamespace(public_base_url=BASE, cipher=cipher)
    action = {"event_key": waiting_digest.EVENT_KEY, "level": f"park:{task_id}"}
    out = await work_task_waiting_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    update = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{inbound.id}:card_update")
    )
    assert update.payload["card"]["task_id"] == waiting_digest.CARD_TASK_ID
    return out, json.dumps(update.payload["card"], ensure_ascii=False)


async def test_one_private_card_per_person_in_the_morning(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    # 没有在等谁：不发。
    assert await waiting_digest.tick(db_session, TEN, BASE) == 0
    carol = await _person(db_session, "carol")
    first = await _ask(db_session, row, lead, turn, carol)
    second = await _ask(db_session, row, lead, turn, carol, "发哪个渠道？")
    await _age(db_session, second, 50)
    assert await waiting_digest.tick(db_session, TEN - timedelta(hours=1), BASE) == 0
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1
    assert await waiting_digest.tick(db_session, TEN + timedelta(minutes=5), BASE) == 0
    (item,) = await _cards(db_session)
    assert item.target == {"user_id": "ou_carol"} and item.bot_id == row.dispatcher_bot_id
    text = json.dumps(item.payload["card"], ensure_ascii=False)
    assert "有 2 件事在等你处理" in text and "等你回答" in text
    # 等得最久的在前，链接直达那个问题。
    assert text.index("发哪个渠道") < text.index("退货口径")
    assert f"/work-tasks/{first.code}" in text
    # carol 只是被问的人，管不了整件事：没有「先放着」。
    assert "先放着" not in text


async def test_just_asked_waits_for_the_next_day(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, bob)
    await _age(db_session, question, 1)
    assert await waiting_digest.collect(db_session, utcnow()) == {}


async def test_work_taken_on_is_listed_until_it_is_done(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    task = {
        "title": "后台填社媒链接",
        "brief": "打开后台填好后保存",
        "assignee": {"type": "human", "id": str(carol.id)},
        "human_only": "后台账号只有他有",
    }
    made = await _use(db_session, row, lead, turn, "create_task", task)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await service.answer(db_session, child, carol, ask_id=child.ask["id"], option="accept")
    assert await waiting_digest.collect(db_session, utcnow()) == {}
    child.created_at = utcnow() - timedelta(hours=3)
    await db_session.flush()
    ((who, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert who == (lead.id, carol.id) and item.verb == "等你做完"
    text = json.dumps(waiting_digest.card([item], carol, BASE, utcnow()), ensure_ascii=False)
    assert "后台填社媒链接" in text and f"/work-tasks/{child.code}" in text
    await service.complete(db_session, child, carol, "填好了")
    assert await waiting_digest.collect(db_session, utcnow()) == {}


async def test_park_pauses_the_task_and_stops_reminders(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, alice)
    other = await _ask(db_session, row, lead, turn, carol)
    ((_, items),) = [
        kv
        for kv in (await waiting_digest.collect(db_session, utcnow())).items()
        if kv[0][1] == alice.id
    ]
    assert "先放着" in json.dumps(
        waiting_digest.card(items, alice, BASE, utcnow()), ensure_ascii=False
    )
    # 没权限的人伪造点击、点别人的那一件，都不生效。
    out, _ = await _click(db_session, lead, cipher, "carol", other.id)
    assert out == "not_allowed"
    out, _ = await _click(db_session, lead, cipher, "carol", question.id)
    assert out == "expired"
    await db_session.refresh(row)
    assert not progress.is_paused(row)

    out, card = await _click(db_session, lead, cipher, "alice", question.id)
    assert out == "work_task_paused" and "现在没有在等你处理的事了" in card
    await db_session.refresh(row)
    assert progress.is_paused(row)
    assert await waiting_digest.collect(db_session, utcnow()) == {}
    assert await nudges.pending_tick(db_session, utcnow()) == 0


async def test_waiting_for_acceptance_is_listed_until_parked(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """整件事做完、只差验收：以前没人催，现在进汇总；放着只是不再提醒，验收照样能点。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.reviewer_user_id = alice.id
    service.to_review(row, "页面改好了")
    await _age(db_session, row, 72)
    row.due_at = utcnow() - timedelta(days=3)
    await db_session.commit()
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1
    (item,) = await _cards(db_session)
    text = json.dumps(item.payload["card"], ensure_ascii=False)
    assert "等你验收" in text and "只差验收" in text and "已超期" in text

    out, card = await _click(db_session, lead, cipher, "alice", row.id)
    assert out == "work_task_parked" and "现在没有在等你处理的事了" in card
    await db_session.refresh(row)
    assert row.status == "review" and row.ask["kind"] == "review"
    assert await waiting_digest.collect(db_session, utcnow()) == {}
