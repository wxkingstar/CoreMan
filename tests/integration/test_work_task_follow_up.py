"""交付后安排给 AI 员工的事：列成验收卡、结果卡上的清单，人选了做的才开工；只读核对直接开工，
约了时间、写了条件的到点开工，没人选的到期归档。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import work_writes
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    aftercare,
    agent_tools,
    cards,
    delivery,
    execute,
    flow,
    service,
    view,
    whose,
)
from coreman.runtime.worker import work_task_cards
from tests.integration.test_work_task_progress import (
    BASE,
    GROUP,
    _blocks,
    _mark_sent,
    _person,
    _progress_items,
    _setup,
)

AGAIN = {"key": "pass", "label": "通过，后续按选的办"}


def _items(helper, *texts: str) -> list[dict[str, Any]]:
    return [
        {"kind": "ai", "to_id": str(helper.id), "to_name": helper.name, "text": text}
        for text in texts
    ]


async def _deliver(db_session, row, lead, items, *, review=None, before="in_progress") -> None:
    """一轮收尾时做的：定结果、把安排分流、发卡（见 worker 的 `_settle_turn`）。"""
    if review is None:
        row.status, row.ask, row.summary, row.waiting_on = "done", None, "已上线", None
    else:
        row.reviewer_user_id = review.id
        service.to_review(row, "已上线")
    await aftercare.route(db_session, row, items, bot=lead, result="已上线", base_url=BASE)
    await flow.settle(
        db_session, row, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    await db_session.commit()


async def _planned(db_session, row) -> list[WorkTask]:
    return list(
        await db_session.scalars(
            select(WorkTask)
            .where(WorkTask.related_codes.any(row.code))
            .order_by(WorkTask.id)
            .execution_options(populate_existing=True)
        )
    )


async def _left(db_session, row) -> dict[str, str]:
    """清单上还能选的：写的是什么 → 编号。"""
    return {one.item["text"]: one.key for one in await aftercare.unstarted(db_session, row)}


async def _answer(db_session, row, person, option: str, text: str = "", picks=None) -> None:
    before_ask, before = row.ask, row.status
    await execute.answer(
        db_session,
        row,
        person,
        ask_id=row.ask["id"],
        option=option,
        text=text,
        channel="web",
        picks=picks,
    )
    await flow.settle(
        db_session,
        row,
        before_ask=before_ask,
        before_status=before,
        actor_id=person.id,
        base_url=BASE,
    )
    await db_session.commit()


async def _queued(db_session, row) -> list[Task]:
    return list(
        await db_session.scalars(select(Task).where(Task.session_key == f"work:{row.code}"))
    )


async def _click(
    db_session, bot, row, *, user: str, chat: str, seq: int = 0, selected=None
) -> tuple[str, str]:
    """点交付结果卡清单下面的按钮。返回结果和这次更新成的卡片。"""
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:follow:{user}:{seq}",
        kind="card_action",
        chat_type="group",
        chat_id=chat,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": chat, "message_id": "om_card"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(row),
        "event_key": aftercare.START_EVENT,
        "level": "start",
        "selected": selected or {},
    }
    out = await work_task_cards.handle(
        db_session, SimpleNamespace(public_base_url=BASE), bot, inbound, action
    )
    await db_session.commit()
    shown = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{inbound.id}:card_update")
    )
    return out, str(shown.payload["card"]) if shown else ""


async def test_passing_the_review_starts_what_was_handed_to_agents(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, _items(helper, "补重试测试", "整理文档"), review=alice)
    # 人还没选：只是清单上的两条，没有建任务。
    assert await _planned(db_session, root) == []
    options = service.options_of(root, root.ask)
    # 第一个是默认的主按钮。
    assert options[0] == AGAIN
    assert options[1:] == [
        {"key": "pass_only", "label": "通过，后续先不做"},
        {"key": "reject", "label": "退回"},
    ]
    (card,) = await _progress_items(db_session, root)
    shown = "\n".join(_blocks(card))
    assert "**AI 接着做哪几件**" in shown and "补重试测试" in str(card.payload["card"])
    assert "要合并、上线的，到时另发卡" in shown
    seen = (await view.detail(db_session, root, alice))["ask"]["follow"]
    assert [x["text"] for x in seen] == ["补重试测试", "整理文档"]

    await _answer(db_session, root, alice, "pass")
    assert root.status == "done"
    first, second = await _planned(db_session, root)
    for task in (first, second):
        assert task.claimed_at is not None and task.principal_user_id == alice.id
        assert len(await _queued(db_session, task)) == 1
        assert "叫你开工不算同意合并、发布" in task.brief
    said = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "follow_started"
        )
    )
    assert said.human_text == f"alice：后续一起开工：{first.code}、{second.code}"
    # 开工不等于同意合并、上线：交付记录没有动。
    assert not delivery.accepted(root)
    assert await aftercare.offered(db_session, root) == []


async def test_started_work_runs_as_the_person_who_clicked(db_session):
    """代表人是 alice，验收的是 bob：点的是 bob，就以 bob 的身份做。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"), review=bob)
    await _answer(db_session, root, bob, "pass")
    (task,) = await _planned(db_session, root)
    assert task.principal_user_id == bob.id and task.claimed_at is not None


