"""私聊里建任务、建任务群、换运行时的确认卡：接手人用不了先换人，没处理的最多五张，没开工要照实说。"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    InteractionState,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import chat_create, execute, group_create, tools
from coreman.core.work_tasks.service import WorkTaskError
from tests.integration import test_dispatcher_runtime_switch as switching
from tests.integration.test_work_task_group_create import (
    FakeFeishu,
    _args,
    _click,
    _setup,
    _single,
)

PLAIN = {"brief": "核对正在进行和即将上线的促销，列出优惠内容和起止时间。", "summary": "列出促销"}


def _task(
    assignee_type: str, assignee_id: uuid.UUID, title: str = "核对商城促销"
) -> dict[str, Any]:
    return {"title": title, "assignee": {"type": assignee_type, "id": str(assignee_id)}, **PLAIN}


async def _cards(db_session, kind: str = "send") -> list[str]:
    rows = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == kind).order_by(OutboxItem.id)
    )
    return [json.dumps(row.payload["card"], ensure_ascii=False) for row in rows]


async def _open_cards(db_session, bot: Bot, user: User, count: int) -> list[InteractionState]:
    """这个人手上还没处理的确认卡。"""
    states = [
        InteractionState(
            bot_id=bot.id,
            kind=chat_create.KIND,
            scope_key=f"earlier:{n}:{uuid.uuid4()}",
            state={"user_id": str(user.id)},
            status="open",
            expires_at=utcnow() + timedelta(hours=1),
        )
        for n in range(count)
    ]
    db_session.add_all(states)
    await db_session.commit()
    return states


def _let_go(state: InteractionState, how: str) -> None:
    """这张卡不再等他：他取消了，或者过了期（过期的没人点就一直是 open）。"""
    if how == "cancelled":
        state.status = "cancelled"
    else:
        state.expires_at = utcnow() - timedelta(minutes=1)


async def _states(db_session) -> int:
    return int(await db_session.scalar(select(func.count()).select_from(InteractionState)) or 0)


# ---- 接手人 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "why"),
    [
        ("employee disabled", "「员工e0」已停用"),
        ("employee not for him", "不在「员工e0」的可用名单里"),
        ("colleague left", "bob的账号没有启用"),
    ],
)
async def test_an_assignee_who_cannot_take_it_is_replaced_before_any_card(
    db_session, who: str, why: str
):
    """接手的停用了、他用不了：当场告诉员工换一位，不出一张点了才失败的卡。"""
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    lead.group_role = "member"
    doer, spare = staff
    if who == "employee disabled":
        doer.enabled = False
    elif who == "employee not for him":
        db_session.add(BotAllowedUser(bot_id=doer.id, user_id=bob.id))
    else:
        bob.status = "disabled"
    await db_session.commit()
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    chosen = _task("human", bob.id) if who == "colleague left" else _task("bot", doer.id)
    out = await tools.invoke(db_session, cap, lead, "create_task", chosen)
    assert out["error"] == "invalid_arguments" and out["stop"] is False
    assert why in out["message"] and "换一位接手人" in out["message"]
    assert await _cards(db_session) == [] and await _states(db_session) == 0

    # 换上的这位只给名单里的人用，他在名单里。
    db_session.add(BotAllowedUser(bot_id=spare.id, user_id=alice.id))
    await db_session.commit()
    out = await tools.invoke(db_session, cap, lead, "create_task", _task("bot", spare.id))
    assert out["status"] == "pending_confirmation"


# ---- 没处理的最多五张 ------------------------------------------------------------------------


async def test_one_person_gets_at_most_five_task_cards_at_a_time(db_session):
    """员工一遍遍地换个标题再提：第六张不出，处理掉一张才能接着提；别人的不受影响。"""
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    lead.group_role = "member"
    await db_session.commit()
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)

    async def propose(title: str) -> dict[str, Any]:
        made = await tools.invoke(
            db_session, cap, lead, "create_task", _task("bot", staff[0].id, title)
        )
        await db_session.commit()
        return made

    for n in range(5):
        assert (await propose(f"核对第 {n} 批"))["status"] == "pending_confirmation"
    refused = await propose("核对第 5 批")
    assert refused["error"] == "too_many_pending" and refused["stop"] is True
    assert "先确认或取消" in refused["message"]
    assert len(await _cards(db_session)) == 5

    other = await chat_create.propose(
        db_session, bot=lead, chat_task=turn, user=bob, args=_task("bot", staff[0].id, "另一件")
    )
    assert other["status"] == "pending_confirmation"
    hers = InteractionState.state["user_id"].astext == str(alice.id)
    one, two = await db_session.scalars(select(InteractionState).where(hers).limit(2))
    clicked = {"user": "alice", "verb": "cancel", "selected": {}}
    assert await _click(db_session, lead, cipher, turn, one.id, **clicked) == (
        "work_task_create_cancelled"
    )
    assert (await propose("核对第 5 批"))["status"] == "pending_confirmation"
    assert (await propose("核对第 6 批"))["error"] == "too_many_pending"
    _let_go(two, "expired")
    await db_session.commit()
    assert (await propose("核对第 6 批"))["status"] == "pending_confirmation"


@pytest.mark.parametrize("how", ["cancelled", "expired"])
async def test_the_limit_covers_group_cards_too(db_session, how: str):
    lead, _, alice, bob, staff, turn = await _setup(db_session)
    waiting = await _open_cards(db_session, lead, alice, 5)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    refused = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert refused["error"] == "too_many_pending" and refused["stop"] is True
    assert await _cards(db_session) == [] and await _states(db_session) == 5

    # 少一张就能接着提；别人手上的不算在他头上。
    _let_go(waiting[0], how)
    await _open_cards(db_session, lead, bob, 5)
    made = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert made["status"] == "pending_confirmation" and len(await _cards(db_session)) == 1


@pytest.mark.parametrize("how", ["cancelled", "expired"])
async def test_the_limit_covers_runtime_switch_cards_too(db_session, how: str):
    env = await switching._setup(db_session, 1)
    waiting = await _open_cards(db_session, env.lead, env.ops, 5)
    args = {"bots": [env.bots[0].bot_key], "target": "node-2 / claude"}
    cap = switching._cap(env, env.ops)
    refused = await tools.invoke(db_session, cap, env.lead, "propose_runtime_switch", args)
    assert refused["error"] == "too_many_pending" and refused["stop"] is True
    assert await _cards(db_session) == [] and await _states(db_session) == 5

    _let_go(waiting[0], how)
    await _open_cards(db_session, env.lead, await switching._person(db_session, "carol"), 5)
    made = await tools.invoke(db_session, cap, env.lead, "propose_runtime_switch", args)
    assert made["status"] == "pending_confirmation" and len(await _cards(db_session)) == 1


# ---- 建好了却没开工 --------------------------------------------------------------------------


async def _not_started(db_session, reason: str) -> WorkTask:
    """任务建好了、没有排回合，经过里记着原因。"""
    row = await db_session.scalar(select(WorkTask))
    assert row.status == "todo" and row.claimed_at is None
    turns = select(Task.id).where(Task.session_key == f"work:{row.code}")
    assert await db_session.scalar(turns) is None
    noted = select(WorkTaskEvent.human_text).where(
        WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "start_failed"
    )
    assert reason in str(await db_session.scalar(noted))
    return row


async def test_the_card_says_so_when_the_employee_could_not_start(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """点了确认、任务建好了，但接手的员工没能开工：不能写成已开工，要告诉他怎么再开。"""
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    args = _single(staff[0], tech_owner="requester", goal_kind="development")
    assert (await tools.invoke(db_session, cap, lead, "create_task", args))["status"] == (
        "pending_confirmation"
    )
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))

    async def cannot(*_: Any, **__: Any) -> None:
        raise WorkTaskError(409, "运行节点离线")

    monkeypatch.setattr(execute, "start", cannot)
    clicked = {"user": "alice", "verb": "confirm", "selected": {}}
    assert await _click(db_session, lead, cipher, turn, state.id, **clicked) == "work_task_created"
    row = await _not_started(db_session, "运行节点离线")
    (shown,) = await _cards(db_session, "card_update")
    assert "员工e0没能开工：运行节点离线" in shown and f"开工 {row.code}" in shown
    assert "已开工" not in shown


async def test_the_group_card_says_so_when_the_lead_could_not_start(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """开发类的事以技术负责人的身份做，他不在调度员的可用名单里：群建好了，但没人在牵头。"""
    lead, cipher, alice, bob, staff, turn = await _setup(db_session)
    db_session.add(BotAllowedUser(bot_id=lead.id, user_id=alice.id))
    await db_session.commit()
    monkeypatch.setattr(group_create, "make_client", FakeFeishu())
    cap = tools.Capability(turn.id, lead.id, alice.id, "chat", private=True)
    made = await tools.invoke(db_session, cap, lead, "create_task_group", _args(staff, [bob]))
    assert made["status"] == "pending_confirmation"
    await db_session.commit()
    state = await db_session.scalar(select(InteractionState))
    clicked = {"user": "alice", "verb": "confirm", "selected": {"bots": [], "people": []}}
    assert await _click(db_session, lead, cipher, turn, state.id, **clicked) == (
        "work_task_group_created"
    )
    row = await _not_started(db_session, "可用名单")
    assert row.chat_id == "oc_task_group" and row.principal_user_id == bob.id
    (shown,) = await _cards(db_session, "card_update")
    assert "已建好任务和群，但没能开工：代表人不在" in shown and "牵头开工" not in shown
