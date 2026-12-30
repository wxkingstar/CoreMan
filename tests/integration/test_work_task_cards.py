"""任务平台的飞书卡片：派给人时推一张可点选的卡片，卡片上回答和网页上回答是同一个问题。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.db.models import (
    InboundEvent,
    OutboxItem,
    Setting,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.work_tasks import cards, service
from coreman.runtime.worker import work_task_cards
from tests.integration.worker_helpers import seed_bot

BASE = "https://coreman.example.com"


async def _person(db_session, name: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{name}"))
    return user


async def _click(db_session, bot, row, *, user: str, level: str, text: str = "") -> str:
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{level}:{user}:{text}",
        kind="card_action",
        chat_type="group",
        chat_id="oc_dm_bob",
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": "oc_dm_bob", "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(row),
        "event_key": cards.EVENT_KEY,
        "level": level,
        "selected": {cards.TEXT_FIELD: [text]} if text else {},
    }
    ctx = SimpleNamespace(public_base_url=BASE)
    result = await work_task_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    return result


async def test_assigning_a_person_sends_a_card_that_answers_like_the_web(db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    row = await service.create(
        db_session, alice, title="整理供应商名单", assignee=service.Assignee("human", bob.id)
    )
    await cards.sync(
        db_session, row, before_ask=None, before_status="", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()

    sent = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert sent.target == {"user_id": "ou_bob"}
    card = sent.payload["card"]
    assert card["task_id"] == f"personal:{row.id}"
    flat = str(card)
    assert "已完成" in flat and "不该我做" in flat and "提问" in flat
    assert "接受" not in flat and "拒绝" not in flat
    assert f"{BASE}/work-tasks/{row.code}" in flat
    sent.status = "sent"
    sent.payload = {**sent.payload, "_feishu_message_id": "om_card"}
    await db_session.commit()

    ask_id = row.ask["id"]
    # 不该我做没写理由：卡片不动，让他补上。
    assert await _click(db_session, bot, row, user="bob", level=f"{ask_id}:decline") == "needs_text"
    assert await _click(db_session, bot, row, user="bob", level=f"{ask_id}:accept") == "answered"
    # 早先的卡上点「接受」：等于「我自己做」，换成一张带「已完成」的卡，不报错。
    row = await db_session.scalar(
        select(WorkTask).where(WorkTask.id == row.id).execution_options(populate_existing=True)
    )
    assert row.status == "in_progress" and row.ask["own"] is True
    closed = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{ask_id}:closed")
    )
    assert closed.target["message_id"] == "om_card" and "bob：我自己做" in str(
        closed.payload["card"]
    )
    # 网页上已经答过了，卡片上再点：卡片改成现状。
    assert await _click(db_session, bot, row, user="bob", level=f"{ask_id}:decline", text="x") == (
        "stale"
    )


async def test_finishing_notifies_the_requester(db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    row = await service.create(
        db_session, alice, title="订团建场地", assignee=service.Assignee("human", bob.id)
    )
    row.status, row.ask = "in_progress", None
    await db_session.flush()
    before = row.status
    await service.complete(db_session, row, bob, "订好了 A 场地")
    await cards.sync(
        db_session, row, before_ask=None, before_status=before, actor_id=bob.id, base_url=BASE
    )
    await db_session.commit()
    notes = list(await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send")))
    assert [n.target for n in notes] == [{"user_id": "ou_alice"}]
    assert "已完成：订好了 A 场地" in str(notes[0].payload["card"])


async def test_postponing_from_the_due_card_shows_the_new_time_in_the_viewers_zone(db_session):
    from datetime import UTC, datetime, timedelta

    from coreman.core.work_tasks import due

    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice = await _person(db_session, "alice")
    row = await service.create(
        db_session, alice, title="交季度预算", due_at=datetime.now(UTC) + timedelta(hours=3)
    )
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="action:postpone",
        kind="card_action",
        chat_type="single",
        chat_id="oc_dm_alice",
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": "oc_dm_alice", "message_id": "om_due"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {"task_id": cards.card_task_id(row), "event_key": due.EVENT_KEY, "level": "postpone:1"}
    ctx = SimpleNamespace(public_base_url=BASE)
    assert await work_task_cards.handle(db_session, ctx, bot, inbound, action) == "postponed"
    await db_session.commit()
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    flat = str(update.payload["card"])
    assert "已延期 1 天，截止改为" in flat and "<local_datetime" in flat and "UTC" not in flat


async def _handed(db_session):
    """alice 派给 bob 的一件事，卡片已发。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    carol = await _person(db_session, "carol")
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(bot.id)))
    row = await service.create(
        db_session, alice, title="开通权限", assignee=service.Assignee("human", bob.id)
    )
    await db_session.commit()
    return bot, alice, bob, carol, row


async def _sends(db_session, who: str) -> list[OutboxItem]:
    items = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
    )
    return [i for i in items if i.target == {"user_id": f"ou_{who}"}]


