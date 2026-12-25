"""牵头的调度员在等子任务时也能被叫醒：父任务上的评论和开工、被等的子任务上的补充、到点叫醒。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import Task, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, patrol
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _age, _finish_runs, _use


async def _waiting_on_person(db_session, monkeypatch):
    """牵头的事派了一件给同事 carol，调度员 wait_for 停下等它。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "确认退货口径",
            "brief": "确认口径",
            "assignee": {"type": "human", "id": str(carol.id)},
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    assert made.get("code"), made
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    await db_session.commit()
    return lead, alice, bob, carol, turn, row, child


async def _last_turn(db_session, row: WorkTask) -> Task | None:
    return await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )


async def test_comment_on_the_lead_wakes_it_while_waiting_on_a_person(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, carol, turn, row, child = await _waiting_on_person(db_session, monkeypatch)
    before = await _last_turn(db_session, row)

    # carol 只是被问的人，管不了这件事：评论只记一笔，不交回。
    assert not await execute.resume(db_session, row, carol, "我晚点回")
    assert (await _last_turn(db_session, row)).id == before.id

    # 技术负责人 bob 能管：交回调度员，补的话和还在等的子任务一起带过去。
    assert await execute.resume(db_session, row, bob, "这件不用等了，先往下做")
    await db_session.commit()
    woke = await _last_turn(db_session, row)
    assert woke.id != before.id
    assert woke.payload["work_trigger"] == "comment"
    note = woke.payload["work_note"]
    assert "这件不用等了" in note and child.code in note and "carol" in note
    # 任务照旧等子任务：carol 答复后平台照常交回。
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "task"
    assert child.code in row.waiting_on["codes"]


async def test_start_wakes_the_lead_only_for_people_who_manage_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, carol, turn, row, child = await _waiting_on_person(db_session, monkeypatch)
    with pytest.raises(WorkTaskError) as refused:
        await execute.drive_start(db_session, row, carol)
    assert refused.value.status == 403

    await execute.drive_start(db_session, row, bob)
    await db_session.commit()
    woke = await _last_turn(db_session, row)
    assert woke.payload["work_trigger"] == "web"
    assert child.code in woke.payload["work_note"]


async def test_comment_on_the_awaited_child_goes_to_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, bob, carol, turn, row, child = await _waiting_on_person(db_session, monkeypatch)
    dave = await _person(db_session, "dave")
    before = await _last_turn(db_session, row)

    # 和这件子任务无关的人：不交给调度员。
    assert not await execute.tell_parent(db_session, child, dave, "随便说说")
    assert (await _last_turn(db_session, row)).id == before.id

    assert await execute.tell_parent(db_session, child, carol, "不用等我，按原口径")
    await db_session.commit()
    woke = await _last_turn(db_session, row)
    assert woke.payload["work_trigger"] == "child_comment"
    note = woke.payload["work_note"]
    assert child.code in note and "不用等我，按原口径" in note and "carol" in note


async def test_wake_at_wakes_the_lead_on_time(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    past = await _use(
        db_session, row, lead, turn, "wait_for", {"wake_at": "2020-01-01T00:00:00+08:00"}
    )
    assert past["error"] == "invalid_arguments"
    naive = await _use(db_session, row, lead, turn, "wait_for", {"wake_at": "2099-01-01T00:00:00"})
    assert naive["error"] == "invalid_arguments"

    at = utcnow() + timedelta(hours=2)
    # 没有在等的子任务时，只写 wake_at 也能停下。
    assert (await _use(db_session, row, lead, turn, "wait_for", {"wake_at": at.isoformat()}))["ok"]
    assert row.waiting_on["kind"] == "task" and row.waiting_on["codes"] == []
    assert "北京时间" in row.waiting_on["human_text"]
    await _finish_runs(db_session, row)
    await _age(db_session, row, 60)
    await db_session.commit()

    # 没到点：不叫，也不按「等的都有结果了却没交回」去叫。
    assert await patrol.judge(db_session, row, utcnow()) is None
    verdict = await patrol.judge(db_session, row, at + timedelta(minutes=1))
    assert verdict is not None and verdict.note.startswith(patrol.WAKE_HEAD)
    assert await patrol.tick(db_session, at + timedelta(minutes=1)) == 1
    await db_session.commit()
    woke = await _last_turn(db_session, row)
    assert woke.payload["work_trigger"] == "patrol"
    assert patrol.WAKE_HEAD in woke.payload["work_note"]


async def test_wake_at_is_only_for_the_lead(db_session, monkeypatch: pytest.MonkeyPatch):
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
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    at = (utcnow() + timedelta(hours=1)).isoformat()
    result = await _use(db_session, child, staff[0], turn, "wait_for", {"wake_at": at})
    assert result["error"] == "invalid_arguments"


async def test_comment_reaches_the_lead_while_its_turn_is_running(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """调度员这一轮正在做：能管这件事的人在任务页补的话排在这一轮后面交给它，和群里补充一样。"""
    lead, _, alice, bob, _, _, _, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    before = await _last_turn(db_session, row)

    assert not await execute.resume(db_session, row, carol, "随便说一句")
    assert (await _last_turn(db_session, row)).id == before.id

    assert await execute.resume(db_session, row, bob, "验收口径改成按天")
    await db_session.commit()
    woke = await _last_turn(db_session, row)
    assert woke.id != before.id and woke.payload["work_trigger"] == "comment"
    assert "验收口径改成按天" in woke.payload["work_note"]
    # 正在跑的那一轮收尾时看到在排队，以下一轮为准。
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "queue"
