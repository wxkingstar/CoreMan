"""换人点卡：换给谁要核对，换了之后「在等谁」跟着换；由人负责以后，还在做的子任务停下来也告诉他。"""

from __future__ import annotations

from copy import deepcopy

import pytest
from sqlalchemy import select

from coreman.core.db.models import BotAllowedUser, OutboxItem, User
from coreman.core.work_tasks import handover, service
from tests.integration.test_work_task_approval import _answer, _asked, _queued
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_handover import _ask, _hand_over, _refused
from tests.integration.test_work_task_people import STUCK, _employee, _ends, _tool
from tests.integration.whose_helpers import needs


async def _needs(db_session, user: User) -> list[str]:
    """他的「待我处理」。"""
    found = [t.code for t in await needs(db_session, user)]
    return [str(code) for code in found]


async def test_an_approval_only_moves_to_someone_the_employee_works_for(db_session):
    """他点了同意，员工就以他的身份做：用不了这位员工的人换上去，点了也做不了。"""
    lead, alice, row, _ = await _asked(db_session)
    bob, carol = await _person(db_session, "bob"), await _person(db_session, "carol")
    db_session.add_all(BotAllowedUser(bot_id=lead.id, user_id=u.id) for u in (alice, bob))
    await db_session.commit()
    before, waiting = deepcopy(row.ask), deepcopy(row.waiting_on)
    assert "可用名单" in await _refused(db_session, row, alice, carol)
    assert row.ask == before and row.waiting_on == waiting

    await _hand_over(db_session, row, alice, bob)
    assert row.ask["to_user_id"] == str(bob.id) and row.ask["action"] == before["action"]
    await _answer(db_session, row, bob, service.APPROVE)
    (queued,) = await _queued(db_session, row)
    assert (queued.user_id, queued.payload["work_trigger"]) == (bob.id, "approved")


async def test_who_it_waits_for_changes_with_the_card(db_session):
    _, alice, row, _ = await _asked(db_session)
    carol = await _person(db_session, "carol")
    await db_session.commit()
    assert await _needs(db_session, alice) == [row.code]
    await _hand_over(db_session, row, alice, carol)
    assert row.waiting_on["user_id"] == str(carol.id)
    # 等的事没变，只是换了人。
    assert (row.status, row.waiting_on["kind"]) == ("waiting", "human")
    assert await _needs(db_session, carol) == [row.code]
    assert await _needs(db_session, alice) == []


@pytest.mark.parametrize("who", ["same", "disabled"])
async def test_a_card_is_not_passed_to_the_same_or_a_disabled_person(db_session, monkeypatch, who):
    """换成同一个人只会把他手上的卡作废、再发一张一样的；换成停用的人，没有人能点。"""
    lead, _, alice, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    carol.status = "disabled"
    question = await _ask(db_session, row, lead, turn, bob)
    before = deepcopy(question.ask)
    with pytest.raises(service.WorkTaskError) as refused:
        await _hand_over(db_session, row, alice, bob if who == "same" else carol)
    if who == "same":
        assert refused.value.status == 409 and "问的就是bob" in refused.value.message
    else:
        assert refused.value.status == 422 and "没有启用" in refused.value.message
    assert question.ask == before and question.assignee_user_id == bob.id


async def test_the_holder_hears_when_a_kept_subtask_stops_for_a_person(db_session, monkeypatch):
    """上面已经没有 AI 员工接：子任务卡住不发卡，只靠这条私聊让负责的人知道。"""
    s = await _employee(db_session, monkeypatch)
    child, root = s.row, s.root
    await _hand_over(db_session, root, s.alice, s.bob, mode="whole", children=handover.KEEP)
    assert root.assignee_user_id == s.bob.id
    told = select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{root.id}:child:%"))
    await _tool(s, s.turn, "report_stuck", STUCK)
    assert list(await db_session.scalars(told)) == []  # 这一轮还没结束
    await _ends(s, s.turn, f"{child.code} 卡住了：没有导出权限")
    assert (child.status, child.ask) == ("waiting", None)

    (item,) = await db_session.scalars(told)
    assert item.target == {"user_id": "ou_bob"}
    text = str(item.payload["card"])
    assert child.code in text and STUCK["reason"] in text and "现在由你负责" in text
    # 他交回 AI 员工：那一轮知道是哪件、卡在哪。
    await _answer(db_session, root, s.bob, service.TRY_AI)
    (resumed,) = await _queued(db_session, root)
    assert child.code in resumed.payload["work_note"]
    assert STUCK["reason"] in resumed.payload["work_note"]
