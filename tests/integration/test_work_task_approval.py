"""人点「同意，交给 AI 做」之后：平台以他的身份交给方案里的 AI 员工去做，卡片写回结果。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    InboundEvent,
    OutboxItem,
    Task,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import (
    aftercare,
    agent_tools,
    approval,
    cards,
    execute,
    flow,
    service,
    tools,
)
from coreman.runtime.worker import work_task_control_cards
from coreman.runtime.worker.chat import work
from coreman.runtime.worker.chat.models import Verdict
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_stuck import _person
from tests.integration.test_work_task_subtasks import BASE, _fresh, _setup

PLAN = {
    "action": "把测试库 12 条记录的状态改成已完成",
    "impact": "只动测试库这 12 条",
    "verify": "改完按编号再查一遍",
    "rollback": "用改之前导出的备份恢复",
    "ships_code": False,
}


async def _use(db_session, row, bot, turn, name: str, args: dict) -> dict:
    result = await agent_tools.invoke(
        db_session, row, bot, name, args, chat_task_id=turn.id, base_url=BASE
    )
    await db_session.commit()
    return result


async def _child(db_session, made) -> WorkTask:
    return await db_session.scalar(
        select(WorkTask)
        .where(WorkTask.code == made["code"])
        .execution_options(populate_existing=True)
    )


async def _answer(db_session, row, user, option: str, text: str = "") -> None:
    """卡片和网页上回答都走这两步。"""
    before_ask, before_status = row.ask, row.status
    await execute.answer(
        db_session, row, user, ask_id=row.ask["id"], option=option, text=text, channel="web"
    )
    await flow.settle(
        db_session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=user.id,
        base_url=BASE,
    )
    await db_session.commit()


async def _queued(db_session, row) -> list[Task]:
    return list(
        await db_session.scalars(
            select(Task)
            .where(Task.session_key == f"work:{row.code}", Task.status == "queued")
            .order_by(Task.id)
        )
    )


async def _card(db_session, row, ask_id: str) -> OutboxItem:
    """这个问题的私聊卡片，标成已经发出去了。"""
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{ask_id}")
    )
    sent.status = "sent"
    sent.payload = {**sent.payload, "_feishu_message_id": "om_card"}
    await db_session.commit()
    return sent


async def _updates(db_session, row) -> list[str]:
    rows = await db_session.scalars(
        select(OutboxItem)
        .where(
            OutboxItem.kind == "card_update",
            OutboxItem.dedupe_key.like(f"work-task:{row.id}:ask:%"),
        )
        .order_by(OutboxItem.id)
    )
    return [str(r.payload["card"]) for r in rows]


async def _ends(db_session, row, bot, turn, text: str, status: str = "success") -> None:
    ctx = SimpleNamespace(task=SimpleNamespace(id=turn.id, payload={}), public_base_url=BASE)
    intake = SimpleNamespace(session_key=f"work:{row.code}", bot=bot)
    await work.final_transition(
        db_session, ctx, intake, Verdict(status, "succeeded", None, None, text), ""
    )
    await db_session.commit()
    await db_session.refresh(row)


async def _proposed(db_session):
    """上级员工派给 bob 一件要他点头的事，在等结果。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        {
            "title": "改测试库状态",
            "brief": "编号见附件",
            "assignee": {"type": "human", "id": str(bob.id)},
            "proposal": PLAN | {"bot_id": str(helper.id)},
        },
    )
    assert "code" in made, made
    await _use(db_session, parent, lead, turn, "wait_for", {})
    return lead, helper, alice, bob, parent, turn, await _child(db_session, made)