async def test_passing_only_leaves_the_rest_alone(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"), review=alice)
    await _answer(db_session, root, alice, "pass_only")
    assert root.status == "done" and await _planned(db_session, root) == []
    # 他说了先不做：结果卡上不再问一遍，任务页上还能改主意。
    (later,) = (await view.detail(db_session, root, alice))["overview"]["follow"]
    assert later["choice"] == "later"
    assert "按选的办" not in str((await _progress_items(db_session, root))[-1].payload["card"])
    passed = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "review_pass"
        )
    )
    assert passed.human_text == "alice：通过，后续先不做"


async def test_a_review_without_follow_ups_and_old_cards_stay_as_they_were(db_session):
    """没有安排、或以前就在等的验收卡（没列后续）：还是「通过 / 退回」，点通过不带着谁开工。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, [], review=alice)
    assert root.ask["options"] == service.REVIEW_OPTIONS
    # 以前安排的：没有 follow 记号，卡上也没列。
    await aftercare.route(
        db_session, root, _items(helper, "补测试"), bot=lead, result="x", base_url=BASE
    )
    root.ask = service.ask_review(root, alice.id, "已上线")
    made = await db_session.scalar(select(WorkTaskEvent).where(WorkTaskEvent.kind == "aftercare"))
    made.agent_detail = {k: v for k, v in made.agent_detail.items() if k != "follow"}
    await db_session.commit()
    await _answer(db_session, root, alice, "pass")
    assert root.status == "done" and await _planned(db_session, root) == []
    assert await aftercare.offered(db_session, root) == []
    assert "按选的办" not in str((await _progress_items(db_session, root))[-1].payload["card"])


async def test_what_cannot_start_is_said_and_can_be_retried(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = False
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"), review=alice)
    await _answer(db_session, root, alice, "pass")
    (task,) = await _planned(db_session, root)
    assert root.status == "done" and task.claimed_at is None
    said = await db_session.scalar(
        select(WorkTaskEvent).where(WorkTaskEvent.kind == "follow_started")
    )
    assert f"没开成：{task.code}" in said.human_text and "已停用" in said.human_text
    # 还没开工的留在结果卡上，能再点一次。
    assert "按选的办（1 件）" in str((await _progress_items(db_session, root))[-1].payload["card"])


async def test_group_result_card_starts_everything_with_one_click(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await _deliver(db_session, root, lead, _items(helper, "补重试测试", "整理文档"))
    (card,) = await _progress_items(db_session, root)
    assert "按选的办（2 件）" in str(card.payload["card"])
    await _mark_sent(db_session, card, "om_card")
    # 管不了这件事的人点了不算。
    assert bob.id not in (root.principal_user_id, root.requester_user_id)
    assert (await _click(db_session, lead, root, user="bob", chat=GROUP))[0] == "not_allowed"
    assert (await _click(db_session, lead, root, user="alice", chat=GROUP))[0] == "started"
    for task in await _planned(db_session, root):
        assert task.claimed_at is not None and task.principal_user_id == alice.id
        assert len(await _queued(db_session, task)) == 1
    latest = (await _progress_items(db_session, root))[-1]
    assert "按选的办" not in str(latest.payload["card"])
    again = await _click(db_session, lead, root, user="alice", chat=GROUP, seq=1)
    assert again[0] == "expired"


async def test_private_result_card_starts_everything_with_one_click(db_session):
    lead, helper, alice, root = await _setup(db_session, source="web")
    helper.enabled = True
    root.platform = root.chat_id = None
    await db_session.commit()
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"))
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.target["user_id"].astext == "ou_alice")
    )
    card = sent.payload["card"]
    # 网关按任务编号核对这张卡是我们发的。
    assert card["task_id"] == cards.card_task_id(root)
    assert "按选的办（1 件）" in str(card) and "补重试测试" in str(card)
    out, shown = await _click(db_session, lead, root, user="alice", chat="oc_dm")
    (task,) = await _planned(db_session, root)
    assert out == "started" and f"后续一起开工：{task.code}" in shown and "按选的办" not in shown
    await db_session.refresh(task)
    assert task.claimed_at is not None


async def test_changing_the_reviewer_keeps_what_follows(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"), review=alice)
    await service.update(db_session, root, alice, fields={"reviewer_user_id": bob.id})
    assert root.ask["to_user_id"] == str(bob.id)
    assert service.options_of(root, root.ask)[0] == AGAIN
    assert len(root.ask["follow"]) == 1


async def test_each_item_is_done_dropped_or_put_off(db_session):
    """逐条选：做的开工，不做的不留任务，以后再说的任务页上还能选、不再问。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, _items(helper, "补测试", "整理文档", "换图标"))
    keys = await _left(db_session, root)
    selected = {
        f"follow_{root.id}_{keys['整理文档']}": ["skip"],
        f"follow_{root.id}_{keys['换图标']}": ["later"],
        "follow_999_other": ["skip"],
    }
    out = await _click(db_session, lead, root, user="alice", chat=GROUP, selected=selected)
    assert out[0] == "started"
    (task,) = await _planned(db_session, root)
    assert task.title == "补测试" and task.claimed_at is not None
    assert list(await _left(db_session, root)) == ["换图标"]
    assert await aftercare.offered(db_session, root) == []
    lines = aftercare.lines(await aftercare.view(db_session, root), BASE)
    assert "整理文档（不做）" in lines[1] and "换图标（以后再说）" in lines[2]
    said = await db_session.scalar(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.kind == "follow_started")
    )
    assert "不做：整理文档" in said and "以后再说：换图标" in said
    # 之后在任务页上改主意。
    assert await aftercare.start_all(db_session, root, alice)
    assert [t.title for t in await _planned(db_session, root)] == ["补测试", "换图标"]


