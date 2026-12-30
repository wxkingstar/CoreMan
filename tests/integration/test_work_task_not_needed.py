"""派给人的事：「收到」只是回执；「不用做」由提出人定关不关；没有回音的提醒、自动关闭。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, flow, reach, service, unanswered, view, waiting_digest
from tests.integration.test_work_task_approval import _answer
from tests.integration.test_work_task_cards import BASE, _click, _handed, _sends
from tests.integration.test_work_task_done_card import _handed as _from_ai
from tests.integration.test_work_task_done_card import _labels


async def _sent(db_session, who: str) -> OutboxItem:
    """他手上最新那张卡已经发出去了。"""
    item = (await _sends(db_session, who))[-1]
    item.status = "sent"
    item.payload = {**item.payload, "_feishu_message_id": f"om_{item.id}"}
    await db_session.commit()
    return item


async def _first_card(db_session, row: WorkTask, alice) -> OutboxItem:
    await cards.sync(
        db_session, row, before_ask=None, before_status="", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    return await _sent(db_session, "bob")


async def _updates(db_session, item: OutboxItem) -> list[OutboxItem]:
    rows = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    mid = item.payload["_feishu_message_id"]
    return [r for r in rows if r.target["message_id"] == mid]


def _aged(row: WorkTask, **fields: Any) -> None:
    row.ask = {**row.ask, **fields}


WEDNESDAY = datetime(2026, 12, 30, 3, tzinfo=UTC)  # 北京 11 点


# ---- 收到 --------------------------------------------------------------------------------------


async def test_received_is_only_a_receipt(db_session):
    bot, alice, bob, _, row = await _handed(db_session)
    first = await _first_card(db_session, row, alice)
    ask_id = row.ask["id"]
    assert _labels(row) == ["已完成", "收到", "转给别人", "不该我做", "不用做"]
    # 提出人能代答别的，但不能替他点收到；页面上也不给提出人看这个按钮。
    with pytest.raises(service.WorkTaskError) as refused:
        await service.answer(db_session, row, alice, ask_id=ask_id, option="received")
    assert refused.value.status == 403
    shown = {
        who.login_name: [o["key"] for o in view.ask_out(row, {}, who)["options"]]
        for who in (alice, bob)
    }
    assert "received" in shown["bob"] and "received" not in shown["alice"]

    got = await _click(
        db_session, bot, row, user="bob", level=f"{ask_id}:received", text="周五给你"
    )
    assert got == "noted"
    await db_session.refresh(row)
    # 状态、执行人、问题编号都没变，做完照样在这张卡上点。
    assert row.status == "todo" and row.assignee_user_id == bob.id and row.ask["id"] == ask_id
    assert _labels(row) == ["已完成", "转给别人", "不该我做", "不用做"]
    assert service.current_line(row, {str(bob.id): "bob"}) == "bob已收到，做完点「已完成」"
    (redrawn,) = await _updates(db_session, first)
    assert "已收到 <local_datetime" in str(redrawn.payload["card"])
    assert "已完成" in str(redrawn.payload["card"])
    # 不另发新卡给他；提出人收到一句。
    assert len(await _sends(db_session, "bob")) == 1
    (told,) = await _sends(db_session, "alice")
    assert "bob收到了：周五给你" in str(told.payload["card"])


async def test_received_from_an_ai_employee_does_not_wake_it(db_session):
    _, _, _, bob, parent, _, child = await _from_ai(db_session)
    before, waiting = child.ask, dict(parent.waiting_on)
    await service.answer(db_session, child, bob, ask_id=child.ask["id"], option="received")
    await flow.settle(
        db_session, child, before_ask=before, before_status="todo", actor_id=bob.id, base_url=BASE
    )
    await db_session.commit()
    await db_session.refresh(parent)
    assert child.status == "todo" and parent.status == "waiting" and parent.waiting_on == waiting


# ---- 不用做 ------------------------------------------------------------------------------------


async def test_not_needed_asks_the_requester_who_can_agree(db_session):
    bot, alice, _, _, row = await _handed(db_session)
    his = await _first_card(db_session, row, alice)
    level = f"{row.ask['id']}:unneeded"
    assert await _click(db_session, bot, row, user="bob", level=level) == "needs_text"
    assert await _click(db_session, bot, row, user="bob", level=level, text="上周修好了") == (
        "answered"
    )
    await db_session.refresh(row)
    assert row.status == "waiting" and row.ask["to_user_id"] == str(alice.id)
    # 存成旧版认得的那一种。
    assert row.ask["kind"] == "returned"
    assert _labels(row) == ["同意，关掉", "还是要做", "改派"]
    card = str((await _sends(db_session, "alice"))[-1].payload["card"])
    assert "bob觉得「开通权限」不用做，要关掉吗？" in card and "bob：上周修好了" in card
    assert "还没回应就自动关闭" in card

    await _click(db_session, bot, row, user="alice", level=f"{row.ask['id']}:cancel")
    await db_session.refresh(row)
    assert row.status == "cancelled" and row.ask is None and row.closed_at is not None
    # 他原来那张卡上也看得到结果。
    assert "同意，关掉" in str((await _updates(db_session, his))[-1].payload["card"])


async def test_it_goes_back_and_forth_only_once(db_session):
    bot, alice, bob, _, row = await _handed(db_session)
    await _click(db_session, bot, row, user="bob", level=f"{row.ask['id']}:unneeded", text="重复")
    await db_session.refresh(row)
    again = f"{row.ask['id']}:again"
    assert await _click(db_session, bot, row, user="alice", level=again) == "needs_text"
    await _click(db_session, bot, row, user="alice", level=again, text="不是同一件")
    await db_session.refresh(row)
    assert row.status == "todo" and row.assignee_user_id == bob.id
    assert row.ask["said"] == "alice：不是同一件"
    asked = row.ask["id"]
    await _click(db_session, bot, row, user="bob", level=f"{asked}:unneeded", text="就是同一件")
    await db_session.refresh(row)
    assert row.status == "todo" and row.ask["to_user_id"] == str(bob.id) and row.ask["id"] != asked
    assert "alice说过还是要做" in row.ask["noted"] and "直接找他商量" in row.ask["noted"]
    # 说不该他做的照旧能退回。
    await _answer(db_session, row, bob, "decline", "不归我管")
    assert row.ask["kind"] == "returned" and "unneeded" not in row.ask


async def test_his_own_task_is_closed_at_once(db_session):
    _, alice, _, _, _ = await _handed(db_session)
    row = await service.create(
        db_session, alice, title="自己的事", assignee=service.Assignee("human", alice.id)
    )
    assert _labels(row) == ["已完成", "不用做"]
    assert service.closing(row, row.ask) == ["done", "unneeded"]
    await _answer(db_session, row, alice, "unneeded", "不需要了")
    assert row.status == "cancelled" and row.ask is None


async def test_the_ai_employee_who_asked_decides(db_session):
    _, _, _, bob, parent, _, child = await _from_ai(db_session)
    assert _labels(child) == ["已完成", "收到", "交给 AI 试试", "不该我做", "不用做"]
    await _answer(db_session, child, bob, "unneeded", "样品上周寄过了")
    assert child.status == "waiting" and child.ask is None and child.assignee_user_id is None
    told = await flow.show(db_session, [child])
    assert "bob说不用做：样品上周寄过了" in told and "不要自己再派回给他" in told
    await db_session.refresh(parent)
    # 交回去了，不再等这一件。
    assert (parent.waiting_on or {}).get("kind") != "task"


async def test_a_stuck_card_can_be_refused_too(db_session):
    _, _, bob, _, row = await _handed(db_session)
    row.ask = service.ask_handle(bob.id, "没有权限")
    assert _labels(row) == ["已完成", "不该我做", "不用做"]
    flat = str(cards.ask_card(row, row.ask, BASE))
    assert "补充，或不做的理由" in flat
    said = await service.answer(
        db_session, row, bob, ask_id=row.ask["id"], option="unneeded", text="已经有了"
    )
    assert said.resume_note.startswith("bob说这一步不用做") and "已经有了" in said.resume_note
    row.ask = service.ask_handle(bob.id, "没有权限")
    said = await service.answer(
        db_session, row, bob, ask_id=row.ask["id"], option="decline", text="找运维"
    )
    assert said.resume_note.startswith("bob说这一步不该他做") and "找运维" in said.resume_note
    # 二选一的只能选。
    row.ask = service.ask_handle(bob.id, "发不发", ["发", "不发"])
    assert _labels(row) == ["发", "不发"]


async def test_the_daily_card_links_to_refusing(db_session):
    _, _, bob, _, row = await _handed(db_session)
    item = waiting_digest.Item(row, row, "等你做完", row.title, utcnow(), False)
    assert "去处理 / 不做" in str(waiting_digest.card([item], bob, BASE, utcnow()))


# ---- 没有回音 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "days", "end"),
    [
        (datetime(2027, 1, 1, 3, tzinfo=UTC), 1, datetime(2027, 1, 4, 3, tzinfo=UTC)),
        (datetime(2026, 12, 28, 3, tzinfo=UTC), 3, datetime(2026, 12, 31, 3, tzinfo=UTC)),
        # 北京时间已经是周六。
        (datetime(2027, 1, 1, 17, tzinfo=UTC), 1, datetime(2027, 1, 3, 17, tzinfo=UTC)),
    ],
)
def test_workdays_skip_weekends(start, days, end):
    assert service.after_workdays(start, days) == end


async def test_no_response_tells_the_requester_once(db_session):
    _, _, _, _, row = await _handed(db_session)
    _aged(row, created_at=(WEDNESDAY - timedelta(hours=23)).isoformat())
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    _aged(row, created_at=(WEDNESDAY - timedelta(hours=25)).isoformat())
    await db_session.commit()
    # 半夜、周末不发。
    for quiet in (WEDNESDAY + timedelta(hours=12), WEDNESDAY + timedelta(days=3)):
        assert await unanswered.tick(db_session, quiet, BASE) == 0
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 1
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    (told,) = await _sends(db_session, "alice")
    assert "bob一个工作日还没有回应" in str(told.payload["card"])
    # 提醒过之后他照样能点收到。
    assert "收到" in _labels(row)


@pytest.mark.parametrize("how", ["received", "comment", "old card"])
async def test_a_response_means_no_reminder(db_session, how):
    _, _, bob, _, row = await _handed(db_session)
    if how == "received":
        await _answer(db_session, row, bob, "received")
    elif how == "comment":
        await service.comment(db_session, row, bob, "在看")
    else:
        row.ask = {k: v for k, v in row.ask.items() if k != "receipt"}
    before = len(await _sends(db_session, "alice"))
    _aged(row, created_at=(WEDNESDAY - timedelta(days=2)).isoformat())
    if how == "comment":
        event = await db_session.scalar(
            select(WorkTaskEvent).where(WorkTaskEvent.kind == "comment")
        )
        event.created_at = WEDNESDAY - timedelta(days=1)
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    assert len(await _sends(db_session, "alice")) == before


async def test_not_needed_closes_by_itself_when_nobody_answers(db_session):
    _, alice, bob, _, row = await _handed(db_session)
    await _answer(db_session, row, bob, "unneeded", "上周修好了")
    _aged(row, close_at=(WEDNESDAY + timedelta(hours=1)).isoformat())
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    _aged(row, close_at=(WEDNESDAY - timedelta(hours=1)).isoformat())
    # 提出人没收到那张卡：不当作他不反对。
    missed = WorkTaskEvent(
        work_task_id=row.id,
        kind=reach.EVENT,
        actor_type="system",
        human_text="没收到",
        agent_detail={"user_id": str(alice.id)},
    )
    db_session.add(missed)
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    await db_session.delete(missed)
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 1
    await db_session.commit()
    assert row.status == "cancelled" and row.ask is None and row.closed_at is not None
    told = str((await _sends(db_session, "alice"))[-1].payload["card"])
    assert "自动关闭" in told and "bob：上周修好了" in told


async def test_a_paused_task_is_not_closed(db_session):
    _, _, bob, _, row = await _handed(db_session)
    await _answer(db_session, row, bob, "unneeded", "上周修好了")
    _aged(row, close_at=(WEDNESDAY - timedelta(hours=1)).isoformat())
    row.waiting_on = {"kind": "paused", "human_text": "已暂停"}
    await db_session.commit()
    assert await unanswered.tick(db_session, WEDNESDAY, BASE) == 0
    assert row.status == "waiting"