async def test_giving_a_person_work_needs_a_plan_or_a_reason(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    base = {"title": "x", "brief": "b", "assignee": {"type": "human", "id": str(alice.id)}}
    plan = PLAN | {"bot_id": str(helper.id)}
    for extra in (
        {},
        {"proposal": plan, "human_only": "要到现场"},
        {"proposal": {k: v for k, v in plan.items() if k != "rollback"}},
        {"proposal": plan | {"impact": "长" * 121}},
        # 不能写自己：自己做之前要人批准的用 request_approval。
        {"proposal": plan | {"bot_id": str(lead.id)}},
    ):
        refused = await _use(db_session, parent, lead, turn, "create_task", base | extra)
        assert refused["error"] == "invalid_arguments", extra
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        base | {"human_only": "要到现场盘点", "human_reason": "offline"},
    )
    child = await _child(db_session, made)
    assert [o["label"] for o in service.options_of(child, child.ask)] == [
        "已完成",
        "收到",
        "交给 AI 试试",
        "不该我做",
        "不用做",
    ]
    assert "目前只能由你执行：线下动作：要到现场盘点" in str(cards.ask_card(child, child.ask, BASE))


async def test_agreeing_hands_the_work_to_the_employee_as_the_person(db_session):
    lead, helper, alice, bob, parent, turn, child = await _proposed(db_session)
    assert [o["label"] for o in service.options_of(child, child.ask)] == [
        "同意，交给 AI 做",
        "我自己做",
        "不同意",
    ]
    sent = await _card(db_session, child, child.ask["id"])
    card = str(sent.payload["card"])
    for text in (*(PLAN[key] for key in approval.FIELDS), "数据助手（以点同意的人的身份）"):
        assert text in card

    await _answer(db_session, child, bob, service.DELEGATE)
    assert child.assignee_bot_id == helper.id and child.assignee_user_id is None
    assert child.principal_user_id == bob.id and child.ask is None
    (queued,) = await _queued(db_session, child)
    assert queued.user_id == bob.id and queued.bot_id == helper.id
    assert queued.payload["work_trigger"] == "approved" and queued.payload["work_silent"]
    assert "bob同意了，数据助手正在以bob的身份做" in (await _updates(db_session, child))[-1]
    # 上级还在等这一件，没有被提前叫醒。
    parent = await _fresh(db_session, parent)
    assert flow.waiting_for_children(parent) and not flow.settled(child)

    # 批准的范围由平台写进这一轮；换成别人的身份就不认。
    note = await approval.note(db_session, child, bob.id)
    assert PLAN["action"] in note and PLAN["rollback"] in note
    assert await approval.note(db_session, child, alice.id) is None

    turn.status = "succeeded"  # 上级派它的那一轮早结束了
    # 做完：结果和证据写回他点过的那张卡，上级接着做。
    child.status, child.waiting_on = "in_progress", None
    await _use(
        db_session,
        child,
        helper,
        queued,
        "submit_result",
        {
            "result": "12 条都改好了，逐条查过",
            "output": "全文",
            "digest": "记要",
            "artifacts": [{"title": "核对表", "url": "https://example.com/check"}],
        },
    )
    await _ends(db_session, child, helper, queued, "改好了")
    assert child.status == "done"
    last = (await _updates(db_session, child))[-1]
    assert "数据助手已完成：12 条都改好了，逐条查过" in last
    assert "[核对表](https://example.com/check)" in last
    resumed = (await _queued(db_session, parent))[-1]
    assert (
        resumed.payload["work_trigger"] == "resume" and child.code in resumed.payload["work_note"]
    )


async def test_an_employee_that_cannot_finish_says_what_is_missing_on_the_card(db_session):
    lead, helper, alice, bob, parent, turn, child = await _proposed(db_session)
    await _card(db_session, child, child.ask["id"])
    await _answer(db_session, child, bob, service.DELEGATE)
    (queued,) = await _queued(db_session, child)
    child.status, child.waiting_on = "in_progress", None
    await _use(
        db_session,
        child,
        helper,
        queued,
        "report_stuck",
        {
            "reason": "没有测试库的写权限",
            "todo": "给它开写权限",
            "where": "数据库管理台",
            "human_only": "只有管理员能开权限",
            "human_reason": "account",
        },
    )
    await _ends(db_session, child, helper, queued, f"{child.code} 卡住了：没有权限")
    assert "数据助手还没做完。卡住了：没有测试库的写权限" in (await _updates(db_session, child))[-1]


