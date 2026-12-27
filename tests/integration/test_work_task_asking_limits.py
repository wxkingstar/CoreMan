"""AI 员工问人、派给人、请批准、报告卡住时写得不对：退回让它改，不发卡、不留下问题。

参数格式里的上限只给模型看，平台不按格式再校验，这几处检查是唯一一道。
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import BotAllowedUser, OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import service
from tests.integration.test_work_task_approval import PLAN, _child, _use
from tests.integration.test_work_task_stuck import _person
from tests.integration.test_work_task_subtasks import _setup

ASK = {"question": "周报发给谁？", "why": "你负责这份周报", "context": "上周有涉及薪资的数据"}
STUCK = {
    "reason": "没有订单库的读权限",
    "todo": "给执行账号开读权限",
    "where": "数据库管理台",
    "human_only": "只有管理员能开",
    "human_reason": "account",
}


async def _working(db_session):
    lead, helper, alice, row, turn = await _setup(db_session)
    row.status, row.waiting_on, turn.status = "in_progress", None, "running"
    await db_session.commit()
    return lead, helper, alice, row, turn


async def _left(db_session, row: WorkTask) -> tuple[Any, ...]:
    """这件事现在的样子：状态、在等什么、拆出去几件、经过几条、一共发了几条消息。"""
    await db_session.refresh(row)
    return (
        row.status,
        row.ask,
        row.waiting_on,
        await db_session.scalar(
            select(func.count()).select_from(WorkTask).where(WorkTask.parent_id == row.id)
        ),
        await db_session.scalar(
            select(func.count())
            .select_from(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == row.id)
        ),
        await db_session.scalar(select(func.count()).select_from(OutboxItem)),
    )


async def _refused(db_session, row, bot, turn, name: str, args: dict[str, Any], says: str) -> None:
    before = await _left(db_session, row)
    result = await _use(db_session, row, bot, turn, name, args)
    # 能改了再交的：不结束这一轮。
    assert result.get("error") == "invalid_arguments" and result["stop"] is False, result
    assert says in result["message"]
    assert await _left(db_session, row) == before


@pytest.mark.parametrize(
    ("options", "says"),
    [
        (["全员", "管理层", "财务", "运营", "都不发"], "options 最多 4 个"),
        (["全员", "长" * 21], "第 2 个选项要 1～20 字"),
        (["全员", "  "], "第 2 个选项要 1～20 字"),
    ],
    ids=["too_many", "too_long", "blank"],
)
async def test_options_that_do_not_fit_the_card_are_sent_back(db_session, options, says):
    lead, _, _, row, turn = await _working(db_session)
    await _refused(db_session, row, lead, turn, "ask_human", {**ASK, "options": options}, says)


async def test_as_many_options_as_the_card_takes_are_asked(db_session):
    lead, _, alice, row, turn = await _working(db_session)
    options = [f"{n}" + "长" * 19 for n in range(4)]
    made = await _use(db_session, row, lead, turn, "ask_human", {**ASK, "options": options})
    assert "code" in made, made
    child = await _child(db_session, made)
    # 最后多出来的一个是平台加的「该问别人」。
    assert [o["label"] for o in child.ask["options"]][:4] == options
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"))
    )
    assert card.target == {"user_id": "ou_a"} and options[3] in str(card.payload["card"])


GOOD = {"question": "发给谁？", "options": ["全员", "管理层"]}


@pytest.mark.parametrize(
    ("item", "says"),
    [
        ("发给谁？", "第 2 条要是对象"),
        ({**GOOD, "question": "问" * 81}, "第 2 条的 question 要 1～80 字"),
        ({**GOOD, "question": " "}, "第 2 条的 question 要 1～80 字"),
        ({**GOOD, "options": []}, "第 2 条的 options 要 1～4 个"),
        ({**GOOD, "options": ["一", "二", "三", "四", "五"]}, "第 2 条的 options 要 1～4 个"),
        ({**GOOD, "options": ["全员", "长" * 41]}, "第 2 条第 2 个选项要 1～40 字"),
        ({**GOOD, "options": ["全员", ""]}, "第 2 条第 2 个选项要 1～40 字"),
        ({**GOOD, "options": ["全员", " 全员 "]}, "第 2 条的选项有重复"),
    ],
    ids=[
        "not_an_object",
        "long_question",
        "no_question",
        "no_options",
        "too_many_options",
        "long_option",
        "blank_option",
        "same_option_twice",
    ],
)
async def test_a_question_in_a_list_that_cannot_be_shown_is_sent_back(db_session, item, says):
    lead, _, _, row, turn = await _working(db_session)
    args = {**ASK, "items": [GOOD, item]}
    await _refused(db_session, row, lead, turn, "ask_human", args, says)


async def test_a_list_of_questions_right_at_the_limits_is_asked(db_session):
    lead, _, _, row, turn = await _working(db_session)
    full = {"question": "问" * 80, "options": [f"{n}" + "长" * 39 for n in range(4)]}
    items = [full, {"question": "发给谁？", "options": ["全员"]}]
    made = await _use(db_session, row, lead, turn, "ask_human", {**ASK, "items": items})
    assert "code" in made, made
    asked = (await _child(db_session, made)).ask["items"]
    assert [
        {"question": i["question"], "options": [o["label"] for o in i["options"]]} for i in asked
    ] == items


async def test_a_colleague_who_left_is_not_asked_or_given_work(db_session):
    lead, _, _, row, turn = await _working(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    bob.status = "disabled"
    await db_session.commit()
    says = "不存在或未启用"
    ask = {**ASK, "to_user_id": str(bob.id)}
    await _refused(db_session, row, lead, turn, "ask_human", ask, says)
    work = {
        "title": "盘点退货仓",
        "brief": "数一遍退货架",
        "assignee": {"type": "human", "id": str(bob.id)},
        "human_only": "要到仓库现场",
        "human_reason": "offline",
    }
    await _refused(db_session, row, lead, turn, "create_task", work, says)
    stuck = {**STUCK, "handler_id": str(bob.id)}
    await _refused(db_session, row, lead, turn, "report_stuck", stuck, says)
    pick = {**STUCK, "candidate_ids": [str(bob.id)]}
    await _refused(db_session, row, lead, turn, "report_stuck", pick, says)
    # 他还在职时都能交到他手里。
    bob.status = "active"
    await db_session.commit()
    for name, args in (("ask_human", ask), ("create_task", work), ("report_stuck", stuck)):
        made = await _use(db_session, row, lead, turn, name, args)
        assert "error" not in made, made


async def test_too_many_people_to_pick_from_are_sent_back(db_session):
    lead, _, _, row, turn = await _working(db_session)
    people = [
        str((await _person(db_session, lead, f"p{n}", f"ou_p{n}")).id)
        for n in range(service.CANDIDATES_MAX + 1)
    ]
    await db_session.commit()
    says = f"candidate_ids 最多 {service.CANDIDATES_MAX} 位"
    args = {**STUCK, "candidate_ids": people}
    await _refused(db_session, row, lead, turn, "report_stuck", args, says)
    args["candidate_ids"] = people[:-1]
    assert (await _use(db_session, row, lead, turn, "report_stuck", args))["ok"]


@pytest.mark.parametrize(
    ("choices", "says"),
    [
        (["保留"], "choices 要 2–"),
        ([f"方案{n}" for n in range(service.CHOICES_MAX + 1)], "choices 要 2–"),
        (["保留", "删" * (service.CHOICE_LABEL_MAX + 1)], "不能重复，最多"),
        (["保留", "保留"], "不能重复，最多"),
        (["保留", ""], "不能重复，最多"),
    ],
    ids=["only_one", "too_many", "too_long", "same_twice", "blank"],
)
async def test_buttons_that_cannot_be_drawn_are_sent_back(db_session, choices, says):
    lead, _, _, row, turn = await _working(db_session)
    args = {"reason": "旧的退货表还留不留", "choices": choices}
    await _refused(db_session, row, lead, turn, "report_stuck", args, says)


@pytest.mark.parametrize("count", [2, service.CHOICES_MAX])
async def test_buttons_right_at_the_limits_are_taken(db_session, count):
    lead, _, _, row, turn = await _working(db_session)
    choices = [f"{n}" + "长" * (service.CHOICE_LABEL_MAX - 1) for n in range(count)]
    args = {"reason": "旧的退货表还留不留", "choices": choices}
    assert (await _use(db_session, row, lead, turn, "report_stuck", args))["ok"]
    noted = await db_session.scalar(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "stuck"
        )
    )
    assert noted["choices"] == choices


# ---- 做之前请人批准 ---------------------------------------------------------------------------


async def test_the_lead_does_not_stop_the_whole_task_for_one_approval(db_session):
    lead, _, _, row, turn = await _working(db_session)
    row.dispatcher_bot_id = lead.id  # 他牵头的事：停成等批准，别的步骤会一起停
    await db_session.commit()
    says = "牵头的事不用它：要人定的用 ask_human"
    await _refused(db_session, row, lead, turn, "request_approval", PLAN, says)


async def test_no_approval_is_asked_while_waiting_for_subtasks(db_session):
    lead, helper, _, row, turn = await _working(db_session)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "查退货率", "brief": "b", "assignee": {"type": "bot", "id": str(helper.id)}},
    )
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    assert row.waiting_on["codes"] == [made["code"]]
    says = "已经在等子任务的结果"
    await _refused(db_session, row, lead, turn, "request_approval", PLAN, says)


async def test_someone_who_cannot_use_the_employee_is_not_asked_to_approve(db_session):
    """同意之后以他的身份做：他用不了这位员工的话，点了也开不了工。"""
    lead, _, alice, row, turn = await _working(db_session)
    bob = await _person(db_session, lead, "bob", "ou_b")
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=alice.id))
    await db_session.commit()
    args = {**PLAN, "to_user_id": str(bob.id)}
    says = "bob不在你的可用名单里"
    await _refused(db_session, row, lead, turn, "request_approval", args, says)
    # 换成能用的人就请得到。
    args["to_user_id"] = str(alice.id)
    assert (await _use(db_session, row, lead, turn, "request_approval", args))["ok"]
    line = await db_session.scalar(
        select(WorkTaskEvent.human_text).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "approval_request"
        )
    )
    assert line == f"请alice批准：{PLAN['action']}"