async def test_declining_hands_the_task_back_to_the_requester_with_a_card(db_session):
    bot, alice, bob, _, row = await _handed(db_session)
    level = f"{row.ask['id']}:decline"
    assert (
        await _click(db_session, bot, row, user="bob", level=level, text="不归我管") == "answered"
    )
    await db_session.refresh(row)
    assert row.assignee_user_id is None and row.status == "waiting"
    assert row.ask["kind"] == "returned" and row.ask["to_user_id"] == str(alice.id)
    names = {str(alice.id): "alice"}
    assert service.current_line(row, names) == "已退回，等alice处理。bob说不该他做：不归我管"
    (sent,) = await _sends(db_session, "alice")
    flat = str(sent.payload["card"])
    assert "bob说「开通权限」不该他做" in flat and "bob：不归我管" in flat
    assert "再问一次" in flat and "我自己做" in flat and "取消任务" in flat
    # 选人在任务页上选：卡片上是带着选项的链接。
    assert f"{BASE}/work-tasks/{row.code}?answer=reassign" in flat

    # 再问一次要写话；写了就回到 bob 手上，重新问他。
    again = f"{row.ask['id']}:again"
    assert await _click(db_session, bot, row, user="alice", level=again) == "needs_text"
    assert await _click(db_session, bot, row, user="alice", level=again, text="就你有权限") == (
        "answered"
    )
    await db_session.refresh(row)
    assert row.assignee_user_id == bob.id and row.status == "todo" and row.waiting_on is None
    assert row.ask["kind"] == "accept" and row.ask["said"] == "alice：就你有权限"
    assert "alice：就你有权限" in str((await _sends(db_session, "bob"))[-1].payload["card"])


async def test_the_requester_can_do_a_returned_task_themselves_or_cancel_it(db_session):
    bot, alice, _, _, row = await _handed(db_session)
    await _click(db_session, bot, row, user="bob", level=f"{row.ask['id']}:decline", text="没空")
    await db_session.refresh(row)
    await _click(db_session, bot, row, user="alice", level=f"{row.ask['id']}:self")
    await db_session.refresh(row)
    assert row.assignee_user_id == alice.id and row.status == "in_progress"
    # 他自己做：卡上有「已完成」，点了就交付；自己提的事没有人可以退回。
    assert row.waiting_on is None and "你自己做「开通权限」" in row.ask["question"]
    assert [o["label"] for o in service.options_of(row, row.ask)] == ["已完成", "不用做"]

    other = await service.create(
        db_session, alice, title="另一件", assignee=service.Assignee("human", alice.id)
    )
    other.status = "todo"
    other.ask = service.ask_accept(other, alice.id, "alice")
    # 提出人自己说不该他做：退回给他自己，没有「再问一次」。
    await service.answer(
        db_session, other, alice, ask_id=other.ask["id"], option="decline", text="算了"
    )
    assert [o["key"] for o in other.ask["options"]] == ["reassign", "self", "cancel"]
    await service.answer(db_session, other, alice, ask_id=other.ask["id"], option="cancel")
    assert other.status == "cancelled" and other.ask is None and other.closed_at is not None


async def test_transferring_asks_the_new_person_and_tells_the_requester(db_session):
    bot, alice, bob, carol, row = await _handed(db_session)
    before = row.ask
    # 只能转给同事，且要选人。
    for assignee in (None, service.Assignee("bot", bot.id)):
        with pytest.raises(service.WorkTaskError) as refused:
            await service.answer(
                db_session, row, bob, ask_id=before["id"], option="transfer", assignee=assignee
            )
        assert refused.value.status == 422
    await service.answer(
        db_session,
        row,
        bob,
        ask_id=before["id"],
        option="transfer",
        text="空间是你建的",
        assignee=service.Assignee("human", carol.id),
    )
    await db_session.flush()
    await cards.sync(
        db_session, row, before_ask=before, before_status="todo", actor_id=bob.id, base_url=BASE
    )
    await db_session.commit()
    assert row.assignee_user_id == carol.id and row.ask["to_user_id"] == str(carol.id)
    assert "bob：空间是你建的" in str((await _sends(db_session, "carol"))[0].payload["card"])
    (told,) = await _sends(db_session, "alice")
    assert "bob：bob → carol：空间是你建的" in str(told.payload["card"])
    # carol 说不该他做：退回提出人，不退给中间转手的 bob。
    await service.answer(
        db_session, row, carol, ask_id=row.ask["id"], option="decline", text="没空"
    )
    assert row.ask["to_user_id"] == str(alice.id)


async def test_a_returned_task_can_be_reassigned_to_an_ai_employee(db_session):
    bot, alice, bob, _, row = await _handed(db_session)
    await service.answer(
        db_session, row, bob, ask_id=row.ask["id"], option="decline", text="让 AI 做"
    )
    await service.answer(
        db_session,
        row,
        alice,
        ask_id=row.ask["id"],
        option="reassign",
        assignee=service.Assignee("bot", bot.id),
    )
    assert row.assignee_bot_id == bot.id and row.status == "todo"
    assert row.ask is None and row.waiting_on is None and row.review_required is False


async def test_a_task_an_ai_employee_created_goes_back_to_the_principal(db_session):
    bot, alice, bob, _, row = await _handed(db_session)
    row.requester_user_id, row.requester_bot_id = None, bot.id
    await service.answer(
        db_session, row, bob, ask_id=row.ask["id"], option="decline", text="不归我"
    )
    assert row.ask["kind"] == "returned" and row.ask["to_user_id"] == str(alice.id)
