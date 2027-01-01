"""牵头的事别停着：员工交回了 PR 的事转给调度员推到上线；还有子任务开着不能交付；
停下等人时子任务有了没人看的动静，巡检叫醒调度员。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import Task, UserReached, WorkTask, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, patrol
from coreman.core.work_tasks.merge_review import PullRequest
from coreman.core.work_tasks.service import WorkTaskError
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


async def _planned(db_session, row: WorkTask, lead, staff) -> WorkTask:
    """调度员交付时安排给员工接着做的事，已经叫开工。"""
    item = {"kind": "ai", "to_id": str(staff.id), "to_name": staff.name, "text": "修翻页顺序"}
    await aftercare.route(db_session, row, [item], bot=lead, result="已上线", base_url=BASE)
    for one in await aftercare.unstarted(db_session, row):
        made = await aftercare._ai(db_session, row, one.item, "已上线")
        aftercare._relate(row, made.code)
        aftercare._mark(one, code=made.code)
    task = await db_session.scalar(
        select(WorkTask).where(WorkTask.related_codes.any(row.code)).order_by(WorkTask.id.desc())
    )
    # 开工后回复发在员工和代表人的私聊里，不在原来的群里。
    task.status, task.claimed_at = "in_progress", utcnow()
    task.platform, task.chat_id = "feishu", "oc_private"
    await db_session.commit()
    return task


async def test_a_planned_follow_up_with_a_pr_goes_back_to_the_dispatcher(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    task = await _planned(db_session, row, lead, staff[0])
    assert task.dispatcher_bot_id is None
    await _ends(db_session, task, staff[0], turn, f"{task.code} 完成：测试分支上对得上 {PR}")
    assert task.status == "waiting" and task.closed_at is None
    assert task.assignee_bot_id == task.dispatcher_bot_id == lead.id
    assert task.chat_id == row.chat_id and task.owners == row.owners
    # 定了技术负责人：代表人和任务群里一样固定为他。
    assert task.principal_pinned and str(task.principal_user_id) == row.owners["tech"]["id"]
    # 平台定成开发类，没上线调度员也交付不了。
    assert task.goal_kind == "development"
    done = {"result": "做完了", "output": "做完了", "digest": "做完了"}
    refused = await _use(db_session, task, lead, cipher, turn, "submit_result", done)
    assert "上线才算完" in str(refused)
    # 不用上线的（例如只是评审）改成操作类就能交付。
    changed = await _use(
        db_session,
        task,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "只是评审别人的 PR", "goal_kind": "operation"},
    )
    assert changed.get("ok"), changed
    delivered = await _use(db_session, task, lead, cipher, turn, "submit_result", done)
    assert delivered.get("ok"), delivered


async def test_a_planned_follow_up_of_a_follow_up_is_traced_to_the_dispatcher(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    first = await _planned(db_session, row, lead, staff[0])
    # 没有 PR 的照常算做完，不经调度员。
    await _ends(db_session, first, staff[0], turn, f"{first.code} 完成：查清了原因")
    assert first.status == "done" and first.dispatcher_bot_id is None
    second = await _planned(db_session, first, staff[0], staff[0])
    assert (await aftercare.led_origin(db_session, second)).id == row.id


async def test_a_pr_that_cannot_reach_the_dispatcher_waits_for_the_principal(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    disabled = await _planned(db_session, row, lead, staff[0])
    refused = await _planned(db_session, row, lead, staff[0])
    lead.enabled = False
    await db_session.commit()
    await _ends(db_session, disabled, staff[0], turn, f"{disabled.code} 完成：测过了 {PR}")
    lead.enabled = True
    await db_session.commit()

    async def no(*args, **kwargs):
        raise WorkTaskError(409, "代表人用不了它")

    monkeypatch.setattr(work.execute, "start", no)
    await _ends(db_session, refused, staff[0], turn, f"{refused.code} 完成：测过了 {PR}")
    for task in (disabled, refused):
        assert task.status == "waiting" and task.closed_at is None
        assert task.waiting_on["kind"] == "human"
        assert task.waiting_on["user_id"] == str(task.principal_user_id)
        assert task.assignee_bot_id == staff[0].id and task.goal_kind is None
        assert task.chat_id == "oc_private"


async def test_a_pr_still_reaches_the_dispatcher_when_the_group_is_gone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """原来的群解散了，或本来就是在私聊里派的：一样转给调度员推到上线，要人定的私聊发卡片。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    task = await _planned(db_session, row, lead, staff[0])
    row.chat_id = None
    # 有私聊可回也不出声：不把过程发到代表人的私聊里。
    db_session.add(
        UserReached(bot_id=lead.id, user_id=task.principal_user_id, platform_chat_id="oc_dm")
    )
    await db_session.commit()
    await _ends(db_session, task, staff[0], turn, f"{task.code} 完成：测过了 {PR}")
    assert task.assignee_bot_id == task.dispatcher_bot_id == lead.id
    assert task.chat_id is None and task.goal_kind == "development"
    handed = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{task.code}", Task.bot_id == lead.id)
    )
    assert handed.payload["work_trigger"] == "handoff" and handed.payload["work_silent"] is True


@pytest.mark.parametrize(
    ("pr", "noted"),
    [
        (PullRequest("t", "abc", "open", False), True),
        (PullRequest("t", "abc", "closed", True), False),
        (None, False),
    ],
)
async def test_a_task_given_straight_to_an_employee_still_finishes(
    db_session, monkeypatch: pytest.MonkeyPatch, pr, noted
):
    """没有调度员的事不拦：照常完成，只写明 PR 还没合并。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    task = await _staff_task(db_session, row, lead, staff[0], alice)
    task.dispatcher_bot_id = None
    await db_session.commit()

    async def read(url: str):
        return pr

    monkeypatch.setattr(work.merge_review, "read", read)
    await _ends(db_session, task, staff[0], turn, f"{task.code} 完成：测过了{'好' * 200} {PR}")
    assert task.status == "done" and task.assignee_bot_id == staff[0].id
    assert task.summary.endswith("（PR #720 还没合并）") is noted
    assert len(task.summary) <= work.SUMMARY_LIMIT
