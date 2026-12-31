"""上级任务完成或取消：下面还开着的子任务一并取消，在执行的先叫停；上级关了的子任务不再找人。"""

from __future__ import annotations

from sqlalchemy import func, select

from coreman.core.db.models import Bot, Task, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import agent_tools, flow, service, view
from tests.integration.test_work_task_subtasks import BASE, _fresh, _setup
from tests.integration.whose_helpers import needs


async def _child(
    db_session,
    parent: WorkTask,
    bot: Bot,
    alice: User,
    *,
    status: str,
    title: str = "子步骤",
) -> WorkTask:
    """AI 员工拆出来的一件子任务；waiting 时停下来等 alice（代表人）处理。"""
    row = WorkTask(
        title=title,
        status=status,
        source="agent",
        requester_bot_id=parent.assignee_bot_id,
        requester_name="上级员工",
        principal_user_id=alice.id,
        assignee_bot_id=bot.id,
        parent_id=parent.id,
        root_id=parent.root_id or parent.id,
        waiting_on=(
            {"kind": "human", "user_id": str(alice.id), "human_text": "卡住了：缺权限"}
            if status == "waiting"
            else None
        ),
    )
    db_session.add(row)
    await db_session.flush()
    return row


async def _needs(db_session, user: User) -> set[str]:
    return {t.code for t in await needs(db_session, user)}


async def test_cancelling_a_task_cancels_its_open_subtasks_and_stops_running_ones(
    db_session,
):
    lead, helper, alice, parent, turn = await _setup(db_session)
    made = await agent_tools.invoke(
        db_session,
        parent,
        lead,
        "create_task",
        {"title": "查退货率", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
        chat_task_id=turn.id,
        base_url=BASE,
    )
    assert "code" in made, made
    running = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    running.status = "in_progress"
    stuck = await _child(db_session, running, helper, alice, status="waiting", title="卡住的孙任务")
    finished = await _child(db_session, parent, helper, alice, status="done", title="做完的")
    await db_session.commit()
    assert stuck.code in await _needs(db_session, alice)

    # 关之前：详情页列出还在执行的，页面和命令行据此提示。
    shown = await view.detail(db_session, await _fresh(db_session, parent), alice)
    assert [r["code"] for r in shown["running_descendants"]] == [running.code]

    parent = await _fresh(db_session, parent)
    before = parent.status
    await service.cancel(db_session, parent, alice, "需求撤了")
    await flow.settle(
        db_session, parent, before_ask=None, before_status=before, actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()

    assert (await _fresh(db_session, running)).status == "cancelled"
    assert (await _fresh(db_session, stuck)).status == "cancelled"
    assert (await _fresh(db_session, stuck)).waiting_on is None
    assert (await _fresh(db_session, finished)).status == "done"
    assert stuck.code not in await _needs(db_session, alice)
    # 子任务那一轮被叫停。
    live = list(
        await db_session.scalars(select(Task).where(Task.session_key == f"work:{running.code}"))
    )
    assert live and all(t.cancel_requested_at is not None for t in live)
    # 上级任务上记了一笔：取消了哪些、叫停了哪些。
    note = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == parent.id, WorkTaskEvent.kind == "cascade"
        )
    )
    assert note is not None
    assert set(note.agent_detail["closed"]) == {running.code, stuck.code}
    assert note.agent_detail["stopped"] == [running.code]
    assert "已叫停" in note.human_text
    # 子任务上写明是随上级取消的。
    why = await db_session.scalar(
        select(WorkTaskEvent.human_text).where(
            WorkTaskEvent.work_task_id == stuck.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert why is not None and parent.code in why


async def test_lead_cancelling_a_subtask_also_cancels_its_children(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.dispatcher_bot_id = lead.id  # 调度员牵头的事才能取消它派出的子任务
    child = await _child(db_session, parent, helper, alice, status="waiting", title="中间层")
    grand = await _child(db_session, child, helper, alice, status="waiting", title="孙任务")
    await db_session.commit()

    out = await agent_tools.invoke(
        db_session,
        parent,
        lead,
        "cancel_task",
        {"code": child.code, "reason": "不做了"},
        chat_task_id=turn.id,
        base_url=BASE,
    )
    await db_session.commit()
    assert out["ok"] is True and grand.code in out["cascaded"]
    assert (await _fresh(db_session, grand)).status == "cancelled"
    assert grand.code not in await _needs(db_session, alice)


async def test_subtasks_left_under_a_closed_parent_no_longer_need_anyone(db_session):
    """级联之前留下的：上级已关、自己还开着，不再进待我处理。"""
    lead, helper, alice, parent, _ = await _setup(db_session)
    orphan = await _child(db_session, parent, helper, alice, status="waiting")
    await db_session.commit()
    assert orphan.code in await _needs(db_session, alice)

    parent = await _fresh(db_session, parent)
    parent.status = "cancelled"  # 直接改状态，不走级联：模拟历史数据
    await db_session.commit()
    assert orphan.code not in await _needs(db_session, alice)
    left = await db_session.scalar(
        select(func.count()).select_from(WorkTask).where(service.parent_open())
    )
    assert left == 1  # 只剩顶层那件
