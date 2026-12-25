"""牵头的事：一轮回答没交付不算做完；验收时写了自己的话交回调度员；「其他」之后卡片换新。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import Task, WorkTask, WorkTaskRun
from coreman.core.work_tasks import cards, execute, flow, service
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group, _use


async def _turn_ends(db_session, row: WorkTask, lead, turn, text: str) -> None:
    ctx = SimpleNamespace(task=SimpleNamespace(id=turn.id, payload={}), public_base_url=BASE)
    intake = SimpleNamespace(session_key=f"work:{row.code}", bot=lead)
    await work.final_transition(
        db_session, ctx, intake, Verdict("success", "succeeded", None, None, text), ""
    )
    await db_session.commit()
    await db_session.refresh(row)


async def _idle(db_session, row: WorkTask) -> None:
    """这一轮开工了：不在排队、不在等子任务。"""
    row.status, row.waiting_on = "in_progress", None
    await db_session.execute(
        update(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id).values(status="running")
    )
    await db_session.commit()


async def test_a_lead_reply_without_submit_is_not_a_delivery(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _idle(db_session, row)
    # 有人在群里问它为什么拉某人：它答了一句，没有 submit_result。
    await _turn_ends(db_session, row, lead, turn, "拉前端员工进群是为了接手页面开发。")
    assert row.status == "in_progress" and row.ask is None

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
    await _idle(db_session, row)
    # 开发类没上线：开头写了「完成」也不算，接着等还没结束的子任务。
    await _turn_ends(db_session, row, lead, turn, f"{row.code} 完成：都做好了")
    assert row.status == "waiting"
    assert row.waiting_on == {"kind": "task", "codes": [made["code"]], "wake_on": "any"}


async def test_other_on_a_review_goes_back_to_the_lead(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    service.to_review(row, "拉前端员工进群是为了接手页面开发")
    await db_session.commit()
    reviewer = await db_session.get(type(alice), row.reviewer_user_id)
    before = row.status
    await execute.answer(
        db_session,
        row,
        reviewer,
        ask_id=row.ask["id"],
        option="other",
        text="页面开发由前端员工负责",
        channel="feishu",
    )
    await flow.settle(
        db_session, row, before_ask=None, before_status=before, actor_id=reviewer.id, base_url=BASE
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.ask is None and row.status != "review"
    again = await db_session.scalar(
        select(Task)
        .where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "remark",
        )
        .order_by(Task.id.desc())
    )
    assert again is not None and "页面开发由前端员工负责" in again.payload["work_note"]


async def test_other_keeps_the_question_with_a_new_card(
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
            "title": "提供样本",
            "brief": "脱敏字段",
            "assignee": {"type": "human", "id": str(alice.id)},
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    first = child.ask["id"]
    await execute.answer(
        db_session, child, alice, ask_id=first, option="other", text="已发文件", channel="feishu"
    )
    await db_session.commit()
    # 问题还在，换了编号、写明收到了什么：卡片重画，输入框清空。
    assert child.ask["id"] != first and child.ask["noted"] == "alice：已发文件"
    elements = cards.ask_elements(child, child.ask)
    shown = [e["text"]["content"] for e in elements if e.get("tag") == "div"]
    assert "已收到：alice：已发文件" in shown
    (form,) = [e for e in elements if e.get("tag") == "form"]
    labels = [
        c["elements"][0]["text"]["content"]
        for row_ in form["elements"]
        for c in row_.get("columns", [])
        if c["elements"][0].get("tag") == "button"
    ]
    # 「已完成」「交给 AI 试试」「不该我做」并排，输入框旁边的按钮叫「提交」。
    assert labels == ["已完成", "交给 AI 试试", "不该我做", "提交"]
