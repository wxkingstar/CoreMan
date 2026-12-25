"""任务群的负责人：开发类固定以技术负责人的身份做；别人用别的方式答复时交给调度员判断。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.bus import streams
from coreman.core.chat import dispatch
from coreman.core.db.models import Task, WorkTask
from coreman.core.work_tasks import agent_tools, cards, execute, flow, gate, service
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group, _use
from tests.integration.test_work_task_patrol import _finish_runs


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


async def test_lead_hears_who_is_waited_on(db_session, monkeypatch: pytest.MonkeyPatch):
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
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    note = await dispatch._waiting_notes(db_session, row, [str(alice.id)])
    # alice 还有在等她接手的事：调度员要判断她这批话是不是答复。
    assert made["code"] in note and "resolve_task" in note
    # bob 没有在等他的事：不用补。
    assert await dispatch._waiting_notes(db_session, row, [str(bob.id)]) == ""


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
            "human_only": "要他本人联系",
            "human_reason": "account",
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
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    await _use(db_session, row, lead, cipher, turn, "wait_for", {})
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.ask["kind"] == "accept"
    before = child.status
    await _finish_runs(db_session, row)  # 那一轮结束了，之后她才答
    # 她没点「已完成」，选「其他」说已经给了：交回调度员判断，问题还留着，之后照样可以点。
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


async def _discussion(db_session, row, speaker, speakers):
    """有人在任务群里讨论：平台交给牵头调度员的那一轮（讨论汇总）。"""
    await dispatch.hand_off(
        db_session,
        row,
        event_id=(await db_session.scalar(select(Task).order_by(Task.id))).inbound_event_id,
        requester_pid=f"ou_{speaker.login_name}",
        note=f"{speaker.login_name}：页面改叫 Bank Deposits",
        discussion=[str(u.id) for u in speakers],
        dedupe=uuid.uuid4().hex,
    )
    await db_session.commit()
    return await db_session.scalar(
        select(Task)
        .where(Task.session_key == f"work:{row.code}", Task.payload["work_mode"].astext != "")
        .order_by(Task.id.desc())
        .limit(1)
    )


async def test_someone_else_speaking_makes_a_discussion_turn(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """技术负责人 bob 固定：两位负责人之外的 alice 说话不换代表人，交给调度员的是一轮讨论汇总。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.status, row.waiting_on = "in_progress", None
    row.owners = {**row.owners, "requirement": {"id": str(uuid.uuid4()), "name": "carol"}}
    await db_session.commit()
    await dispatch.record(
        db_session,
        plan=dispatch.Plan(action="append", task_code=row.code, note="alice：改个名字"),
        dispatcher=lead,
        chat_id=row.chat_id,
        event_id=turn.inbound_event_id,
        requester_id=alice.id,
        requester_name="alice",
        staff=[],
        decision_id=None,
        chat_task_id=turn.id,
        live=True,
        requester_pid="ou_alice",
    )
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id
    queued = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "dispatch",
        )
    )
    assert queued.payload["work_mode"] == "discussion"
    assert queued.payload["work_speakers"] == [str(alice.id)]

    # 开轮时不因为说话的不是代表人而拦下。
    from types import SimpleNamespace

    from coreman.runtime.worker.chat import work

    resolved = await work.resolve(db_session, SimpleNamespace(task=queued, turn_notes=[]))
    assert resolved is not None and resolved[0].speaker.user_id == alice.id


