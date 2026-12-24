"""有人补充之后重新开工：以说话的人的身份做；没有权限推进这件事的人，不能借它写业务系统。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import InboundEvent, Task, WorkTask
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import execute, tools
from coreman.runtime.worker.chat import work
from tests.integration.test_group_dispatch import (
    CHAT,
    _person,
    another_bot,
    dispatcher_bot,
    say,
)


async def _row(db_session, **fields):
    """alice 发起、小工在做的一件事，bob 是旁人（除非 fields 另说）。"""
    lead = await dispatcher_bot(db_session, mode="on")
    helper = await another_bot(db_session, lead, "worker_bot", "小工")
    alice = await _person(db_session, "u1", "alice")
    bob = await _person(db_session, "u2", "bob")
    row = WorkTask(
        title="整理库存",
        status="in_progress",
        platform="feishu",
        chat_id=CHAT,
        assignee_bot_id=helper.id,
        requester_user_id=alice.id,
        principal_user_id=alice.id,
        dispatcher_bot_id=lead.id,
        **{k: v(bob) for k, v in fields.items()},
    )
    db_session.add(row)
    await db_session.commit()
    return lead, helper, alice, bob, row


async def _adds(db_session, lead, helper, row, person, pid: str) -> Task:
    """`person` 在群里补充一句，返回因此排上的那一轮。"""
    await say(db_session, lead, f"om-{pid}", "顺便改一下", user=pid)
    inbound = await db_session.scalar(
        select(InboundEvent).where(InboundEvent.platform_msg_id == f"om-{pid}")
    )
    await dispatch.record(
        db_session,
        plan=dispatch.Plan(action="append", task_code=row.code, note="顺便改一下"),
        dispatcher=lead,
        chat_id=CHAT,
        event_id=inbound.id,
        requester_id=person.id,
        requester_name=person.display_name,
        staff=[dispatch.Employee("worker_bot", "小工", "库存", helper.id)],
        decision_id=None,
        chat_task_id=1,
        live=True,
        requester_pid=pid,
    )
    await db_session.commit()
    await db_session.refresh(row)
    queued = await db_session.scalar(
        select(Task)
        .where(Task.session_key == work_session_key(row.code), Task.kind == "chat")
        .order_by(Task.id.desc())
    )
    assert queued is not None
    return queued


async def test_a_note_in_the_group_runs_as_whoever_spoke(db_session):
    lead, helper, alice, bob, row = await _row(db_session)
    task = await _adds(db_session, lead, helper, row, bob, "u2")
    # 这一轮是 bob 的：确认卡只认他，不认发起人。
    assert task.user_id == bob.id and row.principal_user_id == bob.id
    # 但他只是旁人：不能借这件事写业务系统。
    assert await work_writes.refused(db_session, row, bob.id, task.payload)
    assert await work_writes.where(db_session, task, bob.id) is None
    assert "不能借这件事改业务系统" in await work_writes.why_not(db_session, task, bob.id)
    # 发起人接着说一句：换回他的身份，照常能写。
    task = await _adds(db_session, lead, helper, row, alice, "u1")
    assert task.user_id == alice.id
    assert not await work_writes.refused(db_session, row, alice.id, task.payload)
    assert (await work_writes.where(db_session, task, alice.id))["chat_id"] == CHAT


@pytest.mark.parametrize(
    "fields",
    [
        {"reviewer_user_id": lambda bob: bob.id},
        {"owners": lambda bob: {"tech": {"id": str(bob.id), "name": "bob"}}},
        {"owners": lambda bob: {"requirement": {"id": str(bob.id), "name": "bob"}}},
    ],
)
async def test_people_who_may_push_it_can_write_after_their_note(db_session, fields):
    lead, helper, _, bob, row = await _row(db_session, **fields)
    row.principal_user_id = row.requester_user_id
    await db_session.commit()
    task = await _adds(db_session, lead, helper, row, bob, "u2")
    assert task.user_id == bob.id
    assert not await work_writes.refused(db_session, row, bob.id, task.payload)
    assert (await work_writes.where(db_session, task, bob.id))["chat_id"] == CHAT


async def test_a_comment_on_the_page_is_no_way_around_it(db_session):
    _, _, _, bob, row = await _row(db_session)
    row.status, row.claimed_at = "waiting", row.created_at
    row.waiting_on = {"kind": "human", "user_id": str(bob.id), "human_text": "等 bob"}
    await db_session.commit()
    assert await execute.resume(db_session, row, bob, "顺便改一下")
    await db_session.commit()
    assert row.principal_user_id == bob.id
    task = await db_session.scalar(select(Task).where(Task.kind == "chat").order_by(Task.id.desc()))
    assert task.user_id == bob.id
    assert await work_writes.refused(db_session, row, bob.id, task.payload)


async def test_talking_to_the_employee_directly_is_no_way_around_it(db_session):
    _, helper, _, bob, row = await _row(db_session)
    ctx = SimpleNamespace(task=SimpleNamespace(id=None, payload={}))
    intake = SimpleNamespace(
        session_key=work_session_key(row.code),
        bot=helper,
        speaker=SimpleNamespace(user_id=bob.id, display_name="bob"),
    )
    await work.drive_follow_up(db_session, ctx, intake)
    await db_session.commit()
    assert row.principal_user_id == bob.id
    # 之后平台接着排的每一轮（子任务交回、巡检叫醒）都以他的身份做，同样不行。
    assert await work_writes.refused(db_session, row, bob.id, {"work_trigger": "patrol"})


async def test_principals_from_before_this_are_left_alone(db_session):
    """升级前就换过的代表人没有记号：照旧能写，不让正在做的事忽然停下。"""
    _, _, _, bob, row = await _row(db_session)
    row.principal_user_id = bob.id
    await db_session.commit()
    assert not await work_writes.refused(db_session, row, bob.id, {"work_trigger": "comment"})


@pytest.mark.parametrize("way", ["page", "chat"])
@pytest.mark.parametrize("begun", [True, False])
async def test_telling_it_to_carry_on_is_no_way_around_it(db_session, way: str, begun: bool):
    """做到一半在任务页点「开工」、或在私聊里叫它接着做，和补一句话一样。还没开工的谁都能叫
    （原来的规则），以他的身份做。"""
    _, helper, _, bob, row = await _row(db_session)
    if begun:
        row.status, row.claimed_at = "waiting", row.created_at
        row.waiting_on = {"kind": "human", "human_text": "等补充"}
    else:
        row.status, row.start_mode = "todo", "manual"
    await db_session.commit()
    if way == "page":
        await execute.drive_start(db_session, row, bob)
    else:
        cap = tools.Capability(0, helper.id, bob.id, "chat")
        out = await tools.start_task(db_session, helper, cap, {"codes": [row.code]})
        assert out["results"][0]["started"], out
    await db_session.commit()
    task = await db_session.scalar(select(Task).where(Task.kind == "chat").order_by(Task.id.desc()))
    assert task.user_id == bob.id
    assert await work_writes.refused(db_session, row, bob.id, task.payload) is begun


async def test_the_round_he_approved_may_write_even_if_he_only_commented_before(db_session):
    """先补过话、后来平台请他批准、他点了同意：那一轮以他的身份做，能写。"""
    _, helper, _, bob, row = await _row(db_session)
    row.status, row.claimed_at = "waiting", row.created_at
    row.waiting_on = {"kind": "human", "user_id": str(bob.id), "human_text": "等 bob"}
    await db_session.commit()
    assert await execute.resume(db_session, row, bob, "顺便改一下")
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等批准"}
    await execute._hand_back(db_session, row, bob, "同意了", approved=True)
    await db_session.commit()
    task = await db_session.scalar(select(Task).where(Task.kind == "chat").order_by(Task.id.desc()))
    assert task.payload["work_trigger"] == "approved" and task.user_id == bob.id
    assert not await work_writes.refused(db_session, row, bob.id, task.payload)
    # 只管那一轮：平台之后自己接着排的，仍按他只是补过话算。
    assert await work_writes.refused(db_session, row, bob.id, {"work_trigger": "patrol"})
