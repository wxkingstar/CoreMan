"""巡检：球在 AI 员工手里定时叫醒牵头的调度员；在人手里不催；谁手里都没有就叫醒它。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import Task, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, patrol
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group


async def _finish_runs(db_session, row: WorkTask) -> None:
    """这件事排着的、在跑的回合都结束了。"""
    await db_session.execute(
        update(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id).values(status="done")
    )
    await db_session.execute(
        update(Task)
        .where(Task.session_key == f"work:{row.code}")
        .values(status="succeeded", finished_at=utcnow())
    )
    await db_session.flush()


async def _age(db_session, row: WorkTask, minutes: int) -> None:
    await db_session.execute(
        update(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id)
        .values(created_at=utcnow() - timedelta(minutes=minutes))
    )
    await db_session.flush()


async def _use(db_session, row, bot, turn, name, args):
    return await agent_tools.invoke(
        db_session, row, bot, name, args, chat_task_id=turn.id, base_url=BASE
    )


async def test_ai_held_work_wakes_the_lead_after_the_check_in(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "改退货页面",
            "brief": "两步提交",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    assert made.get("code"), made
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    await db_session.commit()

    await _age(db_session, row, 10)
    assert await patrol.judge(db_session, row, utcnow()) is None
    await _age(db_session, row, 31)
    note = await patrol.judge(db_session, row, utcnow())
    assert note is not None and child.code in note and "AI 员工" in note

    assert await patrol.tick(db_session, utcnow()) == 1
    await db_session.commit()
    patrol_turn = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    assert patrol_turn.payload.get("work_trigger") == "patrol"
    # 刚叫醒过、这一轮在跑：再扫一遍不会重复叫。
    assert await patrol.tick(db_session, utcnow()) == 0


async def test_human_held_work_is_not_chased(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "确认退货口径",
            "brief": "确认口径",
            "assignee": {"type": "human", "id": str(bob.id)},
        },
    )
    assert made.get("code"), made
    await _use(db_session, row, lead, turn, "wait_for", {})
    await _finish_runs(db_session, row)
    await _age(db_session, row, 600)
    await db_session.commit()
    assert await patrol.judge(db_session, row, utcnow()) is None


async def test_idle_lead_is_woken_and_check_in_is_respected(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await _age(db_session, row, 5)
    assert await patrol.judge(db_session, row, utcnow()) is None
    await _age(db_session, row, 11)
    assert "没有在跑" in (await patrol.judge(db_session, row, utcnow()) or "")

    row.status = "waiting"
    row.waiting_on = {"kind": "task", "codes": ["T-x"], "check_in_minutes": 90}
    assert patrol.check_in(row) == timedelta(minutes=90)


async def test_restart_and_cancel_a_stalled_child(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    helper = staff[0]
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改页面", "brief": "两步提交", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    assert made.get("code"), made
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    busy = await _use(db_session, row, lead, turn, "restart_task", {"code": child.code})
    assert busy["error"] == "invalid_arguments" and "正在跑" in busy["message"]

    await _finish_runs(db_session, child)
    again = await _use(
        db_session, row, lead, turn, "restart_task", {"code": child.code, "note": "先查日志"}
    )
    assert again["ok"], again
    turns = list(
        await db_session.scalars(select(Task).where(Task.session_key == f"work:{child.code}"))
    )
    assert turns[-1].payload.get("work_trigger") == "patrol"

    cancelled = await _use(
        db_session, row, lead, turn, "cancel_task", {"code": child.code, "reason": "换人做"}
    )
    assert cancelled["ok"]
    await db_session.refresh(child)
    assert child.status == "cancelled"
    # 不是牵头的员工：不能动别人的子任务。
    refused = await _use(
        db_session, row, helper, turn, "cancel_task", {"code": child.code, "reason": "x"}
    )
    assert refused["error"] in ("refused", "invalid_arguments")