async def test_the_requirement_owner_speaking_goes_straight_to_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """需求负责人 alice 在群里说话：不走讨论汇总、不出确认卡，这一轮以她的身份做，代表人不变。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    assert row.owners["requirement"]["id"] == str(alice.id)
    assert dispatch.speaks_directly(row, alice.id) and not dispatch.speaks_directly(row, bob.id)
    await dispatch.record(
        db_session,
        plan=dispatch.Plan(action="append", task_code=row.code, note="alice：图标改成选填"),
        dispatcher=lead,
        chat_id=row.chat_id,
        event_id=turn.inbound_event_id,
        requester_id=alice.id,
        requester_name="alice",
        staff=[],
        decision_id=None,
        chat_task_id=turn.id,
        live=True,
        requester_pid="ou_alice",
    )
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id and row.principal_pinned
    queued = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "dispatch",
        )
    )
    assert "work_mode" not in queued.payload
    assert queued.payload["work_triggered_by"] == {"act_as": str(alice.id), "act_as_name": "alice"}

    from types import SimpleNamespace

    from coreman.runtime.worker.chat import work

    ctx = SimpleNamespace(task=queued, turn_notes=[])
    resolved = await work.resolve(db_session, ctx)
    assert resolved is not None and resolved[0].speaker.user_id == alice.id
    # 没有被改成讨论汇总：这一轮能照常派活、问人。
    assert not work.discussing(ctx)
    row = await _fresh(db_session, row)
    assert "没交出去" not in str((row.waiting_on or {}).get("human_text") or "")


async def test_several_requirement_owners_are_heard_alike(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """需求负责人登记几位：每位说的话都直接交给调度员，合并之前的事谁答都算数。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol, dave = await _person(db_session, "carol"), await _person(db_session, "dave")
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()

    async def update(ids: list[str] | str) -> dict:
        args = {"detail": "x", "requirement_owner_ids": ids}
        result = await _use(db_session, row, lead, cipher, turn, "update_task", args)
        await _fresh(db_session, row)
        return result

    ask = {"question": "叫什么？", "options": ["A", "B"], "context": "背景", "must": "only_he"}
    made = await _use(db_session, row, lead, cipher, turn, "ask_human", ask)
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert not service.can_answer(question, carol)

    dave.status = "disabled"
    await db_session.commit()
    everyone = [str(uuid.uuid4()) for _ in range(gate.OWNERS_MAX + 1)]
    for wrong in ([], str(carol.id), [str(carol.id), str(dave.id)], everyone):
        assert (await update(wrong))["error"] == "invalid_arguments"
    assert gate.requirement_owners(row) == [str(alice.id)]

    # 同一个人写了两遍的只算一位。
    assert (await update([str(alice.id), str(carol.id), str(carol.id)]))["ok"]
    assert gate.requirement_owners(row) == [str(alice.id), str(carol.id)]
    assert row.owners["tech"]["id"] == str(bob.id) and row.principal_user_id == bob.id
    assert dispatch.speaks_directly(row, carol.id) and not dispatch.speaks_directly(row, dave.id)
    # 已经问出去的那张卡，她也点得动。
    question = await _fresh(db_session, question)
    assert service.can_answer(question, carol)
    assert "ou_carol" in await cards.answerers(db_session, question.ask, [], None)

    # 她说的话不走讨论汇总：以她的身份交给调度员，调度员看得到登记了谁。
    await dispatch.record(
        db_session,
        plan=dispatch.Plan(action="append", task_code=row.code, note="carol：列表页也有这个问题"),
        dispatcher=lead,
        chat_id=row.chat_id,
        event_id=turn.inbound_event_id,
        requester_id=carol.id,
        requester_name="carol",
        staff=[],
        decision_id=None,
        chat_task_id=turn.id,
        live=True,
        requester_pid="ou_carol",
    )
    await db_session.commit()
    queued = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_trigger"].astext == "dispatch",
        )
    )
    assert "work_mode" not in queued.payload
    assert queued.payload["work_triggered_by"] == {"act_as": str(carol.id), "act_as_name": "carol"}
    ctx = SimpleNamespace(
        task=queued, turn_notes=[], public_base_url=BASE, cipher=cipher, work_board={}
    )
    intake = (await work.resolve(db_session, ctx))[0]
    text = await work.note(db_session, ctx, intake)
    assert "平台登记的负责人：需求负责人：alice、carol；技术负责人：bob" in text
    assert "carol：列表页也有这个问题" in text

    # 名单是完整的：只写一位就换成那一位。
    assert (await update([str(carol.id)]))["ok"]
    assert gate.MORE_OWNERS not in row.owners
    assert not dispatch.speaks_directly(row, alice.id)


