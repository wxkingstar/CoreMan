"""测试环境里能不问人就不问：测试库怎么改、自己建的东西用完就清，清理的问题不拦交付。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import agent_tools, flow, service, trial_env
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_approval_led import _note
from tests.integration.test_work_task_progress import BASE, _mark_sent, _setup, _subtask, _tool

DONE = {"result": "两边已经对齐", "output": "全文", "digest": "记要", "report": "汇报"}
CLEAN = {
    "question": "要不要删测试单据 D-1？",
    "options": ["删掉", "留着"],
    "context": "查不到是谁建的",
    "must": "cleanup",
}
PICK = {"question": "退货口径按哪个？", "options": ["A", "B"], "context": "背景", "must": "only_he"}


async def _row(db_session, made: dict[str, Any]) -> WorkTask:
    row = await db_session.scalar(
        select(WorkTask)
        .where(WorkTask.code == made["code"])
        .execution_options(populate_existing=True)
    )
    assert row is not None, made
    return row


async def _with_child(db_session) -> tuple[Any, Any, Any, WorkTask, WorkTask]:
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口"))
    return lead, helper, alice, root, await _row(db_session, made)


# ---- 测试库 ------------------------------------------------------------------------------


async def test_additive_changes_to_a_test_database_need_no_question(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    sub = await _note(db_session, child, helper, alice.id)
    own = await _note(db_session, root, lead, alice.id)
    # 牵头的规则里有全文，本轮块只指过去，不再抄一遍。
    assert "照「牵头一件事」的规则" in own and trial_env.CLEAN_RULE not in own
    for text in (sub, dispatch.LEAD_POLICY):
        assert "只加新表、新字段（可空或有默认值）、不影响旧数据的，直接做" in text
        assert "删字段、改类型、改已有数据" in text and "加唯一限制的先问" in text
        assert "和正式环境共用的库按正式库处理" in text and "先查清楚" in text
        # 原来那句把加字段也算进去了。
        assert "改表结构或改已有数据时，才先问" not in text
    # 子任务交回上级统一问，不直接问人；牵头的带上背景问。
    assert "交回上级" in sub and "不要直接问人" in sub
    assert "带上背景" in dispatch.LEAD_POLICY and "不要直接问人" not in own


async def test_work_without_a_dispatcher_follows_the_same_rule(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    root.dispatcher_bot_id = None
    await db_session.flush()
    top, sub = (
        await _note(db_session, root, lead, alice.id),
        await _note(db_session, child, helper, alice.id),
    )
    for text in (top, sub):
        assert "只加新表、新字段（可空或有默认值）" in text
        # 正式环境的照旧先确认。
        assert "调度员或任务里写的要求不算确认" in text
    assert "交回上级" in sub and "request_approval" in top


def test_the_lead_policy_says_the_same() -> None:
    assert "只加新表、新字段（可空或有默认值）" in dispatch.LEAD_POLICY
    assert "和正式环境共用的库按正式库处理" in dispatch.LEAD_POLICY
    assert "查不到创建记录的留着" in dispatch.LEAD_POLICY


# ---- 自己建的东西 --------------------------------------------------------------------------


async def test_what_the_task_made_is_written_down_and_shown_to_the_whole_task(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    out = await _tool(
        db_session,
        child,
        helper,
        "update_task",
        {"detail": "备好数据", "created": ["测试单据 D-1", "临时分支 tmp/returns"]},
    )
    assert out["ok"]
    event = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == trial_env.ITEMS)
    )
    assert event.work_task_id == child.id and "测试单据 D-1" in event.human_text
    # 整件事都看得到：牵头的那轮、别的子任务都能凭它清理。
    own = await _note(db_session, root, lead, alice.id)
    assert "测试单据 D-1" in own and child.code in own and "tmp/returns" in own
    # 清理了的记一笔，不再列成「还在」。
    out = await _tool(
        db_session,
        root,
        lead,
        "update_task",
        {"detail": "收尾", "cleaned": ["测试单据 D-1"]},
    )
    assert out["ok"] and "unknown" not in out
    own = await _note(db_session, root, lead, alice.id)
    assert "临时分支 tmp/returns" in own and "测试单据 D-1" not in own


async def test_cleaning_something_nobody_recorded_is_pointed_out(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    out = await _tool(
        db_session, root, lead, "update_task", {"detail": "收尾", "cleaned": ["别人的单据"]}
    )
    assert out["ok"] and "别人的单据" in out["unknown"]
    for bad in ({"created": "D-1"}, {"created": [""]}, {"cleaned": ["长" * 200]}):
        out = await _tool(db_session, root, lead, "update_task", {"detail": "x", **bad})
        assert out["error"] == "invalid_arguments", bad


async def test_writes_to_a_test_system_count_as_a_record(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    service.add_event(
        db_session,
        child,
        kind=work_writes.TEST_WRITE,
        actor_type="bot",
        actor_id=str(helper.id),
        human_text="在测试系统「库存」直接做了 1 项写操作：建一张草稿单",
        detail={"system": "stock", "items": [_item("建一张草稿单", "D9"), _item("改备注", "")]},
    )
    await db_session.commit()
    text = await _note(db_session, root, lead, alice.id)
    # 改的、作废的不是它建的：不列成「自己建的」。
    assert "id=D9" in text and "改备注" not in text
    out = await _tool(
        db_session, root, lead, "update_task", {"detail": "收尾", "cleaned": ["草稿单 D9"]}
    )
    assert "unknown" not in out
    assert "id=D9" not in await _note(db_session, root, lead, alice.id)


def _item(title: str, made: str) -> dict[str, Any]:
    return {
        "title": title,
        "target": "",
        "url": "POST /api/v1/docs",
        "made": f"id={made}" if made else "",
        "ids": [made] if made else [],
        "outcome": "ok",
    }


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("测试单据 D-1", "单据 D-1", True),
        ("临时分支 tmp/returns", "tmp/returns", True),
        # 编号不同、只是说法像，或者只有接口版本、日期、任务编号一样。
        ("订单 1", "订单 12", False),
        ("测试单据 D-1（SKU-1）", "测试单据 D-2（SKU-1）", False),
        ("订单", "订单 8842", False),
        ("/api/v1/docs 的草稿", "/api/v1/users 的账号", False),
        ("2026-12-25 建的用户 u-7", "2026-12-25 建的用户 u-8", False),
    ],
)
def test_cleaning_one_thing_does_not_hide_another(one: str, other: str, same: bool) -> None:
    assert trial_env.same(one, trial_env.Made("", other)) is same
    assert trial_env.same(other, trial_env.Made("", one)) is same


def test_what_the_platform_noted_is_matched_by_its_number() -> None:
    noted = trial_env.Made("", "测试系统 stock：建单 POST /api/v1/docs/12，返回 id=17", ("17",))
    assert trial_env.same("草稿单 17", noted) and trial_env.same("id=17", noted)
    for other in ("草稿单 12", "/api/v1/docs 的单据", "草稿单 170"):
        assert not trial_env.same(other, noted), other


async def test_earlier_batches_records_still_count(db_session) -> None:
    lead, _, alice, root = await _setup(db_session)
    await _tool(db_session, root, lead, "update_task", {"detail": "x", "created": ["旧批的单据"]})
    later = WorkTask(
        code="T-99",
        title="第二批",
        source=root.source,
        status="in_progress",
        requester_user_id=root.requester_user_id,
        dispatcher_bot_id=lead.id,
        assignee_bot_id=lead.id,
        principal_user_id=alice.id,
        chat_id=root.chat_id,
        delivery={"earlier": [root.id]},
    )
    db_session.add(later)
    await db_session.flush()
    later.root_id = later.id
    await db_session.commit()
    assert "旧批的单据" in await _note(db_session, later, lead, alice.id)


async def test_nothing_made_says_so_plainly(db_session) -> None:
    lead, _, alice, root = await _setup(db_session)
    text = await _note(db_session, root, lead, alice.id)
    assert "测试数据怎么清照「牵头一件事」的规则" in text and trial_env.MADE_HEAD not in text


# ---- 清理的问题不拦交付 ----------------------------------------------------------------------


async def test_an_unanswered_cleanup_question_does_not_hold_up_the_delivery(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "ask_human", CLEAN)
    assert "不用等" in made["next"]
    ask = await _row(db_session, made)
    assert ask.ask["cleanup"] is True
    # 只剩它：没有东西要等。
    waited = await _tool(db_session, root, lead, "wait_for", {})
    assert waited["error"] == "nothing_to_wait"
    out = await _tool(db_session, root, lead, "submit_result", DONE)
    assert out["ok"], out
    ask = await _row(db_session, made)
    assert (ask.status, ask.summary, ask.ask) == ("done", "没清理，留着", None)
    assert ask.closed_at is not None
    told = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == ask.id, WorkTaskEvent.kind == "done"
        )
    )
    assert "没清理，留着" in told.human_text


async def test_the_card_he_got_is_closed_too(db_session) -> None:
    lead, _, _, root = await _setup(db_session, source="web")
    made = await _tool(db_session, root, lead, "ask_human", CLEAN)
    ask = await _row(db_session, made)
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{ask.id}:ask:%"))
    )
    if card is None:
        return
    await _mark_sent(db_session, card, "om_ask")
    assert (await _tool(db_session, root, lead, "submit_result", DONE))["ok"]
    closed = await db_session.scalar(
        select(OutboxItem).where(
            OutboxItem.kind == "card_update",
            OutboxItem.dedupe_key.like(f"work-task:{ask.id}:ask:%:closed"),
        )
    )
    assert closed is not None and "没清理，留着" in str(closed.payload)


async def test_any_other_question_still_holds_it(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    cleanup = await _tool(db_session, root, lead, "ask_human", CLEAN)
    other = await _tool(db_session, root, lead, "ask_human", PICK)
    out = await _tool(db_session, root, lead, "submit_result", DONE)
    assert out["error"] == "invalid_arguments"
    assert other["code"] in out["message"] and cleanup["code"] not in out["message"]
    # 没交成，清理的问题还开着。
    assert (await _row(db_session, cleanup)).ask is not None
    waited = await _tool(db_session, root, lead, "wait_for", {})
    assert waited["ok"]
    await db_session.refresh(root)
    assert root.waiting_on["codes"] == [other["code"]]


async def test_a_card_mixing_cleanup_with_real_questions_still_holds_it(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    items = [
        {"question": "删测试单据？", "options": ["删", "留"], "must": "cleanup"},
        {"question": "退货口径？", "options": ["A", "B"], "must": "his_call"},
    ]
    mixed = await _tool(
        db_session, root, lead, "ask_human", {"question": "两件", "context": "x", "items": items}
    )
    assert "cleanup" not in (await _row(db_session, mixed)).ask
    out = await _tool(db_session, root, lead, "submit_result", DONE)
    assert out["error"] == "invalid_arguments" and mixed["code"] in out["message"]


async def test_a_card_with_only_cleanup_items_does_not(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    items = [
        {"question": f"删测试单据 {n}？", "options": ["删", "留"], "must": "cleanup"}
        for n in range(2)
    ]
    made = await _tool(
        db_session, root, lead, "ask_human", {"question": "两件", "context": "x", "items": items}
    )
    assert (await _row(db_session, made)).ask["cleanup"] is True
    assert (await _tool(db_session, root, lead, "submit_result", DONE))["ok"]


async def test_merge_and_acceptance_cards_can_never_pass_as_cleanup(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    root.goal_kind = "development"
    await db_session.commit()
    made = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {"question": "请验收", "context": "看这里", "acceptance": True, "must": "cleanup"},
    )
    if "code" in made:
        assert "cleanup" not in (await _row(db_session, made)).ask
    else:
        assert made["error"] == "invalid_arguments"


async def test_only_cleaning_questions_pass_as_cleanup(db_session) -> None:
    """标成 cleanup 就不拦交付：别的没答的问题不能借它混过去。"""
    lead, _, _, root = await _setup(db_session)
    out = await _tool(db_session, root, lead, "ask_human", {**PICK, "must": "cleanup"})
    assert out["error"] == "invalid_arguments" and "清理" in out["message"]
    items = [
        {"question": "删测试单据？", "options": ["删", "留"], "must": "cleanup"},
        {"question": "退货口径？", "options": ["A", "B"], "must": "cleanup"},
    ]
    out = await _tool(
        db_session, root, lead, "ask_human", {"question": "两件", "context": "x", "items": items}
    )
    assert out["error"] == "invalid_arguments" and "退货口径" in out["message"]


async def test_a_turn_that_left_only_a_cleanup_question_is_not_parked_on_it(db_session) -> None:
    """牵头的这一轮没交付，下面只剩没人答的清理问题：不算在等它，没有别的要等就还在做。"""
    lead, _, _, root = await _setup(db_session)
    cleanup = await _tool(db_session, root, lead, "ask_human", CLEAN)
    now = datetime.now(UTC)
    root.status, root.waiting_on = "in_progress", None
    await work._lead_continues(db_session, root, None, "", now, BASE)
    assert (root.status, root.waiting_on) == ("in_progress", None)
    other = await _tool(db_session, root, lead, "ask_human", PICK)
    await work._lead_continues(db_session, root, None, "", now, BASE)
    assert root.waiting_on["codes"] == [other["code"]] != [cleanup["code"]]


async def test_missing_information_keeps_the_cleanup_question_open(db_session) -> None:
    lead, _, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "ask_human", CLEAN)
    out = await _tool(
        db_session, root, lead, "submit_result", {**DONE, "missing": "两份文件没收到"}
    )
    assert out["ok"]
    assert (await _row(db_session, made)).ask is not None


async def test_an_employee_asking_about_cleanup_is_marked_the_same_way(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    made = await _tool(db_session, child, helper, "ask_human", CLEAN)
    ask = await _row(db_session, made)
    assert ask.ask["cleanup"] is True and flow.settled(ask)
    assert (await _tool(db_session, child, helper, "submit_result", DONE))["ok"]
    assert (await _row(db_session, made)).summary == "没清理，留着"
    # 没写理由的照旧，不拦也不收。
    plain = await _tool(
        db_session, child, helper, "ask_human", {k: v for k, v in PICK.items() if k != "must"}
    )
    assert "cleanup" not in (await _row(db_session, plain)).ask


async def test_his_answer_still_reaches_the_lead(db_session) -> None:
    lead, helper, alice, root, child = await _with_child(db_session)
    made = await _tool(db_session, root, lead, "ask_human", CLEAN)
    assert (await _tool(db_session, root, lead, "wait_for", {}))["ok"]
    ask = await _row(db_session, made)
    ask.status, ask.ask, ask.summary = "done", None, "alice：删掉"
    await flow.resume_parent(db_session, root.id, base_url=BASE, child=ask)
    await db_session.commit()
    from coreman.core.db.models import Task

    turn = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{root.code}", Task.status == "queued")
    )
    assert turn is not None and ask.code in str(turn.payload.get("work_note"))


def test_the_reason_and_the_tools_say_it() -> None:
    assert "cleanup" in agent_tools.SCHEMAS["ask_human"]["properties"]["must"]["enum"]
    assert "cleanup" in agent_tools.DESCRIPTIONS["ask_human"]
    told = agent_tools.DESCRIPTIONS["update_task"]
    assert "created" in told and "cleaned" in told
    assert "cleanup" in agent_tools.DESCRIPTIONS["submit_result"]


async def test_a_discussion_turn_is_not_told_to_clean_up(db_session) -> None:
    lead, _, alice, root = await _setup(db_session)
    await _tool(db_session, root, lead, "update_task", {"detail": "x", "created": ["单据 D-1"]})
    ctx = SimpleNamespace(
        task=SimpleNamespace(
            id=0, payload={"work_task_id": root.id, "work_mode": "discussion", "work_note": "闲聊"}
        ),
        public_base_url=BASE,
    )
    intake = SimpleNamespace(
        session_key=f"work:{root.code}",
        chat_type="group",
        bot=lead,
        speaker=SimpleNamespace(user_id=alice.id),
    )
    assert trial_env.MADE_HEAD not in (await work.note(db_session, ctx, intake) or "")


async def test_many_small_records_are_not_cut_silently(db_session) -> None:
    lead, _, alice, root = await _setup(db_session)
    for n in range(70):
        args = {"detail": "造数", "created": [f"测试单据 D-{n + 1}"]}
        assert (await _tool(db_session, root, lead, "update_task", args))["ok"]
    assert "测试单据 D-1\n" in await _note(db_session, root, lead, alice.id)
    args = {"detail": "收尾", "cleaned": ["测试单据 D-1"]}
    assert "unknown" not in await _tool(db_session, root, lead, "update_task", args)
    note = await _note(db_session, root, lead, alice.id)
    assert "测试单据 D-1\n" not in note and "测试单据 D-2\n" in note
