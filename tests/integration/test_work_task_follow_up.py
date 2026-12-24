"""交付后安排给 AI 员工的事：列在验收卡上点通过时一起开工，不用验收的点「全部开工」。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import InboundEvent, OutboxItem, Task, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import aftercare, cards, delivery, execute, flow, service, view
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

AGAIN = {"key": "pass", "label": "通过，后续一起开工"}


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


async def _answer(db_session, row, person, option: str, text: str = "") -> None:
    before_ask, before = row.ask, row.status
    await execute.answer(
        db_session, row, person, ask_id=row.ask["id"], option=option, text=text, channel="web"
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


async def _click(db_session, bot, row, *, user: str, chat: str, seq: int = 0) -> tuple[str, str]:
    """点交付结果卡上的「全部开工」。返回结果和这次更新成的卡片。"""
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
    first, second = await _planned(db_session, root)
    options = service.options_of(root, root.ask)
    # 第一个是默认的主按钮。
    assert options[0] == AGAIN
    assert options[1:] == [
        {"key": "pass_only", "label": "通过，后续先不做"},
        {"key": "reject", "label": "退回"},
    ]
    (card,) = await _progress_items(db_session, root)
    shown = "\n".join(_blocks(card))
    assert "**通过后 AI 接着做**" in shown and "补重试测试" in shown and first.code in shown
    assert "要合并、上线的，到时另发卡" in shown
    seen = (await view.detail(db_session, root, alice))["ask"]["follow"]
    assert [x["code"] for x in seen] == [first.code, second.code]

    await _answer(db_session, root, alice, "pass")
    assert root.status == "done"
    for task in await _planned(db_session, root):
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
    (task,) = await _planned(db_session, root)
    assert root.status == "done" and task.claimed_at is None and task.status == "todo"
    assert await _queued(db_session, task) == []
    # 他说了先不做：结果卡上不再问一遍。
    assert "全部开工" not in str((await _progress_items(db_session, root))[-1].payload["card"])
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
    (task,) = await _planned(db_session, root)
    assert root.status == "done" and task.claimed_at is None
    assert await aftercare.offered(db_session, root) == []
    assert "全部开工" not in str((await _progress_items(db_session, root))[-1].payload["card"])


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
    assert "[全部开工（1 件）]" in _blocks((await _progress_items(db_session, root))[-1])


async def test_group_result_card_starts_everything_with_one_click(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    await _deliver(db_session, root, lead, _items(helper, "补重试测试", "整理文档"))
    (card,) = await _progress_items(db_session, root)
    assert "[全部开工（2 件）]" in _blocks(card)
    await _mark_sent(db_session, card, "om_card")
    # 管不了这件事的人点了不算。
    assert bob.id not in (root.principal_user_id, root.requester_user_id)
    assert (await _click(db_session, lead, root, user="bob", chat=GROUP))[0] == "not_allowed"
    assert (await _click(db_session, lead, root, user="alice", chat=GROUP))[0] == "started"
    for task in await _planned(db_session, root):
        assert task.claimed_at is not None and task.principal_user_id == alice.id
        assert len(await _queued(db_session, task)) == 1
    latest = (await _progress_items(db_session, root))[-1]
    assert "全部开工" not in str(latest.payload["card"])
    again = await _click(db_session, lead, root, user="alice", chat=GROUP, seq=1)
    assert again[0] == "expired"


async def test_private_result_card_starts_everything_with_one_click(db_session):
    lead, helper, alice, root = await _setup(db_session, source="web")
    helper.enabled = True
    root.platform = root.chat_id = None
    await db_session.commit()
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"))
    (task,) = await _planned(db_session, root)
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.target["user_id"].astext == "ou_alice")
    )
    card = sent.payload["card"]
    # 网关按任务编号核对这张卡是我们发的。
    assert card["task_id"] == cards.card_task_id(root)
    assert "全部开工（1 件）" in str(card) and task.code in str(card)
    out, shown = await _click(db_session, lead, root, user="alice", chat="oc_dm")
    assert out == "started" and f"后续一起开工：{task.code}" in shown and "全部开工" not in shown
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
