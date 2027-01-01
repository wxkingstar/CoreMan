"""交付时写的安排：写错的当场打回，截止时间带到新任务上；没开工的事谁来开、到期催不催。"""

from __future__ import annotations

import uuid
from datetime import timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, Setting, Task, User, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, agent_tools, cards, due, service
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_follow_up import _answer, _items, _left, _planned, _queued
from tests.integration.test_work_task_follow_up import _deliver as _hand_in
from tests.integration.test_work_task_progress import BASE, PLAN, _person, _setup

BY_HAND = {"human_only": "要到现场接线", "human_reason": "offline"}


async def _submit(db_session, row: WorkTask, bot, items: Any) -> tuple[Task, dict[str, Any]]:
    """员工在它的一轮里交付，带着安排。"""
    turn = Task(
        bot_id=bot.id, kind="chat", session_key=f"work:{row.code}", status="running", payload={}
    )
    db_session.add(turn)
    await db_session.flush()
    args = {"result": "已上线", "output": "全文", "digest": "记要", "aftercare": items}
    out = await agent_tools.invoke(
        db_session, row, bot, "submit_result", args, chat_task_id=turn.id, base_url=BASE
    )
    await db_session.commit()
    return turn, out


async def _deliver(db_session, row: WorkTask, bot, items: Any) -> None:
    """交付、这一轮结束：平台把安排分流下去。"""
    turn, out = await _submit(db_session, row, bot, items)
    assert out.get("ok"), out
    await work.settle_turn(
        db_session,
        code=row.code,
        bot_id=bot.id,
        chat_task_id=turn.id,
        body="已上线",
        log_status="success",
        error_message=None,
        base_url=BASE,
    )
    await db_session.commit()
    await db_session.refresh(row)
    assert row.status == "done"


async def _refused(db_session, row: WorkTask, bot, items: Any) -> str:
    """交付被打回，什么都没记下；返回写给员工看的原因。"""
    _, out = await _submit(db_session, row, bot, items)
    assert out.get("error") == "invalid_arguments", out
    recorded = select(WorkTaskEvent.id).where(
        WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "submitted"
    )
    assert await db_session.scalar(recorded) is None
    return str(out["message"])


async def _notices(db_session, row: WorkTask) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:aftercare:%"))
        )
    )


# ---- 截止时间 --------------------------------------------------------------------------------


async def test_deadlines_in_the_plan_reach_the_new_tasks(db_session):
    lead, helper, _, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await db_session.commit()
    # 不写时默认三天后；这里写的都更晚，而且不是按 UTC 写的。
    first = (utcnow() + timedelta(days=9)).replace(microsecond=0)
    dates = [
        (first + timedelta(days=n)).astimezone(timezone(timedelta(hours=8))) for n in (0, 1, 2)
    ]
    plans = [
        {"kind": "todo", "to_id": str(bob.id), "text": "装好门禁", **BY_HAND},
        {"kind": "ai", "to_id": str(helper.id), "text": "补重试测试"},
        {"kind": "decide", "to_id": str(bob.id), "text": "要不要修照片同步"},
    ]
    items = [{**plan, "due_at": at.isoformat()} for plan, at in zip(plans, dates, strict=True)]
    await _deliver(db_session, root, lead, items)
    alice = await db_session.get(User, root.principal_user_id)
    assert await aftercare.start_all(db_session, root, alice)
    await db_session.commit()
    todo, decide, ai = await _planned(db_session, root)
    assert [todo.due_at, ai.due_at, decide.due_at] == dates


@pytest.mark.parametrize(
    ("written", "why"),
    [("2027-01-05T18:00:00", "要带时区"), ("下周五下班前", "ISO 8601")],
    ids=["no zone", "in words"],
)
async def test_a_deadline_that_cannot_be_read_is_sent_back(db_session, written: str, why: str):
    """不带时区的会差几个小时、写成话的读不出来：打回去，写明是第几条。"""
    lead, _, alice, root = await _setup(db_session)
    good = {"kind": "notice", "to_id": str(alice.id), "text": "以后按拆单金额算"}
    bad = {"kind": "decide", "to_id": str(alice.id), "text": "要不要修照片同步", "due_at": written}
    said = await _refused(db_session, root, lead, [good, bad])
    assert "第 2 条的 due_at" in said and why in said


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        ({"when": "满 100 单"}, "readonly=true、start_at"),
        ({"start_at": "2020-01-01T00:00:00+08:00"}, "要在将来"),
        ({"start_at": "下周一"}, "ISO 8601"),
        ({"readonly": "yes"}, "true 或 false"),
        ({"kind": "decide", "readonly": True}, "只给 kind=ai 用"),
    ],
)
async def test_when_to_start_must_make_sense(db_session, extra: dict[str, Any], why: str):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await db_session.commit()
    to = alice.id if "kind" in extra else helper.id
    item = {"kind": "ai", "to_id": str(to), "text": "核对退款", **extra}
    assert why in await _refused(db_session, root, lead, [item])


# ---- 安排给谁 --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["todo", "decide", "check", "notice"])
@pytest.mark.parametrize("who", ["left", "unknown"])
async def test_someone_who_is_not_here_cannot_be_given_anything(db_session, kind: str, who: str):
    lead, _, _, root = await _setup(db_session)
    gone = await _person(db_session, "gone")
    gone.status = "disabled"
    await db_session.commit()
    to_id = gone.id if who == "left" else uuid.uuid4()
    item = {"kind": kind, "to_id": str(to_id), "text": "看一眼", **BY_HAND}
    assert "第 1 条的 to_id 不是在职同事" in await _refused(db_session, root, lead, [item])