async def test_a_failed_handover_keeps_the_question_and_says_why(db_session):
    lead, helper, alice, bob, parent, turn, child = await _proposed(db_session)
    helper.enabled = False
    await db_session.commit()
    before = child.ask["id"]
    await _answer(db_session, child, bob, service.DELEGATE)
    child = await _fresh(db_session, child)
    assert child.ask["id"] != before and "已停用" in child.ask["noted"]
    assert child.assignee_user_id == bob.id and child.assignee_bot_id is None
    assert child.principal_user_id == alice.id and child.status == "todo"
    assert await _queued(db_session, child) == []
    kinds = set(
        await db_session.scalars(
            select(WorkTaskEvent.kind).where(WorkTaskEvent.work_task_id == child.id)
        )
    )
    assert approval.FAILED in kinds and approval.APPROVED not in kinds
    # 还可以自己做。
    await _answer(db_session, child, bob, "accept")
    assert child.status == "in_progress" and child.assignee_user_id == bob.id


async def _asked(db_session):
    """员工做之前请代表人批准，这一轮结束。"""
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.status, parent.waiting_on = "in_progress", None
    asked = await _use(db_session, parent, lead, turn, "request_approval", PLAN)
    assert asked["ok"] is True, asked
    # 在那之前不算交付，第一行写的是进度也一样。
    await _ends(db_session, parent, lead, turn, "我查完了 12 条记录。\n等你点同意。")
    turn.status = "succeeded"
    await db_session.commit()
    return lead, alice, parent, turn


async def test_request_approval_shows_the_plan_and_resumes_after_agreement(db_session):
    lead, alice, row, turn = await _asked(db_session)
    assert row.status == "waiting" and row.ask["kind"] == "approve"
    assert row.ask["to_user_id"] == str(alice.id)
    assert row.waiting_on["human_text"] == f"等确认：{PLAN['action']}"
    assert service.current_line(row, {str(alice.id): "alice"}) == f"等alice批准：{PLAN['action']}"
    card = str((await _card(db_session, row, row.ask["id"])).payload["card"])
    assert "同意，交给 AI 做" in card and PLAN["verify"] in card

    await _answer(db_session, row, alice, service.APPROVE, "先导出备份")
    (queued,) = await _queued(db_session, row)
    assert queued.user_id == alice.id and queued.payload["work_trigger"] == "approved"
    assert "alice同意了" in queued.payload["work_note"]
    assert "先导出备份" in queued.payload["work_note"]
    assert PLAN["impact"] in await approval.note(db_session, row, alice.id)


async def test_declining_or_doing_it_oneself_never_counts_as_approval(db_session):
    lead, alice, row, turn = await _asked(db_session)
    await _answer(db_session, row, alice, service.SELF)
    # 他自己做：还在等他，不算有了结果。
    assert row.ask["kind"] == "handle" and row.status == "waiting" and not flow.settled(row)
    assert await _queued(db_session, row) == []
    await _answer(db_session, row, alice, service.HANDLED)
    (queued,) = await _queued(db_session, row)
    assert "自己做完了" in queued.payload["work_note"]
    assert await approval.note(db_session, row, alice.id) is None


async def test_a_refusal_goes_back_with_the_reason(db_session):
    lead, alice, row, turn = await _asked(db_session)
    with pytest.raises(service.WorkTaskError):
        await _answer(db_session, row, alice, "decline")
    await _answer(db_session, row, alice, "decline", "这批数据还要用")
    (queued,) = await _queued(db_session, row)
    note = queued.payload["work_note"]
    assert "不同意：这批数据还要用" in note and "不要做" in note
    assert await approval.note(db_session, row, alice.id) is None


