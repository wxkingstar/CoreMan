"""任务群的负责人：开发类固定以技术负责人的身份做；别人用别的方式答复时交给调度员判断。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import Task, WorkTask
from coreman.core.work_tasks import execute, flow, service
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group, _use


async def _fresh(db_session, row: WorkTask) -> WorkTask:
    await db_session.refresh(row)
    return row


async def test_development_group_keeps_the_tech_owner_as_principal(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    # 建群时定的技术负责人是 bob：任务以他的身份做，alice 补充也不换。
    assert row.owners["tech"]["id"] == str(bob.id)
    assert row.principal_user_id == bob.id and row.principal_pinned
    assert not service.drive(row, alice.id)
    assert row.principal_user_id == bob.id

    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "改退货页面",
            "brief": "两步提交",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.principal_user_id == bob.id and child.principal_pinned
    assert not service.drive(child, alice.id)

    # 核实技术负责人换了人：改成 alice，之后以她的身份做。
    changed = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "公告写错了", "tech_owner_id": str(alice.id)},
    )
    assert changed["ok"], changed
    row = await _fresh(db_session, row)
    assert row.owners["tech"]["name"] == "alice" and row.principal_user_id == alice.id
    # 还开着的子任务跟着换代表人。
    child = await _fresh(db_session, child)
    assert child.principal_user_id == alice.id and child.principal_pinned
    # 改成操作类：不再锁定，谁补充就以谁的身份做。
    await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "x", "goal_kind": "operation"},
    )
    row = await _fresh(db_session, row)
    assert not row.principal_pinned and service.drive(row, bob.id)


async def test_lead_hears_who_is_waited_on_and_the_risk_rule(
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
            "title": "提供入账样本",
            "brief": "脱敏字段",
            "assignee": {"type": "human", "id": str(alice.id)},
        },
    )
    note = await dispatch._speaker_notes(db_session, row, alice.id, "alice")
    # alice 还有在等她接手的事：调度员要判断她这条话是不是答复；她不是代表人，有风险先问 bob。
    assert made["code"] in note and "resolve_task" in note
    assert "技术负责人bob" in note and "ask_human" in note
    # bob 是代表人、也没有在等他的事：不用补。
    assert await dispatch._speaker_notes(db_session, row, bob.id, "bob") == ""


async def test_lead_resolves_a_person_task_answered_another_way(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    to_person = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "提供入账样本",
            "brief": "脱敏字段",
            "assignee": {"type": "human", "id": str(alice.id)},
        },
    )
    to_bot = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "create_task",
        {
            "title": "分析附件",
            "brief": "看明细",
            "assignee": {"type": "bot", "id": str(staff[0].id)},
        },
    )
    refused = await _use(
        db_session, row, lead, cipher, turn, "resolve_task", {"code": to_bot["code"], "result": "x"}
    )
    assert refused["error"] == "invalid_arguments" and "cancel_task" in refused["message"]
    done = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "resolve_task",
        {"code": to_person["code"], "result": "alice 发了银行收款明细"},
    )
    assert done["ok"], done
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == to_person["code"]))
    assert child.status == "done" and child.ask is None
    assert child.summary == "alice 发了银行收款明细"


async def test_other_on_an_agent_handed_task_goes_back_to_the_lead(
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
            "title": "提供入账样本",
            "brief": "脱敏字段",
            "assignee": {"type": "human", "id": str(alice.id)},
        },
    )
    await _use(db_session, row, lead, cipher, turn, "wait_for", {})
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.ask["kind"] == "accept"
    before = child.status
    # 她没点「接受」，选「其他」说已经给了：交回调度员判断，问题还留着，之后照样可以接。
    await execute.answer(
        db_session,
        child,
        alice,
        ask_id=child.ask["id"],
        option="other",
        text="我提供了银行收款明细",
        channel="feishu",
    )
    await flow.settle(
        db_session, child, before_ask=None, before_status=before, actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    child = await _fresh(db_session, child)
    assert child.status == "waiting" and child.ask is not None
    resumed = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "resume",
        )
    )
    assert resumed is not None and "我提供了银行收款明细" in resumed.payload["work_note"]


async def test_someone_else_speaking_in_a_pinned_group_still_reaches_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """代表人锁定为 bob：alice 在群里说的话照样交给员工，以 bob 的身份做，并写明是 alice 说的。"""
    from types import SimpleNamespace

    from coreman.runtime.worker.chat import work

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert row.assignee_bot_id == lead.id and row.principal_user_id == bob.id
    await dispatch.hand_off(
        db_session,
        row,
        event_id=turn.inbound_event_id,
        requester_pid="ou_alice",
        note="alice：改名",
    )
    await db_session.commit()
    queued = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "dispatch",
        )
    )
    ctx = SimpleNamespace(task=queued, turn_notes=[])
    resolved = await work.resolve(db_session, ctx)
    assert resolved is not None
    intake = resolved[0]
    assert intake.speaker.user_id == bob.id
    assert any("alice发的" in n for n in ctx.turn_notes)