async def test_an_employee_needs_someone_to_work_for(db_session):
    """AI 员工接着做要以代表人的身份：这件事没有代表人就安排不了。"""
    lead, helper, _, root = await _setup(db_session)
    helper.enabled = True
    root.principal_user_id = None
    await db_session.commit()
    item = {"kind": "ai", "to_id": str(helper.id), "text": "补重试测试"}
    assert "没有代表人" in await _refused(db_session, root, lead, [item])


async def test_a_plan_of_the_wrong_shape_is_sent_back(db_session):
    lead, _, alice, root = await _setup(db_session)
    one = {"kind": "notice", "to_id": str(alice.id), "text": "看一眼"}
    many = [{**one, "text": f"看一眼 {n}"} for n in range(aftercare.ITEMS_MAX + 1)]
    limit = f"最多 {aftercare.ITEMS_MAX} 条"
    assert limit in await _refused(db_session, root, lead, one)
    assert limit in await _refused(db_session, root, lead, many)
    assert "第 2 条要是对象" in await _refused(db_session, root, lead, [one, "跟进一下"])
    # 正好到上限的照收。
    assert (await _submit(db_session, root, lead, many[:-1]))[1]["ok"]


async def test_a_proposal_names_a_real_employee(db_session):
    lead, _, alice, root = await _setup(db_session)
    item = {"kind": "todo", "to_id": str(alice.id), "text": "配好告警群"}
    item |= {"proposal": PLAN | {"bot_id": "数据助手"}}
    assert "proposal.bot_id 要是 AI 员工的 id" in await _refused(db_session, root, lead, [item])


# ---- 知会 ------------------------------------------------------------------------------------


async def test_a_notice_to_someone_outside_the_chat_app_does_not_stop_the_delivery(db_session):
    """同事没有飞书身份，@ 不到他：只在任务上留一笔，别人照样通知到。"""
    lead, _, alice, root = await _setup(db_session)
    dave = User(login_name="dave", display_name="dave", email="dave@example.test")
    db_session.add(dave)
    await db_session.commit()
    items = [
        {"kind": "notice", "to_id": str(who.id), "text": "以后按拆单金额算"}
        for who in (dave, alice)
    ]
    await _deliver(db_session, root, lead, items)
    (sent,) = await _notices(db_session, root)
    assert sent.payload["_mention_user_id"] == "ou_alice"
    noted = await aftercare.view(db_session, root)
    assert [x["to_name"] for x in noted] == ["dave", "alice"]


async def test_a_notice_is_only_sent_where_there_is_a_group(db_session):
    """任务页上建的事没有群：知会记在任务上，不排一条没处可发的消息。"""
    lead, _, alice, root = await _setup(db_session, source="web")
    root.platform = root.chat_id = None
    await db_session.commit()
    item = {"kind": "notice", "to_id": str(alice.id), "text": "以后按拆单金额算"}
    await _deliver(db_session, root, lead, [item])
    assert await _notices(db_session, root) == []
    assert [x["text"] for x in await aftercare.view(db_session, root)] == ["以后按拆单金额算"]


# ---- 点通过只开卡上列出的 --------------------------------------------------------------------


async def test_passing_starts_only_what_the_card_listed(db_session):
    """重新交付时有一件已经开过工、又取消了，验收卡上没列它；之后有人把它重开：点通过不带着它开工。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    plan = _items(helper, "补重试测试", "整理文档")
    await _hand_in(db_session, root, lead, plan, review=alice)
    keys = await _left(db_session, root)
    await aftercare.start_all(db_session, root, alice, [keys["整理文档"]])
    (dropped,) = await _planned(db_session, root)
    await _answer(db_session, root, alice, "reject", "文案不对")
    await service.cancel(db_session, dropped, alice, "先不整理")
    await db_session.commit()
    await _hand_in(db_session, root, lead, plan, review=alice)
    assert [x["text"] for x in root.ask["follow"]] == ["补重试测试"]
    await service.reopen(db_session, dropped, alice, "还是要整理")
    await db_session.commit()
    turns = len(await _queued(db_session, dropped))

    await _answer(db_session, root, alice, "pass")
    dropped, kept = await _planned(db_session, root)
    assert kept.claimed_at is not None and len(await _queued(db_session, kept)) == 1
    assert dropped.status == "todo"
    assert len(await _queued(db_session, dropped)) == turns


# ---- 没开工的到期照常催 ----------------------------------------------------------------------


async def test_an_unstarted_task_for_an_employee_is_chased_when_due(db_session):
    """派给 AI 员工、忘了点开工的事：快到期、超期都提醒提出人，写明还没开工。"""
    _, helper, alice, _ = await _setup(db_session)
    helper.enabled = True
    db_session.add(Setting(key=cards.NOTIFIER_SETTING, value=str(helper.id)))
    now = utcnow()
    row = await service.create(
        db_session,
        alice,
        title="补重试测试",
        assignee=service.Assignee("bot", helper.id),
        due_at=now + timedelta(hours=30),
    )
    await db_session.commit()

    async def reminders(kind: str) -> list[OutboxItem]:
        key = f"work-task:{row.id}:{kind}:%"
        return list(
            await db_session.scalars(select(OutboxItem).where(OutboxItem.dedupe_key.like(key)))
        )

    for kind, hours in (("due_soon", 10), ("overdue", 31)):
        assert await due.tick(db_session, now + timedelta(hours=hours), BASE) == 1
        await db_session.commit()
        (sent,) = await reminders(kind)
        assert sent.target == {"user_id": "ou_alice"}
        shown = str(sent.payload["card"])
        assert "数据助手还没开工：去任务页点「开工」" in shown and "去处理" in shown
        # 过一会儿再查，同样的提醒不再来一次。
        assert await due.tick(db_session, now + timedelta(hours=hours, minutes=5), BASE) == 0
