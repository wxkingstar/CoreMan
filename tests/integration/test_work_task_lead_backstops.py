"""牵头的事别停着：员工交回了 PR 的事转给调度员推到上线；还有子任务开着不能交付；
停下等人时子任务有了没人看的动静，巡检叫醒调度员。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import Task, WorkTask, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import patrol
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.test_work_task_patrol import _age, _finish_runs

PR = "https://github.com/acme/web/pull/720"


async def _staff_task(db_session, row: WorkTask, lead, staff, alice, **fields) -> WorkTask:
    """调度员在群里直接派给员工的一件事（不是它自己牵头）。"""
    task = WorkTask(
        title="修复活动页返回跳错",
        status="in_progress",
        platform="feishu",
        chat_id=row.chat_id,
        tracked=True,
        dispatcher_bot_id=lead.id,
        assignee_bot_id=staff.id,
        requester_user_id=alice.id,
        principal_user_id=alice.id,
        claimed_at=utcnow(),
        **fields,
    )
    db_session.add(task)
    await db_session.commit()
    return task


async def _ends(db_session, task: WorkTask, bot, turn, text: str) -> None:
    ctx = SimpleNamespace(task=SimpleNamespace(id=turn.id, payload={}), public_base_url=BASE)
    intake = SimpleNamespace(session_key=f"work:{task.code}", bot=bot)
    await work.final_transition(
        db_session, ctx, intake, Verdict("success", "succeeded", None, None, text), ""
    )
    await db_session.commit()
    await db_session.refresh(task)


async def test_a_delivered_pr_goes_to_the_dispatcher_to_ship(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    task = await _staff_task(db_session, row, lead, staff[0], alice)
    await _ends(
        db_session, task, staff[0], turn, f"{task.code} 完成：分支环境验证通过，等审核合并 {PR}"
    )
    assert task.assignee_bot_id == lead.id and task.status == "waiting"
    handed = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{task.code}", Task.bot_id == lead.id)
    )
    assert handed is not None and handed.payload["work_trigger"] == "handoff"
    assert PR in handed.payload["work_note"] and "development" in handed.payload["work_note"]

    # 没有 PR，或已经定成操作类的：照常算做完。
    plain = await _staff_task(db_session, row, lead, staff[0], alice)
    await _ends(db_session, plain, staff[0], turn, f"{plain.code} 完成：查好了，退货率 4.2%")
    assert plain.status == "done" and plain.assignee_bot_id == staff[0].id
    operation = await _staff_task(db_session, row, lead, staff[0], alice, goal_kind="operation")
    await _ends(db_session, operation, staff[0], turn, f"{operation.code} 完成：已评审 {PR}")
    assert operation.status == "done" and operation.assignee_bot_id == staff[0].id


async def test_the_lead_cannot_deliver_with_subtasks_still_open(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.goal_kind = "operation"
    await db_session.commit()
    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "改页面",
            "brief": "两步提交",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    result = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "submit_result",
        {"result": "做完了", "output": "做完了", "digest": "做完了", "report": "做完了"},
    )
    assert made["code"] in str(result) and "cancel_task" in str(result)


async def test_patrol_wakes_a_lead_waiting_on_people_when_subtasks_moved(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "造测试单",
            "brief": "零元子单",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    # 调度员这一轮停下等人（卡住、等确认），不在等子任务。
    row.status = "waiting"
    row.waiting_on = {"kind": "human", "human_text": "等确认测试口径"}
    await _finish_runs(db_session, row)
    # 它上一轮在一小时前开始。
    db_session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=lead.id,
            chat_task_id=turn.id + 1000,
            session_key=f"work:{row.code}",
            trigger="resume",
            status="waiting",
            started_at=utcnow() - timedelta(minutes=60),
            ended_at=utcnow() - timedelta(minutes=59),
        )
    )
    await db_session.execute(
        update(WorkTaskRun)
        .where(WorkTaskRun.work_task_id == row.id)
        .values(started_at=utcnow() - timedelta(minutes=60))
    )
    await _age(db_session, row, 60)
    await _age(db_session, child, 10)
    await db_session.commit()
    assert await patrol.judge(db_session, row, utcnow()) is None

    await _age(db_session, child, 31)
    verdict = await patrol.judge(db_session, row, utcnow())
    assert verdict is not None and verdict.stalled
    assert child.code in verdict.note and "等确认测试口径" in verdict.note

    # 子任务的动静在它上一轮之前：它看过了，不再叫。
    await _age(db_session, child, 90)
    assert await patrol.judge(db_session, row, utcnow()) is None