async def test_only_the_lead_names_requirement_owners(db_session, monkeypatch: pytest.MonkeyPatch):
    """自己说是负责人不算数：讨论汇总那一轮登记不了；没有负责人的事也不用登记。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    args = {"detail": "x", "requirement_owner_ids": [str(carol.id)]}
    talk = await _discussion(db_session, row, carol, [carol])
    refused = await _use(db_session, row, lead, cipher, talk, "update_task", args)
    assert refused["error"] == "refused"
    row.owners = None
    await db_session.commit()
    refused = await _use(db_session, row, lead, cipher, turn, "update_task", args)
    assert refused["error"] == "invalid_arguments"
    assert (await _fresh(db_session, row)).owners is None


async def test_the_conclusion_goes_to_the_next_requirement_owner_when_the_first_left(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    row.owners = {**row.owners, gate.MORE_OWNERS: [{"id": str(carol.id), "name": "carol"}]}
    alice.status = "disabled"
    await db_session.commit()
    talk = await _discussion(db_session, row, bob, [bob])
    plan = {"summary": "页面改名", "plan": "派开发员工改"}
    made = await _use(db_session, row, lead, cipher, talk, "propose_plan", plan)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.ask["to_user_id"] == str(carol.id)


async def test_discussion_turn_only_summarizes_and_asks_the_requirement_owner(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    talk = await _discussion(db_session, row, alice, [alice])
    names = {t["name"] for t in agent_tools.definitions(group_lead=True, discussion=True)}
    assert names == set(agent_tools.DISCUSSION_TOOLS)
    assert "propose_plan" not in {t["name"] for t in agent_tools.definitions(group_lead=True)}
    # 不以谁的身份做事：派活被拦下。
    refused = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "create_task",
        {"title": "改名", "brief": "x", "assignee": {"type": "bot", "id": str(staff[0].id)}},
    )
    assert refused["error"] == "refused" and "propose_plan" in refused["message"]

    first = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "alice 提议页面改叫 Bank Deposits", "plan": "派 Selling 改页面名"},
    )
    assert first["version"] == 1, first
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    # 合并之前归驱动这件事的人：确认卡发给需求负责人 alice，不找技术负责人 bob。
    assert child.assignee_user_id == alice.id and child.ask["to_user_id"] == str(alice.id)
    old_ask = child.ask["id"]

    # 确认前又讨论了：同一件确认事项换成最新结论，旧卡作废。
    talk = await _discussion(db_session, row, alice, [alice])
    second = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "alice 改口：叫 Incoming Funds", "plan": "派 Selling 改页面名"},
    )
    assert second["code"] == first["code"] and second["version"] == 2
    child = await _fresh(db_session, child)
    assert child.ask["id"] != old_ask and "Incoming Funds" in child.ask["context"]
    with pytest.raises(service.WorkTaskError):
        await execute.answer(
            db_session, child, alice, ask_id=old_ask, option="o1", text="", channel="feishu"
        )

    # 普通轮次没有 propose_plan。
    assert (await _use(db_session, row, lead, cipher, turn, "propose_plan", {}))["error"] == (
        "refused"
    )

    # alice 点了最新一版：交回调度员，以 alice（确认人）的身份推进，带上讨论结论。
    row = await _fresh(db_session, row)
    row.status = "waiting"
    row.waiting_on = {"kind": "task", "codes": [child.code], "wake_on": "any"}
    child = await _fresh(db_session, child)
    await execute.answer(
        db_session, child, alice, ask_id=child.ask["id"], option="o1", text="", channel="feishu"
    )
    await flow.settle(
        db_session, child, before_ask=None, before_status="todo", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    resumed = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}", Task.payload["work_trigger"].astext == "resume"
        )
    )
    assert resumed.user_id == alice.id
    assert resumed.payload["work_triggered_by"]["act_as"] == str(alice.id)
    assert "Incoming Funds" in resumed.payload["work_note"]


async def test_discussion_without_a_requirement_owner_asks_the_tech_owner(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.owners = {"tech": row.owners["tech"]}
    await db_session.flush()
    talk = await _discussion(db_session, row, alice, [alice])
    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "alice 提议改页面名", "plan": "派开发员工改页面名"},
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.ask["to_user_id"] == str(bob.id)


async def test_an_answer_resumes_as_the_person_who_answered(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "ask_human",
        {
            "question": "页面用哪个名字？",
            "options": ["A", "B"],
            "context": "x",
            "must": "only_he",
            "to_user_id": str(alice.id),
        },
    )
    await _use(db_session, row, lead, cipher, turn, "wait_for", {})
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await execute.answer(
        db_session, child, alice, ask_id=child.ask["id"], option="o2", text="", channel="feishu"
    )
    await flow.settle(
        db_session, child, before_ask=None, before_status="todo", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    resumed = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}", Task.payload["work_trigger"].astext == "resume"
        )
    )
    assert resumed.user_id == alice.id
    assert resumed.payload["work_triggered_by"]["act_as"] == str(alice.id)
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id

    # 以答复人身份交回的那一轮开轮时不拦。
    from types import SimpleNamespace

    from coreman.runtime.worker.chat import work

    resolved = await work.resolve(db_session, SimpleNamespace(task=resumed, turn_notes=[]))
    assert resolved is not None and resolved[0].speaker.user_id == alice.id


async def test_discussion_resolves_only_what_its_speakers_owed(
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
            "brief": "x",
            "assignee": {"type": "human", "id": str(alice.id)},
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    talk = await _discussion(db_session, row, bob, [bob])
    refused = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "resolve_task",
        {"code": made["code"], "result": "给了"},
    )
    assert refused["error"] == "invalid_arguments"
    talk = await _discussion(db_session, row, alice, [alice])
    done = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "resolve_task",
        {"code": made["code"], "result": "给了"},
    )
    assert done["ok"], done


async def test_progress_someone_is_waiting_for_is_sent_to_them_in_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """有人在等的进展（他要的报告出来了）：除了写在卡上，另在群里发一条 @ 他。"""
    from coreman.core.db.models import OutboxItem, UserIdentity, WorkTaskEvent

    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    if (
        await db_session.scalar(
            select(UserIdentity.id).where(
                UserIdentity.user_id == alice.id, UserIdentity.platform == "feishu"
            )
        )
        is None
    ):
        db_session.add(
            UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="alice_pid")
        )
        await db_session.flush()
    text = "来源对照报告出来了：https://example.com/report"
    # 没有给人看的那一句：没有东西可发。
    bad = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "x", "notify_user_id": str(alice.id)},
    )
    assert not bad.get("ok"), bad
    done = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "报告已交回", "human_text": text, "notify_user_id": str(alice.id)},
    )
    assert done["ok"], done
    event = await db_session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "progress")
        .order_by(WorkTaskEvent.id.desc())
    )
    assert event.agent_detail["notified"] == str(alice.id)
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:notify:{event.id}")
    )
    assert sent is not None and sent.bot_id == lead.id
    assert sent.target["chat_id"] == row.chat_id
    assert sent.payload["markdown"] == text and sent.payload["_mention_user_id"]
    # 例行进展不填：只更新卡片，不另发消息。
    await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "update_task",
        {"detail": "y", "human_text": "在等评审"},
    )
    count = len(
        list(
            await db_session.scalars(
                select(OutboxItem.id).where(
                    OutboxItem.dedupe_key.like(f"work-task:{row.id}:notify:%")
                )
            )
        )
    )
    assert count == 1


async def test_discussion_asks_whoever_reported_the_problem(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """T-424：群里别人报的问题，确认卡发给报告人，不找需求负责人；不同人的确认事项各问各的。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    # 需求负责人是 bob：没写 reporter 时卡会发给他。
    row.owners = {**row.owners, "requirement": {"id": str(bob.id), "name": "bob"}}
    await db_session.commit()
    talk = await _discussion(db_session, row, alice, [alice])

    # 报告人得是这批讨论里说话的人。
    refused = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "x", "plan": "y", "reporter": str(bob.id)},
    )
    assert refused["error"] == "invalid_arguments", refused

    made = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {
            "summary": "alice 报邮件营销发件地址保存报错",
            "plan": "派 Selling 修保存接口",
            "reporter": str(alice.id),
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert child.assignee_user_id == alice.id and child.ask["to_user_id"] == str(alice.id)
    assert "你报的问题" in child.ask["why"]

    # 讨论改了要做的东西（不是谁报的问题）：照旧问需求负责人 bob，另起一张，不顶掉 alice 的。
    other = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "页面改叫 Bank Deposits", "plan": "派 Selling 改页面名"},
    )
    assert other["code"] != made["code"] and other["version"] == 1
    second = await db_session.scalar(select(WorkTask).where(WorkTask.code == other["code"]))
    assert second.ask["to_user_id"] == str(bob.id)
    child = await _fresh(db_session, child)
    assert child.status == "todo" and child.ask["to_user_id"] == str(alice.id)


