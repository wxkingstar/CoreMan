"""私聊里建任务、建任务群的参数写错：说清怎么改，不发卡。工具入口不按 schema 校验，只有这一道。"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select

from coreman.core.db.models import InboundEvent, InteractionState, OutboxItem, UserIdentity
from coreman.core.work_tasks import chat_create, group_create, tools
from coreman.core.work_tasks.service import BRIEF_MAX, SUMMARY_MAX, TITLE_MAX
from tests.integration import test_work_task_chat_create as private_chat
from tests.integration.test_work_task_group_create import _args, _setup, _single

SOMEONE = str(uuid.UUID(int=1))


async def _nothing_sent(db_session) -> None:
    assert await db_session.scalar(select(InteractionState.id)) is None
    assert await db_session.scalar(select(OutboxItem.id)) is None


async def _refused(db_session, result: Any, said: str) -> None:
    """退回让员工改了再交（stop=false），说得出错在哪一项，没有发卡。"""
    assert result["error"] == "invalid_arguments" and result["stop"] is False, result
    assert said in result["message"]
    await _nothing_sent(db_session)


async def _card(db_session) -> dict[str, Any]:
    sent = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    return sent.payload["card"]


# ---- 建任务 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"title": " \n "}, "title 不能为空"),
        ({"title": "长" * (TITLE_MAX + 1)}, f"title 最多 {TITLE_MAX} 字"),
        ({"summary": "长" * (SUMMARY_MAX + 1)}, f"summary 最多 {SUMMARY_MAX} 字"),
        ({"brief": "  "}, "brief 不能为空"),
        ({"brief": "长" * (BRIEF_MAX + 1)}, f"brief 最多 {BRIEF_MAX} 字"),
        ({"priority": "asap"}, "priority 只能是 normal、high、urgent"),
        ({"assignee": "bob"}, "必须指定接手人"),
        ({"assignee": {"type": "team", "id": SOMEONE}}, "必须指定接手人"),
        ({"assignee": {"type": "human", "id": "bob"}}, "assignee.id 要用 find_assignees"),
        ({"assignee": {"type": "human"}}, "assignee.id 要用 find_assignees"),
    ],
    ids=[
        "no_title",
        "long_title",
        "long_summary",
        "no_brief",
        "long_brief",
        "priority",
        "assignee_not_an_object",
        "assignee_type",
        "assignee_by_name",
        "assignee_without_id",
    ],
)
async def test_a_wrong_argument_goes_back_to_the_employee(db_session, wrong, said):
    bot, alice, bob, turn = await private_chat._setup(db_session)
    cap = tools.Capability(turn.id, bot.id, alice.id, "chat", private=True)
    args = {**private_chat._args("human", bob.id), **wrong}
    await _refused(db_session, await tools.invoke(db_session, cap, bot, "create_task", args), said)


async def test_arguments_right_at_the_limit_are_accepted(db_session):
    bot, alice, bob, turn = await private_chat._setup(db_session)
    cap = tools.Capability(turn.id, bot.id, alice.id, "chat", private=True)
    args = {
        **private_chat._args("human", bob.id),
        "title": "标" * TITLE_MAX,
        "summary": "说" * SUMMARY_MAX,
        "brief": "长" * BRIEF_MAX,
        "priority": "urgent",
    }
    result = await tools.invoke(db_session, cap, bot, "create_task", args)
    assert result["status"] == "pending_confirmation"
    text = json.dumps(await _card(db_session), ensure_ascii=False)
    assert "标" * TITLE_MAX in text and "说" * SUMMARY_MAX in text and "优先级：紧急" in text
    # 说明太长：卡上截短并写明全文多长、在哪看，存下的还是全文。
    assert text.count("长") == chat_create.CARD_BRIEF_MAX
    assert f"共 {BRIEF_MAX} 字，建好后在任务页看全文" in text
    state = await db_session.scalar(select(InteractionState))
    assert state.state["draft"]["brief"] == "长" * BRIEF_MAX


@pytest.mark.parametrize("missing", ["event", "chat_id"])
@pytest.mark.parametrize("tool", ["create_task", "create_task_group"])
async def test_without_the_private_chat_nothing_is_staged(db_session, tool, missing):
    lead, _, alice, bob, staff, turn = await _setup(db_session, employees=1)
    if missing == "event":
        turn.inbound_event_id = None
    else:
        (await db_session.get(InboundEvent, turn.inbound_event_id)).chat_id = ""
    await db_session.commit()
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = (
        _args(staff, [bob])
        if tool == "create_task_group"
        else _single(staff[0], tech_owner=str(bob.id), goal_kind="operation")
    )
    result = await tools.invoke(db_session, cap, lead, tool, args)
    assert result["error"] == "no_chat" and result["stop"] is True
    await _nothing_sent(db_session)


# ---- 建任务群 --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("wrong", "said"),
    [
        ({"title": ""}, "title 不能为空"),
        ({"priority": "asap"}, "priority 只能是"),
        ({"ai_employees": SOMEONE}, "ai_employees 要是 find_assignees 返回的 id 列表"),
        ({"ai_employees": ["员工e0"]}, "ai_employees 里要用 find_assignees 返回的 id"),
        (
            {"ai_employees": [str(uuid.uuid4()) for _ in range(group_create.MAX_BOTS + 1)]},
            f"ai_employees 最多 {group_create.MAX_BOTS} 个",
        ),
        ({"people": {"id": SOMEONE}}, "people 要是 find_assignees 返回的 id 列表"),
        ({"people": ["bob"]}, "people 里要用 find_assignees 返回的 id"),
        (
            {"people": [str(uuid.uuid4()) for _ in range(group_create.MAX_PEOPLE + 1)]},
            f"people 最多 {group_create.MAX_PEOPLE} 个",
        ),
        ({"tech_owner": "bob"}, "tech_owner 要用 find_assignees 返回的同事 id"),
        ({"goal_kind": "project"}, "goal_kind 要是 operation（操作类）或 development（开发类）"),
        ({"goal_kind": None}, "goal_kind 要是 operation（操作类）或 development（开发类）"),
    ],
    ids=[
        "no_title",
        "priority",
        "employees_not_a_list",
        "employee_by_name",
        "too_many_employees",
        "people_not_a_list",
        "person_by_name",
        "too_many_people",
        "owner_by_name",
        "goal",
        "no_goal",
    ],
)
async def test_a_wrong_group_argument_goes_back_to_the_dispatcher(db_session, wrong, said):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = {**_args(staff, [bob]), **wrong}
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args)
    await _refused(db_session, result, said)


async def test_a_full_list_of_employees_is_accepted(db_session):
    """刚好到上限的放行，一位不少。"""
    lead, _, alice, bob, staff, turn = await _setup(db_session, employees=group_create.MAX_BOTS)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    result = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert result["status"] == "pending_confirmation", result
    state = await db_session.scalar(select(InteractionState))
    assert [b["id"] for b in state.state["bots"]] == [str(b.id) for b in staff]


async def test_repeated_names_count_once_and_empty_lists_are_fine(db_session):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    # 同一位写了很多遍：只算一位，不当成超过上限。
    args = {
        **_args(staff, [bob]),
        "ai_employees": [str(staff[0].id)] * (group_create.MAX_BOTS + 1),
        "brief": "长" * (chat_create.CARD_BRIEF_MAX + 1),
    }
    del args["people"]
    result = await tools.invoke(db_session, cap, lead, "create_task_group", args)
    assert result["status"] == "pending_confirmation", result
    state = await db_session.scalar(select(InteractionState))
    assert state.state["bots"] == [{"id": str(staff[0].id), "name": staff[0].name}]
    assert state.state["people"] == []
    text = json.dumps(await _card(db_session), ensure_ascii=False)
    assert f"共 {chat_create.CARD_BRIEF_MAX + 1} 字，建好后在任务页看全文" in text
    assert text.count("长") == chat_create.CARD_BRIEF_MAX


# ---- 调度员私聊里派给一个人 ------------------------------------------------------------------


async def test_the_dispatcher_hands_a_task_to_a_colleague_without_offering_a_group(db_session):
    """派给同事的：不用技术负责人和类型，卡上也没有「建群开工」。"""
    lead, _, alice, bob, staff, turn = await _setup(db_session, employees=1)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = {**_single(staff[0]), "assignee": {"type": "human", "id": str(bob.id)}}
    result = await tools.invoke(db_session, cap, lead, "create_task", args)
    assert result["status"] == "pending_confirmation", result
    text = json.dumps(await _card(db_session), ensure_ascii=False)
    assert "bob（同事）" in text and "确认建立" in text and "建群开工" not in text


@pytest.mark.parametrize("wrong", ["goal", "no_goal", "no_feishu"])
async def test_the_dispatcher_is_told_why_the_group_button_cannot_be_offered(db_session, wrong):
    lead, _, alice, bob, staff, turn = await _setup(db_session, employees=1)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _single(staff[0], tech_owner=str(bob.id), goal_kind="operation")
    if wrong == "goal":
        args["goal_kind"] = "project"
    elif wrong == "no_goal":
        del args["goal_kind"]
    else:
        await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == alice.id))
        await db_session.commit()
    result = await tools.invoke(db_session, cap, lead, "create_task", args)
    said = "认不出提需求的人的飞书身份" if wrong == "no_feishu" else "goal_kind 要是"
    await _refused(db_session, result, said)
