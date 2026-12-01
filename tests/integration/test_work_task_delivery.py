"""开发类以上线为终点（阶段、拍板人、上线证据、以拍板人身份派活），有一个结果就醒，过了截止叫一次。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import Task, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery, flow, patrol
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

SUBMIT = {"result": "已上线", "output": "完整输出", "digest": "记要", "report": "完整汇报"}


async def _ask_and_answer(db_session, row, lead, turn, person):
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "同意合并并发布吗？",
            "options": ["同意", "先不"],
            "context": "PR 已过测试环境验证",
            "to_user_id": str(person.id),
        },
    )
    assert asked.get("code"), asked
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    question.status, question.ask = "done", None
    await db_session.flush()
    return question


async def test_development_task_ends_only_when_released(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert row.goal_kind == "development"
    early = await _use(db_session, row, lead, turn, "submit_result", SUBMIT)
    assert early["error"] == "invalid_arguments" and "上线" in early["message"]

    bad = await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open"})
    assert bad["error"] == "invalid_arguments"
    pr = "https://git.example.com/o/r/pull/7"
    assert (
        await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": pr})
    )["ok"]
    assert "**已开 PR**" in delivery.line(row)

    # 拍板人必须在这件事里回答过问题。
    nobody = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "merge_approved", "approver_id": str(bob.id)},
    )
    assert nobody["error"] == "invalid_arguments"
    await _ask_and_answer(db_session, row, lead, turn, bob)
    for stage in ("merge_approved", "merged", "release_approved"):
        args = {"stage": stage, "approver_id": str(bob.id)} if "approved" in stage else {}
        args.setdefault("stage", stage)
        assert (await _use(db_session, row, lead, turn, "record_stage", args))["ok"], stage

    # 上线要证据。
    missing = await _use(db_session, row, lead, turn, "record_stage", {"stage": "released"})
    assert missing["error"] == "invalid_arguments"
    released = await _use(
        db_session,
        row,
        lead,
        turn,
        "record_stage",
        {"stage": "released", "url": "https://ci.example.com/run/1", "version": "1.2.3"},
    )
    assert released["ok"]
    assert row.delivery["version"] == "1.2.3" and row.delivery["merge_approved_by"] == str(bob.id)
    assert delivery.released(row)


async def test_work_is_done_as_the_approver(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    await _ask_and_answer(db_session, row, lead, turn, bob)
    task = {
        "title": "合并并发布",
        "brief": "合并 PR 后发布",
        "assignee": {"type": "bot", "id": str(staff[0].id)},
    }
    refused = await _use(
        db_session, row, lead, turn, "create_task", {**task, "on_behalf_of": str(carol.id)}
    )
    assert refused["error"] == "invalid_arguments"
    made = await _use(
        db_session, row, lead, turn, "create_task", {**task, "on_behalf_of": str(bob.id)}
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.principal_user_id == bob.id


async def test_wake_on_any_hands_back_the_first_result(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    codes = []
    for i in range(2):
        made = await _use(
            db_session,
            row,
            lead,
            turn,
            "create_task",
            {
                "title": f"第 {i} 件",
                "brief": "互不依赖",
                "assignee": {"type": "bot", "id": str(staff[i].id)},
            },
        )
        codes.append(made["code"])
    assert (await _use(db_session, row, lead, turn, "wait_for", {"wake_on": "any"}))["ok"]
    await _finish_runs(db_session, row)
    first = await db_session.scalar(select(WorkTask).where(WorkTask.code == codes[0]))
    before = first.status
    first.status, first.summary = "done", "第一件做完了"
    await flow.settle(
        db_session, first, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    await db_session.commit()
    resumed = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    assert resumed.payload.get("work_trigger") == "resume"
    assert codes[0] in resumed.payload.get("work_note", "")
    assert codes[1] not in resumed.payload.get("work_note", "")


async def test_overdue_wakes_the_lead_once(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    due = (utcnow() - timedelta(minutes=5)).isoformat()
    assert (
        await _use(db_session, row, lead, turn, "update_task", {"detail": "定截止", "due_at": due})
    )["ok"]
    await _finish_runs(db_session, row)
    # 球在人手里也叫：过了截止就看一眼。
    row.status, row.waiting_on = "waiting", {"kind": "human"}
    await db_session.commit()
    verdict = await patrol.judge(db_session, row, utcnow())
    assert verdict is not None and verdict.note.startswith(patrol.OVERDUE_HEAD)
    assert await patrol.tick(db_session, utcnow()) == 1
    await db_session.commit()
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "waiting", {"kind": "human"}
    await db_session.commit()
    assert await patrol.judge(db_session, row, utcnow()) is None