async def test_discussion_conclusions_are_neither_counted_nor_in_the_way(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """讨论结论的确认卡不算问人次数，也不占 AI 员工的名额。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    monkeypatch.setattr(agent_tools, "MAX_ASKS_PER_LEAD_CHAIN", 1)
    monkeypatch.setattr(agent_tools, "MAX_OPEN_CHILDREN", 1)
    work = {"title": "改页面", "brief": "x", "assignee": {"type": "bot", "id": str(staff[0].id)}}
    assert (await _use(db_session, row, lead, cipher, turn, "create_task", work)).get("code")
    talk = await _discussion(db_session, row, alice, [alice])
    plan = {"summary": "页面改名", "plan": "派开发员工改"}
    made = await _use(db_session, row, lead, cipher, talk, "propose_plan", plan)
    assert made.get("code"), made
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    child.status, child.ask = "done", None
    await db_session.commit()
    ask = {"question": "叫什么？", "options": ["A", "B"], "context": "背景", "must": "only_he"}
    asked = await _use(db_session, row, lead, cipher, turn, "ask_human", ask)
    assert asked.get("code"), asked


async def test_discussion_readonly_check_needs_no_confirmation(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只读排查不出确认卡：以报告人的身份直接交回调度员去查，结论回群 @ 他。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.owners = {**row.owners, "requirement": {"id": str(bob.id), "name": "bob"}}
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    talk = await _discussion(db_session, row, alice, [alice])

    stream = await streams.create(
        db_session,
        task_id=talk.id,
        bot_id=lead.id,
        platform="feishu",
        stream_id="discussion",
        reply_context={"_observe": True},
        lease_generation=1,
        running_since=datetime.now(UTC),
    )
    # 只读排查要写报告人。
    missing = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {"summary": "x", "plan": "y", "readonly": True},
    )
    assert missing["error"] == "invalid_arguments", missing
    assert not stream.reply_context.get("_silent")

    handed = await _use(
        db_session,
        row,
        lead,
        cipher,
        talk,
        "propose_plan",
        {
            "summary": "alice 问加拿大首页 banner 从哪来",
            "plan": "派员工只读查 banner 配置来源",
            "reporter": str(alice.id),
            "readonly": True,
        },
    )
    assert handed.get("handed") is True, handed
    assert stream.reply_context.get("_silent")
    # 没出确认卡。
    asks = list(
        await db_session.scalars(
            select(WorkTask).where(WorkTask.parent_id == row.id, WorkTask.ask.is_not(None))
        )
    )
    assert asks == []
    queued = await db_session.scalar(
        select(Task)
        .where(
            Task.session_key == f"work:{row.code}",
            Task.payload["work_readonly"].astext == "true",
        )
        .limit(1)
    )
    assert queued is not None
    assert "work_mode" not in queued.payload
    assert not queued.payload.get("work_silent")
    assert queued.payload["work_triggered_by"]["act_as"] == str(alice.id)
    assert "只读" in queued.payload["work_note"] and "banner" in queued.payload["work_note"]
    # 报告人确认了也不能发布：那一步只认卡。
    assert "改配置或发布的" not in queued.payload["work_note"]
    assert "合并、发布只用合并卡、发布卡" in queued.payload["work_note"]

    from types import SimpleNamespace

    from coreman.runtime.worker.chat import work

    ctx = SimpleNamespace(task=queued, turn_notes=[])
    resolved = await work.resolve(db_session, ctx)
    assert resolved is not None and resolved[0].speaker.user_id == alice.id
    assert not work.discussing(ctx)
    row = await _fresh(db_session, row)
    assert row.principal_user_id == bob.id


@pytest.mark.parametrize("lead_state", ["running", "waiting_on_others"])
async def test_an_answer_the_lead_was_not_waiting_for_still_goes_back(
    db_session, monkeypatch: pytest.MonkeyPatch, lead_state: str
):
    # T-424：调度员被群里的话叫醒、发了确认卡，人马上就点了。它当时正在做（或仍挂着等别的
    # 子任务，卡不在等的清单里），交回不能丢，要单独排一轮交给它。
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(
        db_session,
        row,
        lead,
        cipher,
        turn,
        "ask_human",
        {
            "question": "按新口径吗？",
            "options": ["按"],
            "context": "x",
            "must": "only_he",
            "to_user_id": str(alice.id),
        },
    )
    row = await _fresh(db_session, row)
    if lead_state == "running":
        row.status, row.waiting_on = "in_progress", None
    else:
        row.status = "waiting"
        row.waiting_on = {"kind": "task", "codes": [f"{row.code}-X"], "wake_on": "any"}
    await db_session.flush()
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await execute.answer(
        db_session, child, alice, ask_id=child.ask["id"], option="o1", text="", channel="feishu"
    )
    await flow.settle(
        db_session, child, before_ask=None, before_status="todo", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    resumed = await db_session.scalar(
        select(Task).where(
            Task.session_key == f"work:{row.code}", Task.payload["work_trigger"].astext == "resume"
        )
    )
    assert resumed is not None
    assert resumed.payload["work_triggered_by"]["children"] == [child.code]
    assert resumed.payload["work_triggered_by"]["act_as"] == str(alice.id)
    assert child.code in resumed.payload["work_note"]
    row = await _fresh(db_session, row)
    if lead_state == "waiting_on_others":
        # 仍在等原来那件，有结果照常交回。
        assert row.waiting_on["codes"] == [f"{row.code}-X"]