async def test_picks_on_the_review_card_come_back_with_the_pass(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, _items(helper, "补测试", "整理文档"), review=alice)
    keys = await _left(db_session, root)
    (card,) = await _progress_items(db_session, root)
    form = str(card.payload["card"])
    assert all(f"follow_{root.id}_{key}" in form for key in keys.values())
    await _answer(db_session, root, alice, "pass", picks={keys["整理文档"]: "skip"})
    assert [t.title for t in await _planned(db_session, root)] == ["补测试"]


async def test_a_read_only_check_starts_by_itself_but_only_one_level(db_session):
    """只查不改的不用人点；它自己又安排的只读核对进清单，不会一件接一件往下开。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    (item,) = _items(helper, "核对上线后的退款单")
    await _deliver(db_session, root, lead, [{**item, "readonly": True}])
    (task,) = await _planned(db_session, root)
    assert task.claimed_at is not None and task.principal_user_id == alice.id
    (turn,) = await _queued(db_session, task)
    assert turn.payload["work_silent"] and "只核对" in task.brief
    assert await aftercare.unstarted(db_session, root) == []
    # 平台拦下它写业务系统。
    assert await work_writes.why_not(db_session, turn, alice.id) == work_writes.READ_ONLY
    assert not await work_writes.may_confirm(db_session, turn, alice.id, {})

    task.status, task.closed_at = "done", utcnow()
    (again,) = _items(helper, "再核对一次")
    await aftercare.route(
        db_session, task, [{**again, "readonly": True}], bot=helper, result="x", base_url=BASE
    )
    assert list(await _left(db_session, task)) == ["再核对一次"]


async def test_a_read_only_check_that_cannot_start_asks_a_person(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = False
    (item,) = _items(helper, "核对退款单")
    await _deliver(db_session, root, lead, [{**item, "readonly": True}])
    (task,) = await _planned(db_session, root)
    assert task.claimed_at is None and task.due_at is not None
    assert service.needs_drive(task)
    failed = select(WorkTaskEvent.human_text).where(WorkTaskEvent.kind == "start_failed")
    assert "没能自动开工" in await db_session.scalar(failed)


async def test_work_with_a_time_starts_at_that_time(db_session):
    """要改东西的先由人选做，到约好的时间才开工，以选的人的身份；到点之前不催、不算等他叫开工。"""
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    at = utcnow() + timedelta(days=3)
    (item,) = _items(helper, "关掉旧开关")
    await _deliver(db_session, root, lead, [{**item, "start_at": at.isoformat()}])
    assert await aftercare.start_all(db_session, root, bob)
    await db_session.commit()
    (task,) = await _planned(db_session, root)
    assert task.claimed_at is None and service.scheduled_at(task) == at
    assert "自动开工" in service.current_line(task, {str(helper.id): helper.name})
    assert [h for h in (await whose.held(db_session))[0] if h.row.id == task.id] == []
    assert await aftercare.unstarted(db_session, root) == []
    assert await aftercare.tick(db_session, at - timedelta(minutes=1), BASE) == 0
    assert await aftercare.tick(db_session, at + timedelta(minutes=1), BASE) == 1
    (task,) = await _planned(db_session, root)
    assert task.claimed_at is not None and task.principal_user_id == bob.id
    assert len(await _queued(db_session, task)) == 1
    assert await aftercare.tick(db_session, at + timedelta(minutes=2), BASE) == 0


async def test_a_condition_is_looked_at_again_until_it_is_met(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    at = utcnow() + timedelta(days=3)
    (item,) = _items(helper, "核对分期客户的退款")
    plan = {"readonly": True, "start_at": at.isoformat(), "when": "分期客户满 100 单"}
    await _deliver(db_session, root, lead, [{**item, **plan}])
    (task,) = await _planned(db_session, root)
    assert "满 100 单" in task.brief and task.claimed_at is None
    assert await aftercare.tick(db_session, at + timedelta(minutes=1), BASE) == 1

    async def wait(when) -> dict[str, Any]:
        return await agent_tools.invoke(
            db_session,
            task,
            helper,
            "wait_for",
            {"wake_at": when.isoformat()},
            chat_task_id=turn.id,
            base_url=BASE,
        )

    (task,) = await _planned(db_session, root)
    task.status, task.waiting_on = "in_progress", None
    (turn,) = await _queued(db_session, task)
    turn.status = "running"
    early = await wait(utcnow() + timedelta(hours=1))
    assert "12 小时以后" in early["message"]
    again = utcnow() + timedelta(days=1)
    assert (await wait(again)).get("ok")
    await db_session.commit()
    assert await aftercare.tick(db_session, again - timedelta(minutes=1), BASE) == 0
    assert await aftercare.tick(db_session, again + timedelta(minutes=1), BASE) == 1
    assert "满 100 单" in (await _queued(db_session, task))[-1].payload["work_note"]
    (task,) = await _planned(db_session, root)
    task.status, task.waiting_on = "in_progress", None
    task.delivery = {**task.delivery, "follow": {**task.delivery["follow"], "looks": 10}}
    assert "直接交付" in (await wait(utcnow() + timedelta(days=1)))["message"]


async def test_a_list_nobody_looks_at_is_put_away_after_a_week(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    await _deliver(db_session, root, lead, _items(helper, "补测试"))
    root.closed_at = utcnow()
    await db_session.commit()
    assert await aftercare.tick(db_session, utcnow() + timedelta(days=6), BASE) == 0
    assert await aftercare.tick(db_session, utcnow() + timedelta(days=8), BASE) == 1
    await db_session.refresh(root)
    assert await aftercare.unstarted(db_session, root) == []
    assert "按选的办" not in str((await _progress_items(db_session, root))[-1].payload["card"])
    assert await aftercare.tick(db_session, utcnow() + timedelta(days=8), BASE) == 0


async def test_questions_for_one_person_become_one_task(db_session):
    lead, helper, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    items = [
        {"kind": "decide", "to_id": str(who.id), "to_name": who.display_name, "text": text}
        for who, text in ((alice, "退货口径"), (bob, "换货口径"), (alice, "赠品口径"))
    ]
    await _deliver(db_session, root, lead, items)
    hers, his = await _planned(db_session, root)
    assert hers.title == "定：退货口径 等 2 件" and his.title == "定：换货口径"
    assert "1. 退货口径" in hers.brief and "2. 赠品口径" in hers.brief and "items" in hers.brief
    codes = [x["code"] for x in await aftercare.routed(db_session, root)]
    assert codes == [hers.code, his.code, hers.code]
