"""「交给 AI」时那位员工他已经用不了：事情不能离开他手上，又没有人接。"""

from __future__ import annotations

from sqlalchemy import delete, select

from coreman.core.db.models import BotAllowedUser, OutboxItem, WorkTaskEvent
from coreman.core.work_tasks import service
from tests.integration.test_work_task_approval import _answer, _child, _queued, _use
from tests.integration.test_work_task_done_card import DO, _labels
from tests.integration.test_work_task_handover import _hand_over
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_stuck import _person
from tests.integration.test_work_task_subtasks import _setup


async def test_try_ai_stays_with_him_when_he_may_not_use_the_dispatcher(db_session):
    """发卡之后他被移出调度员的可用名单：换一张写明原因的卡，任务还在他手上，调度员不被叫醒。"""
    lead, _, alice, parent, turn = await _setup(db_session)
    lead.group_role = "dispatcher"
    bob = await _person(db_session, lead, "bob", "ou_b")
    task = {**DO, "assignee": {"type": "human", "id": str(bob.id)}}
    child = await _child(
        db_session, await _use(db_session, parent, lead, turn, "create_task", task)
    )
    await _use(db_session, parent, lead, turn, "wait_for", {})
    await _finish_runs(db_session, parent)
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=alice.id))
    await db_session.commit()
    before, status = child.ask, child.status
    assert "交给 AI 试试" in _labels(child)

    await _answer(db_session, child, bob, service.TRY_AI)
    assert (child.assignee_user_id, child.assignee_bot_id) == (bob.id, None)
    assert child.status == status and child.waiting_on is None
    assert child.ask["id"] != before["id"] and "已完成" in _labels(child)
    assert "没能交给 AI 员工" in child.ask["noted"] and "可用名单" in child.ask["noted"]
    # 发给他的新卡上写着原因。
    card = await db_session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key == f"work-task:{child.id}:ask:{child.ask['id']}"
        )
    )
    assert card.target["user_id"] == "ou_b" and child.ask["noted"] in str(card.payload["card"])
    assert await _queued(db_session, parent) == []
    tried = select(WorkTaskEvent).where(
        WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind == "accept_try_ai"
    )
    assert await db_session.scalar(tried) is None

    # 重新能用了，新卡上再点一次就交回调度员。
    await db_session.execute(delete(BotAllowedUser))
    await db_session.commit()
    await _answer(db_session, child, bob, service.TRY_AI)
    assert child.ask is None and await db_session.scalar(tried) is not None
    (woken,) = await _queued(db_session, parent)
    assert "交给 AI 试试" in woken.payload["work_note"]


async def test_handing_on_drops_the_way_back_to_an_employee_the_next_one_may_not_use(db_session):
    """由人负责后又转给别人：接手的人用不了原来牵头的员工，照样转得成，只是没有那个按钮。"""
    lead, _, alice, row, _ = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    carol = await _person(db_session, lead, "carol", "ou_c")
    dave = await _person(db_session, lead, "dave", "ou_d")
    await _hand_over(db_session, row, alice, bob, mode="whole")
    db_session.add_all([BotAllowedUser(bot_id=lead.id, user_id=u.id) for u in (alice, bob, carol)])
    await db_session.commit()

    await _hand_over(db_session, row, bob, carol)
    assert row.assignee_user_id == carol.id and "交给 AI 接着做" in _labels(row)
    await _hand_over(db_session, row, alice, dave)
    assert row.assignee_user_id == dave.id and row.ask["to_user_id"] == str(dave.id)
    assert "已完成" in _labels(row) and "交给 AI 接着做" not in _labels(row)