async def test_a_pinned_principal_does_not_replace_the_person_who_agreed(db_session):
    lead, alice, row, turn = await _asked(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    row.principal_pinned = True
    row.ask = {**row.ask, "to_user_id": str(bob.id)}
    await db_session.commit()
    await _answer(db_session, row, bob, service.APPROVE)
    (queued,) = await _queued(db_session, row)
    assert row.principal_user_id == alice.id and queued.user_id == bob.id
    assert queued.payload["work_triggered_by"]["act_as"] == str(bob.id)


async def test_a_subtask_waiting_for_approval_does_not_wake_its_parent(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        {"title": "改状态", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    await _use(db_session, parent, lead, turn, "wait_for", {})
    child = await _child(db_session, made)
    (mine,) = await _queued(db_session, child)
    child.status, child.waiting_on = "in_progress", None
    await _use(db_session, child, helper, mine, "request_approval", PLAN)
    await _ends(db_session, child, helper, mine, f"{child.code} 待确认：改状态")
    parent = await _fresh(db_session, parent)
    assert child.ask["kind"] == "approve" and flow.waiting_for_children(parent)
    assert child.ask["to_user_id"] == str(alice.id)


async def test_a_confirmation_only_written_in_the_reply_shows_the_real_question(
    db_engine, db_session, monkeypatch
):
    lead, helper, alice, parent, turn = await _setup(db_session)
    await _run(
        db_engine,
        db_session,
        monkeypatch,
        f"我先看了一下现状，数据齐了。\n\n"
        f"{parent.code} 待确认：给 3 位同事开通只读账号\n账号见附件",
    )
    row = await _fresh(db_session, parent)
    assert row.ask["kind"] == "approve" and row.ask["action"] == "给 3 位同事开通只读账号"
    assert row.waiting_on["human_text"] == "等确认：给 3 位同事开通只读账号"
    assert "数据齐了" in row.ask["context"]
    await _answer(db_session, row, alice, service.APPROVE)
    done, request = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：开通好了")
    # 批准的内容写进了这一轮，范围内不用再问。
    assert "已批准（平台记录" in str(request) and "给 3 位同事开通只读账号" in str(request)
    assert (await db_session.get(UserReached, (lead.id, alice.id))) is not None


async def test_a_long_confirmation_is_approved_in_full(db_engine, db_session, monkeypatch):
    lead, helper, alice, parent, turn = await _setup(db_session)
    asked = "把旧表的历史数据迁到新表，" + "逐条核对" * 40 + "，不包含未结算的部分"
    await _run(db_engine, db_session, monkeypatch, f"{parent.code} 待确认：{asked}")
    row = await _fresh(db_session, parent)
    assert row.ask["action"] == asked and len(row.waiting_on["human_text"]) <= 120
    await _answer(db_session, row, alice, service.APPROVE)
    assert "不包含未结算的部分" in await approval.note(db_session, row, alice.id)


@pytest.mark.parametrize(
    "kind", ["done", "delivered", "review_reject", "reopened", "approve_self", "approve_other"]
)
async def test_an_approval_is_used_up_once_delivered_or_replaced(db_session, kind):
    lead, alice, row, turn = await _asked(db_session)
    await _answer(db_session, row, alice, service.APPROVE)
    # 中断后自动重试：还算数。
    service.add_event(db_session, row, kind="failed", actor_type="bot", actor_id=str(lead.id))
    await db_session.flush()
    assert await approval.note(db_session, row, alice.id)
    service.add_event(db_session, row, kind=kind, actor_type="human", actor_id=str(alice.id))
    await db_session.flush()
    assert await approval.note(db_session, row, alice.id) is None


@pytest.mark.parametrize(
    ("payload", "written"),
    [({}, True), ({"work_mode": "discussion"}, False), ({"work_readonly": True}, False)],
)
async def test_a_turn_that_must_not_act_is_not_told_about_the_approval(
    db_session, payload, written
):
    lead, alice, row, turn = await _asked(db_session)
    await _answer(db_session, row, alice, service.APPROVE)
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=turn.id, payload={"work_task_id": row.id} | payload),
        public_base_url=BASE,
    )
    intake = SimpleNamespace(
        session_key=f"work:{row.code}",
        bot=lead,
        chat_type="single",
        verbosity=4,
        speaker=SimpleNamespace(user_id=alice.id),
    )
    text = await work.note(db_session, ctx, intake)
    assert ("已批准（平台记录" in text) is written


async def test_waiting_for_something_else_cannot_swallow_the_approval(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.status, parent.waiting_on = "in_progress", None
    await _use(db_session, parent, lead, turn, "request_approval", PLAN)
    refused = await _use(db_session, parent, lead, turn, "wait_for", {})
    assert "已经请人批准" in refused["message"]
    # 这一轮还没结束，平台已经排了下一轮：卡片不发，下一轮看得到。
    parent.waiting_on, parent.status = {"kind": "queue", "human_text": "排队"}, "waiting"
    await _ends(db_session, parent, lead, turn, "等你点同意")
    assert parent.ask is None
    assert "请批准的卡片没有发出" in await work._history(db_session, parent)


async def _child_asking(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    made = await _use(
        db_session,
        parent,
        lead,
        turn,
        "create_task",
        {"title": "改状态", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    child = await _child(db_session, made)
    (mine,) = await _queued(db_session, child)
    child.status, child.waiting_on = "in_progress", None
    await _use(db_session, child, helper, mine, "request_approval", PLAN)
    await _ends(db_session, child, helper, mine, f"{child.code} 待确认：改状态")
    mine.status = "succeeded"
    await db_session.commit()
    return lead, alice, parent, child


async def test_the_lead_cannot_restart_a_subtask_waiting_for_approval(db_session, monkeypatch):
    lead, alice, parent, child = await _child_asking(db_session)
    monkeypatch.setattr(agent_tools, "is_lead", lambda row: True)
    with pytest.raises(agent_tools.Invalid, match="等确认"):
        await agent_tools.restart_task(db_session, parent, lead, {"code": child.code})
    assert child.ask["kind"] == "approve"


async def test_reassigning_the_whole_task_drops_the_plan_for_one_step(db_session):
    lead, alice, row, turn = await _asked(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    ask = service.ask_accept(row, bob.id, "alice")
    assert "proposal" not in ask and "done" in [o["key"] for o in service.options_of(row, ask)]


async def test_the_question_never_loses_who_acts_and_as_whom(db_session):
    lead, helper, alice, bob, parent, turn, child = await _proposed(db_session)
    child.title = "改" * 30
    plan = PLAN | {"bot_id": str(helper.id), "bot_name": "数" * 20}
    ask = service.ask_accept(child, bob.id, "助" * 20, proposal=plan)
    assert ask["question"].endswith("以你的身份去做")


async def test_the_card_follows_the_work_while_it_stays_waiting(db_session):
    lead, alice, row, turn = await _asked(db_session)
    await _card(db_session, row, row.ask["id"])
    await _answer(db_session, row, alice, service.APPROVE)
    before = row.status
    # 中断后等自动重试，次数用完转成等人：状态一直是 waiting。
    row.waiting_on = {"kind": "human", "human_text": "重试了几次都没成"}
    service.add_event(db_session, row, kind="failed", actor_type="bot", actor_id=str(lead.id))
    await db_session.flush()
    await flow.settle(
        db_session, row, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    assert "还没做完。重试了几次都没成" in (await _updates(db_session, row))[-1]
    (queued,) = await _queued(db_session, row)
    ctx = SimpleNamespace(
        work_choice=None, task=SimpleNamespace(id=queued.id, payload={}), public_base_url=BASE
    )
    intake = SimpleNamespace(model=None, session_key=f"work:{row.code}", bot=lead)
    await work.mark_started(db_session, ctx, intake)
    await db_session.flush()
    assert "alice同意了" in (last := (await _updates(db_session, row))[-1]) and "正在做" in last


async def test_a_comment_does_not_clear_the_approval_card(db_session):
    lead, alice, row, turn = await _asked(db_session)
    ask_id = row.ask["id"]
    for said in (service.APPROVE, service.HANDLED):
        if said == service.HANDLED:
            row.ask = service.ask_self(row.ask, alice.id)
            ask_id = row.ask["id"]
        assert await execute.resume(db_session, row, alice, "先别急") is False
        with pytest.raises(service.WorkTaskError):
            await execute.drive_start(db_session, row, alice)
        assert row.ask["id"] == ask_id and await _queued(db_session, row) == []
    # 回答卡片照常交回。
    await _answer(db_session, row, alice, service.HANDLED)
    assert len(await _queued(db_session, row)) == 1


async def _chat_turn(db_session, row, bot):
    """有人在对话里接着找它：开始一轮。"""
    turn = Task(
        bot_id=bot.id, kind="chat", session_key=f"work:{row.code}", status="running", payload={}
    )
    db_session.add(turn)
    await db_session.flush()
    ctx = SimpleNamespace(
        work_choice=None, task=SimpleNamespace(id=turn.id, payload={}), public_base_url=BASE
    )
    intake = SimpleNamespace(model=None, session_key=f"work:{row.code}", bot=bot)
    await work.mark_started(db_session, ctx, intake)
    await db_session.commit()
    return turn


async def test_talking_to_the_employee_keeps_the_approval_card(db_session):
    lead, alice, row, turn = await _asked(db_session)
    ask_id = row.ask["id"]
    asked = await _chat_turn(db_session, row, lead)
    assert row.ask["id"] == ask_id
    refused = await _use(db_session, row, lead, asked, "wait_for", {})
    assert "还在等人批准" in refused["message"]
    await _ends(db_session, row, lead, asked, "这一步只动测试库")
    assert row.status == "waiting" and row.ask["id"] == ask_id
    # 改了方案重新请：换一张新卡。
    again = await _chat_turn(db_session, row, lead)
    await _use(db_session, row, lead, again, "request_approval", PLAN | {"action": "只改 3 条"})
    await _ends(db_session, row, lead, again, "等你点")
    assert row.ask["id"] != ask_id and row.ask["action"] == "只改 3 条"
    # 不用做了、直接交付：照常完成。
    last = await _chat_turn(db_session, row, lead)
    done = {"result": "不用改了", "output": "全文", "digest": "记要"}
    assert (await _use(db_session, row, lead, last, "submit_result", done))["ok"]
    await _ends(db_session, row, lead, last, "不用改了")
    assert row.ask is None or row.ask["kind"] == "review"


async def test_a_reopened_task_leaves_the_old_card_alone(db_session):
    lead, alice, row, turn = await _asked(db_session)
    await _card(db_session, row, row.ask["id"])
    await _answer(db_session, row, alice, service.APPROVE)
    row.status, row.ask, row.waiting_on, row.summary = "done", None, None, "第一次的结果"
    service.add_event(db_session, row, kind="done", actor_type="bot", actor_id=str(lead.id))
    await db_session.flush()
    await cards.sync(
        db_session,
        row,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    assert "第一次的结果" in (await _updates(db_session, row))[-1]
    count = len(await _updates(db_session, row))
    await service.reopen(db_session, row, alice, "再改一处")
    await _chat_turn(db_session, row, lead)
    assert row.status == "in_progress" and len(await _updates(db_session, row)) == count


async def _group_event(db_session, bot, kind: str = "message") -> InboundEvent:
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"om_{kind}",
        kind=kind,
        chat_type="group",
        chat_id="oc_group",
        sender_platform_user_id="ou_a",
        payload={},
        reply_context={"chat_id": "oc_group", "message_id": "om_card"},
    )
    db_session.add(event)
    await db_session.flush()
    return event


async def test_a_lead_asking_in_its_reply_can_still_wait_for_its_subtasks(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.dispatcher_bot_id = lead.id
    parent.status, parent.waiting_on = "in_progress", None
    await db_session.commit()
    text = f"{parent.code} 待确认：先改测试库"
    await _ends(db_session, parent, lead, turn, text, "ask_user")
    assert parent.status == "waiting" and parent.waiting_on["user_id"] == str(alice.id)
    assert parent.ask is None and service.restartable(parent)


async def test_a_note_from_the_group_keeps_the_approval_card(db_session):
    lead, alice, row, turn = await _asked(db_session)
    ask = dict(row.ask)
    event = await _group_event(db_session, lead)
    await dispatch.hand_off(
        db_session, row, event_id=event.id, requester_pid="ou_a", note="只动测试库"
    )
    await db_session.commit()
    assert row.ask == ask and row.waiting_on["user_id"] == str(alice.id)
    assert row.waiting_on["kind"] == "human" and len(await _queued(db_session, row)) == 1
    # 那一轮没交出去（例如说话的人不能用这位员工）：卡片也还在。
    await work._close(db_session, row, "说话的人不在可用名单里", turn.id)
    assert row.ask == ask
    await _answer(db_session, row, alice, service.APPROVE)
    assert len(await _queued(db_session, row)) == 2


async def test_talking_after_delivery_leaves_the_result_on_the_card(db_session):
    lead, alice, row, turn = await _asked(db_session)
    await _card(db_session, row, row.ask["id"])
    await _answer(db_session, row, alice, service.APPROVE)
    doing = await _chat_turn(db_session, row, lead)
    row.review_required = False
    await _ends(db_session, row, lead, doing, f"{row.code} 完成：12 条都改好了")
    before = await _updates(db_session, row)
    assert row.status == "done" and "12 条都改好了" in before[-1]
    again = await _chat_turn(db_session, row, lead)
    await _ends(db_session, row, lead, again, f"{row.code} 完成：不客气")
    assert await _updates(db_session, row) == before


async def test_a_task_waiting_for_approval_cannot_be_handed_to_someone_else(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.status, parent.waiting_on = "in_progress", None
    give = {"to_bot_id": str(helper.id), "reason": "他更熟", "handoff": "见上"}
    await _use(db_session, parent, lead, turn, "request_approval", PLAN)
    refused = await _use(db_session, parent, lead, turn, "handoff_task", give)
    assert "已经请人批准" in refused["message"]
    await _ends(db_session, parent, lead, turn, "等你点")
    asked = await _chat_turn(db_session, parent, lead)
    refused = await _use(db_session, parent, lead, asked, "handoff_task", give)
    assert "还在等人批准" in refused["message"]
    assert parent.assignee_bot_id == lead.id and parent.ask["kind"] == "approve"


@pytest.mark.parametrize("own", [False, True])
async def test_resuming_a_paused_task_waits_for_the_same_approval(db_session, own):
    lead, alice, row, turn = await _asked(db_session)
    if own:
        await _answer(db_session, row, alice, service.SELF)
    row.platform, row.chat_id = "feishu", "oc_group"
    ask = dict(row.ask)
    click = await _group_event(db_session, lead, "card_action")
    ctx = SimpleNamespace(public_base_url=BASE, task=SimpleNamespace(kind="card_action"))
    for verb, result in (("pause", "work_task_paused"), ("resume", "work_task_resumed")):
        action = {"task_id": f"personal:{row.id}", "level": verb}
        out = await work_task_control_cards.handle(db_session, ctx, lead, click, action)
        assert out == result
    await db_session.commit()
    assert row.ask == ask and row.waiting_on["user_id"] == str(alice.id)
    assert row.waiting_on["kind"] == "human" and await _queued(db_session, row) == []
    await _answer(db_session, row, alice, service.HANDLED if own else service.APPROVE)
    assert len(await _queued(db_session, row)) == 1


async def test_starting_a_task_that_waits_for_approval_says_so(db_session):
    lead, alice, row, turn = await _asked(db_session)
    with pytest.raises(service.WorkTaskError, match="在等人批准"):
        await execute.drive_start(db_session, row, alice)


async def test_asking_for_approval_makes_the_task_tracked(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    parent.status, parent.waiting_on, parent.tracked = "in_progress", None, False
    await _use(db_session, parent, lead, turn, "request_approval", PLAN)
    await _ends(db_session, parent, lead, turn, "等你点")
    assert parent.tracked is True


async def test_agreeing_while_someone_elses_turn_is_queued(db_session):
    """别人补的那一轮排在前面：它不拿批准、不改任务，批准的那一轮照常以批准人的身份做。"""
    lead, alice, row, turn = await _asked(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    event = await _group_event(db_session, lead)
    service.drive(row, bob.id)
    await dispatch.hand_off(db_session, row, event_id=event.id, requester_pid="ou_b", note="看下")
    await db_session.commit()
    await _answer(db_session, row, alice, service.APPROVE)
    texts = []
    for queued, person in zip(await _queued(db_session, row), (bob, alice), strict=True):
        ctx = SimpleNamespace(
            work_choice=None,
            task=SimpleNamespace(id=queued.id, payload=dict(queued.payload)),
            public_base_url=BASE,
        )
        intake = SimpleNamespace(
            model=None,
            session_key=f"work:{row.code}",
            bot=lead,
            chat_type="group",
            verbosity=4,
            speaker=SimpleNamespace(user_id=person.id),
        )
        await work.mark_started(db_session, ctx, intake)
        await db_session.flush()
        texts.append(await work.note(db_session, ctx, intake))
        if person is bob:
            await _ends(db_session, row, lead, queued, "看过了，没问题")
            assert row.status == "waiting" and row.waiting_on["kind"] == "queue"
            queued.status = "succeeded"
            await db_session.commit()
    assert "已批准（平台记录" not in texts[0] and "这一轮只回答" in texts[0]
    assert "已批准（平台记录" in texts[1] and row.status == "in_progress"


@pytest.mark.parametrize("option", [service.APPROVE, service.SELF])
async def test_answering_while_paused_changes_nothing_and_says_why(db_session, option):
    lead, alice, row, turn = await _asked(db_session)
    before = row.ask["id"]
    row.waiting_on = {"kind": "paused", "human_text": "alice暂停了"}
    await _answer(db_session, row, alice, option)
    assert row.waiting_on["kind"] == "paused" and await _queued(db_session, row) == []
    assert row.ask["kind"] == "approve" and row.ask["id"] != before
    assert "继续推进" in str(cards.ask_card(row, row.ask, BASE))
    service.wait_on_ask(row)
    await _answer(db_session, row, alice, service.APPROVE)
    assert len(await _queued(db_session, row)) == 1


async def test_a_task_waiting_for_approval_is_not_offered_for_claiming(db_session):
    lead, alice, row, turn = await _asked(db_session)
    row.start_mode = "manual"
    await db_session.flush()
    assert (await tools.list_my_tasks(db_session, lead, {}))["tasks"] == []
    row.ask = None
    await db_session.flush()
    assert [t["code"] for t in (await tools.list_my_tasks(db_session, lead, {}))["tasks"]] == [
        row.code
    ]


async def test_a_todo_plan_needs_an_employee_that_takes_requests(db_session):
    lead, helper, alice, parent, turn = await _setup(db_session)
    item = {
        "kind": "todo",
        "to_id": str(alice.id),
        "text": "改状态",
        "proposal": PLAN | {"bot_id": str(helper.id)},
    }
    assert await aftercare.parse(db_session, [item], alice.id, lead.id)
    helper.accept_bot_help = False
    await db_session.flush()
    with pytest.raises(aftercare.Invalid, match="没有开启"):
        await aftercare.parse(db_session, [item], alice.id, lead.id)


@pytest.mark.parametrize(
    ("body", "question", "clear"),
    [
        ("查完了\n**待确认：** 合并后重跑任务", "合并后重跑任务", True),
        (
            "数据齐了。\n改 3 处配置，请你确认后我再动手。",
            "改 3 处配置，请你确认后我再动手。",
            True,
        ),
        ("已确认库里没有重复。\n要用 A 还是 B？", "要用 A 还是 B？", False),
        ("看完了\n已确认数据没问题", "已确认数据没问题", False),
        # 写「无」、正文里提到的都不是在请人批准；二选一的说不清同意哪个。
        ("待确认：无\n改 3 处配置，请你确认。", "改 3 处配置，请你确认。", True),
        ("清单里的待确认：两条都处理了\n要用 A 吗？", "要用 A 吗？", False),
        ("T-12 待确认：用 A 还是用 B", "用 A 还是用 B", False),
        ("待确认：请选择方案 A 或方案 B", "请选择方案 A 或方案 B", False),
        ("待确认：按以下步骤改\n1. 停服务", "按以下步骤改", False),
        ("待确认：" + "改" * 501, "改" * 501, False),
        ("T-12（改状态）待确认：「甲」改成「乙」", "「甲」改成「乙」", True),
    ],
)
def test_finding_the_sentence_that_needs_an_answer(body: str, question: str, clear: bool):
    assert approval.question_in(body) == (question, clear)
