"""每天 10 点发给被等的人的「等你处理」汇总卡，和上面的「已完成」「先放着」。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import InboundEvent, OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import nudges, progress, service, waiting_digest
from coreman.runtime.worker import work_task_waiting_cards
from tests.integration.test_work_task_group_create import BASE, _employee, _person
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


async def _click(
    db_session, bot, cipher, user: str, task_id: int, verb: str = "park"
) -> tuple[str, str]:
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
    action = {"event_key": waiting_digest.EVENT_KEY, "level": f"{verb}:{task_id}"}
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


async def _todo(db_session, row, lead, turn, person, title="后台填社媒链接") -> WorkTask:
    task = {
        "title": title,
        "brief": "打开后台填好后保存",
        "assignee": {"type": "human", "id": str(person.id)},
        "human_only": "后台账号只有他有",
        "human_reason": "account",
    }
    made = await _use(db_session, row, lead, turn, "create_task", task)
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


def _text(items, user) -> str:
    return json.dumps(waiting_digest.card(items, user, BASE, utcnow()), ensure_ascii=False)


async def test_work_handed_to_him_is_listed_until_he_says_it_is_done(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    child = await _todo(db_session, row, lead, turn, carol)
    assert await waiting_digest.collect(db_session, utcnow()) == {}
    await _age(db_session, child, 5)
    # 早先的卡上点了「接受」：换成自己做的卡，停留时间仍从交到他手上算。
    await service.answer(db_session, child, carol, ask_id=child.ask["id"], option="accept")
    assert child.ask["own"] is True
    ((who, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert who == (lead.id, carol.id) and item.verb == "等你做完"
    text = _text([item], carol)
    assert "后台填社媒链接" in text and f"/work-tasks/{child.code}" in text
    assert "在你手上 5 小时" in text and f"done:{child.id}" in text

    # 直接在汇总卡上点「已完成」：和在那张卡上点一样，不用写结果。别人伪造点击不算。
    out, _ = await _click(db_session, lead, cipher, "bob", child.id, "done")
    assert out == "expired"
    out, card = await _click(db_session, lead, cipher, "carol", child.id, "done")
    assert out == "answered" and "现在没有在等你处理的事了" in card
    await db_session.refresh(child)
    assert child.status == "done" and "没写结果说明" in child.summary
    assert await waiting_digest.collect(db_session, utcnow()) == {}


async def test_work_taken_on_long_ago_without_a_card_can_be_finished_here(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """早先接了、没有卡的：照样列，也能点「已完成」；停留时间从最近一次交到他手上算。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    old = await service.create(
        db_session, alice, title="开通权限", assignee=service.Assignee("human", bob.id)
    )
    old.status, old.ask = "in_progress", None
    old.created_at = utcnow() - timedelta(days=9)
    handed = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == old.id, WorkTaskEvent.kind == "handoff"
        )
    )
    handed.created_at = utcnow() - timedelta(days=4)
    await db_session.flush()
    ((_, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert item.verb == "等你做完" and "在你手上 4 天" in _text([item], bob)
    out, _ = await _click(db_session, lead, cipher, "bob", old.id, "done")
    assert out == "answered"
    await db_session.refresh(old)
    assert old.status == "done"


async def test_one_card_covers_what_nobody_leads_too(db_session, monkeypatch: pytest.MonkeyPatch):
    """没有调度员牵头的也列：和有人牵头的合成一张，由默认调度员发。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    led = await _todo(db_session, row, lead, turn, carol)
    await _age(db_session, led, 3)
    handed = await service.create(
        db_session, alice, title="整理名单", assignee=service.Assignee("human", carol.id)
    )
    await _age(db_session, handed, 30)
    review = await service.create(db_session, carol, title="写周报")
    review.assignee_user_id = bob.id
    review.review_required = True
    service.to_review(review, "写好了")
    await _age(db_session, review, 20)
    # 早建的那位是默认调度员；牵头这件的是另一位。
    first = await _employee(db_session, lead, cipher, "first")
    first.group_role = "dispatcher"
    first.created_at = utcnow() - timedelta(days=100)
    await db_session.commit()

    ((who, items),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert who == (first.id, carol.id)
    assert [i.row.id for i in items] == [handed.id, review.id, led.id]
    text = _text(items, carol)
    # 要他动手的带「已完成」，验收的只能去看了再点。
    assert f"done:{handed.id}" in text and f"done:{led.id}" in text
    assert f"done:{review.id}" not in text and "等你验收" in text
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1

    # 处理掉没人牵头的以后改由牵头的发：早上那张卡（默认调度员发的）照样能点。
    out, _ = await _click(db_session, first, cipher, "carol", handed.id, "done")
    assert out == "answered"
    await db_session.refresh(review)
    await service.answer(db_session, review, carol, ask_id=review.ask["id"], option="pass")
    await db_session.commit()
    out, card = await _click(db_session, first, cipher, "carol", led.id, "done")
    assert out == "answered" and "现在没有在等你处理的事了" in card


async def test_cards_with_their_own_buttons_cannot_be_finished_here(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """提问、合并、发布只认各自的卡：汇总上不出「已完成」，伪造点击也不算。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, carol)
    for extra in ({}, {"merge": {"pr_url": "https://example.com/o/web/pull/1"}}, {"release": {}}):
        question.ask = {**question.ask, **extra}
        await db_session.commit()
        ((_, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
        assert waiting_digest.finishable(item.row) is None
        assert f"done:{question.id}" not in _text([item], carol)
        out, _ = await _click(db_session, lead, cipher, "carol", question.id, "done")
        assert out == "not_allowed"
        await db_session.refresh(question)
        assert question.status != "done"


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


async def test_one_card_a_day_even_when_the_sender_changes(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """10 点起的半小时里每 30 秒看一遍：处理掉没人牵头的那件，发卡的人换了，也不再发第二张。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    led = await _todo(db_session, row, lead, turn, carol)
    await _age(db_session, led, 3)
    plain = await service.create(
        db_session, alice, title="整理名单", assignee=service.Assignee("human", carol.id)
    )
    await _age(db_session, plain, 30)
    first = await _employee(db_session, lead, cipher, "first")
    first.group_role = "dispatcher"
    first.created_at = utcnow() - timedelta(days=100)
    await db_session.commit()
    assert await waiting_digest.tick(db_session, TEN, BASE) == 1
    await _click(db_session, first, cipher, "carol", plain.id, "done")
    ((who, _),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert who == (lead.id, carol.id)
    assert await waiting_digest.tick(db_session, TEN + timedelta(minutes=1), BASE) == 0
    # 第二天照常发。
    assert await waiting_digest.tick(db_session, TEN + timedelta(days=1), BASE) == 1


async def test_the_card_says_when_done_would_cancel_what_is_left(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    plain = await service.create(
        db_session, alice, title="整理名单", assignee=service.Assignee("human", bob.id)
    )
    await _age(db_session, plain, 3)
    ((_, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert "一并取消" not in _text([item], bob)
    db_session.add(
        WorkTask(
            title="改页面",
            status="in_progress",
            source="agent",
            parent_id=plain.id,
            root_id=plain.id,
            assignee_bot_id=staff[0].id,
        )
    )
    await db_session.commit()
    ((_, (item,)),) = (await waiting_digest.collect(db_session, utcnow())).items()
    assert "一并取消" in _text([item], bob)


async def test_two_clicks_at_once_count_only_once(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """在那件事自己的卡上点了还没落库，又在汇总卡上点：等前一个落了再看，不重复记完成。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    child = await _todo(db_session, row, lead, turn, carol)
    await _age(db_session, child, 3)
    await db_session.commit()
    child_id = child.id
    async with AsyncSession(db_engine, expire_on_commit=False) as other:
        locked = await other.get(WorkTask, child_id, with_for_update=True)
        await service.answer(
            other, locked, carol, ask_id=locked.ask["id"], option="done", text="单号 1"
        )
        await other.flush()
        click = asyncio.create_task(_click(db_session, lead, cipher, "carol", child_id, "done"))
        await asyncio.sleep(0.3)
        await other.commit()
    out, _ = await click
    assert out == "expired"
    await db_session.refresh(child)
    assert child.summary == "单号 1"
    delivered = list(
        await db_session.scalars(
            select(WorkTaskEvent).where(
                WorkTaskEvent.work_task_id == child_id, WorkTaskEvent.kind == "delivered"
            )
        )
    )
    assert len(delivered) == 1
