"""任务的私聊、消息流提醒和进展卡：同一件事重复处理、两个进程同时处理都只有一份，换了事、换了内容的
照样各有一份。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from coreman.core.bus import outbox
from coreman.core.db.models import OutboxItem, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import handover, nudges, progress
from tests.integration.lockstep import at_once
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_nudges import _progress_card_sent
from tests.integration.test_work_task_progress import _mark_sent, _progress_items, _setup


async def _count(db_session, prefix: str) -> int:
    return int(
        await db_session.scalar(
            select(func.count()).where(OutboxItem.dedupe_key.like(f"{prefix}%"))
        )
    )


async def _held_by_a_person(db_session) -> tuple[WorkTask, list[WorkTask]]:
    """整件事已经由人负责，下面两件都做完了。"""
    _, helper, alice, root = await _setup(db_session)
    root.assignee_bot_id, root.assignee_user_id = None, alice.id
    below = [
        WorkTask(
            title=title,
            status="done",
            source="agent",
            parent_id=root.id,
            root_id=root.id,
            requester_name="调度员",
            assignee_bot_id=helper.id,
            summary=f"{title}好了",
            closed_at=utcnow(),
        )
        for title in ("接口", "页面")
    ]
    db_session.add_all(below)
    await db_session.commit()
    return root, below


async def test_the_person_in_charge_hears_each_result_once(db_session):
    root, (api, page) = await _held_by_a_person(db_session)
    api.closed_at = page.closed_at  # 同一刻做完的也各说各的
    for child in (api, api, page):
        await handover.tell_holder(db_session, root, child, BASE)
        child.updated_at = child.updated_at + timedelta(minutes=1)  # 别处又动过它，不算新的结果
        await db_session.flush()
    assert await _count(db_session, f"work-task:{root.id}:child:") == 2
    # 重开后又做完一次，是新的结果。
    page.closed_at = page.closed_at + timedelta(hours=1)
    for _ in range(2):
        await handover.tell_holder(db_session, root, page, BASE)
    assert await _count(db_session, f"work-task:{root.id}:child:") == 3


async def test_the_person_in_charge_hears_each_piece_of_news_once(db_session):
    root, (api, _) = await _held_by_a_person(db_session)
    api.requester_bot_id = root.dispatcher_bot_id
    api.assignee_user_id, api.assignee_bot_id = root.assignee_user_id, None
    await db_session.flush()
    for row, key in ((root, "a"), (root, "a"), (root, "b"), (api, "a")):
        await handover.tell_news(db_session, row, "检查没过", key, BASE)
    texts = list(
        await db_session.scalars(select(OutboxItem).where(OutboxItem.dedupe_key.like("%:news:%")))
    )
    assert len(texts) == 3


async def test_two_schedulers_remove_a_left_over_card_once(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """没人处理的「待确认」：两个调度器同时看到，每张只删一次。"""
    _, _, _, _, _, _, _, row = await _group(db_session, monkeypatch)
    now, ids = utcnow(), []
    for n in (1, 2):
        item = await outbox.add(
            db_session,
            bot_id=row.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"confirm-card-{n}",
            target={"chat_id": "oc_private"},
            payload={"card": {}, "_feed": {"biz": f"biz-{n}", "user": "ou_alice"}},
        )
        item.status, item.created_at = "sent", now - timedelta(hours=25)
        ids.append(item.id)
    await db_session.commit()

    async def sweep() -> None:
        async with make_session_factory(db_engine)() as session:
            await nudges.pending_tick(session, now)
            await session.commit()

    await at_once(db_engine, select(OutboxItem.id).where(OutboxItem.id == ids[0]), sweep(), sweep())
    gone = await db_session.scalars(
        select(OutboxItem.payload["_feed_delete"]["biz"].astext)
        .where(OutboxItem.payload.has_key("_feed_delete"))
        .order_by(OutboxItem.id)
    )
    assert sorted(gone) == ["biz-1", "biz-2"]


async def test_each_thing_waiting_for_him_is_shown_once(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    _, _, _, bob, _, _, _, row = await _group(db_session, monkeypatch)
    second = WorkTask(
        title="另一件",
        status="waiting",
        source="dispatch",
        platform="feishu",
        chat_id=row.chat_id,
        requester_user_id=row.requester_user_id,
        requester_name="alice",
        principal_user_id=row.principal_user_id,
        assignee_bot_id=row.assignee_bot_id,
        dispatcher_bot_id=row.dispatcher_bot_id,
        tracked=True,
    )
    db_session.add(second)
    await db_session.flush()
    second.root_id = second.id
    waiting = {"kind": "human", "user_id": str(bob.id), "human_text": "等补充：价目表"}
    for root in (row, second):
        root.status, root.ask, root.waiting_on = "waiting", None, dict(waiting)
        await _progress_card_sent(db_session, root)
    now = utcnow()
    assert await nudges.pending_tick(db_session, now) == 2
    assert await nudges.pending_tick(db_session, now + timedelta(minutes=5)) == 0
    # 等的事变了：再提醒一次。
    row.waiting_on = {**waiting, "human_text": "等补充：合同"}
    await db_session.flush()
    assert await nudges.pending_tick(db_session, now + timedelta(minutes=10)) == 1
    assert await nudges.pending_tick(db_session, now + timedelta(minutes=15)) == 0


# ---- 进展卡 ----


def _refreshes(db_engine, root_id: int, *, forward: bool = False):
    async def once() -> None:
        async with make_session_factory(db_engine)() as session:
            root = await session.get(WorkTask, root_id)
            await progress.refresh(session, root, base_url=BASE, forward=forward)
            await session.commit()

    return once


async def test_changes_seen_twice_at_once_show_on_one_card(db_engine, db_session):
    """两个进程同时画同一件事：第一张、挪到最新位置的、原地更新的都只有一份；之后又有变化的照样有。"""
    lead, helper, _, root = await _setup(db_session)
    root.status = "waiting"
    root.waiting_on = {"kind": "human", "human_text": "等补充：价目表"}
    child = {
        "source": "agent",
        "parent_id": root.id,
        "root_id": root.id,
        "requester_name": "调度员",
    }
    db_session.add(WorkTask(title="接口", status="in_progress", assignee_bot_id=helper.id, **child))
    await db_session.commit()
    # 发第一张时要引用调度员那一行：占住它，两边都已看过「还没有卡」才停下来。
    this_bot = select(type(lead).id).where(type(lead).id == lead.id)
    draw, move = _refreshes(db_engine, root.id), _refreshes(db_engine, root.id, forward=True)
    await at_once(db_engine, this_bot, draw(), draw())
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_1")
    await db_session.commit()

    for n in (2, 3):
        latest = select(OutboxItem.id).where(OutboxItem.id == card.id)
        await at_once(db_engine, latest, move(), move())
        items = await _progress_items(db_session, root)
        assert [item.kind for item in items] == ["send"] * n
        card = items[-1]
        await _mark_sent(db_session, card, f"om_{n}")
        await db_session.commit()

    # 改了又改回去，也是新的变化。
    for n, title in enumerate(("订单对接", "仓储对接", "订单对接"), start=1):
        root.title = title
        await db_session.commit()
        await at_once(
            db_engine, select(OutboxItem.id).where(OutboxItem.id == card.id), draw(), draw()
        )
        updates = (await _progress_items(db_session, root))[3:]
        assert [item.kind for item in updates] == ["card_update"] * n
        assert title in str(updates[-1].payload["card"])


@pytest.mark.parametrize("why", ["上一张没发出去", "刚停下来等人"])
async def test_a_change_that_needs_a_new_card_makes_one(db_engine, db_session, why: str):
    """上一张没发出去、又有事要人处理了：另发一张。两个进程同时看到也只发一张。"""
    lead, helper, _, root = await _setup(db_session)
    child = WorkTask(
        title="接口",
        status="in_progress",
        source="agent",
        parent_id=root.id,
        root_id=root.id,
        requester_name="调度员",
        assignee_bot_id=helper.id,
    )
    db_session.add(child)
    await db_session.commit()
    draw = _refreshes(db_engine, root.id)
    await draw()
    (card,) = await _progress_items(db_session, root)
    if why == "上一张没发出去":
        card.status, child.status, child.closed_at = "failed", "done", utcnow()
    else:
        await _mark_sent(db_session, card, "om_1")
        root.status = "waiting"
        root.waiting_on = {"kind": "human", "human_text": "等补充：价目表"}
    await db_session.commit()
    latest = select(OutboxItem.id).where(OutboxItem.id == card.id)
    await at_once(db_engine, latest, draw(), draw())
    _, again = await _progress_items(db_session, root)
    assert (again.kind, again.status) == ("send", "pending")
    assert ("1/1" if card.status == "failed" else "价目表") in str(again.payload["card"])
