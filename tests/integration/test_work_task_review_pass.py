"""AI 员工交付的事请人验收：3 天没人回自动通过，前一天提醒；只算收尾，不算验收、同意合并或上线。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import (
    cards,
    delivery,
    flow,
    merge_review,
    review_pass,
    service,
)
from tests.integration.test_work_task_progress import (
    BASE,
    GROUP,
    _blocks,
    _mark_sent,
    _person,
    _progress_items,
    _setup,
)

PR = "https://github.com/o/web/pull/7"
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """PR 的状态：open、merged、closed，没写的读不到。"""
    states: dict[str, Any] = {}

    async def read(url, *, http=None):
        if (state := states.get(url)) is None:
            return None
        merged = state == "merged"
        return merge_review.PullRequest(
            "t", "a" * 40, "open" if state == "open" else "closed", merged, base="main"
        )

    monkeypatch.setattr(merge_review, "read", read)
    return states


async def _review(db_session, result: str = "已改好", **fields: Any):
    """调度员交付了一件事，alice 在群里验收。"""
    lead, helper, alice, root = await _setup(db_session)
    for key, value in fields.items():
        setattr(root, key, value)
    root.reviewer_user_id = alice.id
    service.to_review(root, result)
    await flow.settle(
        db_session,
        root,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    return lead, alice, root


async def _tick(db_session, now: datetime) -> int:
    changed = await review_pass.tick(db_session, now, BASE)
    await db_session.commit()
    return changed


async def _events(db_session, row, kind: str) -> list[str]:
    return list(
        await db_session.scalars(
            select(WorkTaskEvent.human_text)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == kind)
            .order_by(WorkTaskEvent.id)
        )
    )


async def _reminders(db_session) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like("%:auto_pass_soon%"))
            .order_by(OutboxItem.id)
        )
    )


async def test_card_says_the_day_then_reminds_once_then_passes(db_session):
    lead, alice, root = await _review(db_session)
    (card,) = await _progress_items(db_session, root)
    assert any("还没人验收就自动通过" in text for text in _blocks(card))
    await _mark_sent(db_session, card, "om_card")
    start = datetime.fromisoformat(root.ask[service.PASS_AT]) - service.AUTO_PASS_AFTER

    assert await _tick(db_session, start + DAY) == 0
    # 前一天提醒一次，回复在进展卡下面、@ 验收人。
    for _ in range(2):
        await _tick(db_session, start + 2 * DAY + timedelta(minutes=1))
    [told] = await _reminders(db_session)
    assert told.target == {"chat_id": GROUP, "message_id": "om_card"}
    assert told.payload["_mention_user_id"] == "ou_alice"
    assert "还在等你验收" in told.payload["markdown"] and "自动通过" in told.payload["markdown"]
    assert root.status == "review"

    assert await _tick(db_session, start + 3 * DAY + timedelta(minutes=2)) == 1
    assert root.status == "done" and root.ask is None and root.closed_at is not None
    [text] = await _events(db_session, root, "review_auto_pass")
    assert text.startswith("验收 3 天没人回，自动通过") and "不算同意合并、上线" in text


async def test_private_review_is_reminded_and_its_card_follows(db_session):
    """验收人不在群里：卡片在私聊，提醒也发私聊。"""
    lead, _, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    root.reviewer_user_id = bob.id
    service.to_review(root, f"已改好 {PR}")
    await cards.sync(
        db_session,
        root,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    sent = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.target["user_id"].astext == "ou_bob")
    )
    assert "还没人验收就自动通过" in str(sent.payload["card"])
    await _mark_sent(db_session, sent, "om_dm")
    await _tick(db_session, datetime.fromisoformat(root.ask[service.PASS_AT]) - DAY / 2)
    [told] = await _reminders(db_session)
    assert told.target == {"user_id": "ou_bob"}
    # PR 读不到当没合并：原来那张卡改成写明为什么先不自动通过。
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert update.target["message_id"] == "om_dm"
    assert "先不自动通过：PR &#35;7 还没合并或关闭" in str(update.payload["card"])


async def test_auto_pass_is_not_acceptance_nor_approval(db_session):
    """自动通过只是收尾：交付记录一个字没动，合并前仍要需求方验收，没有谁点过同意。"""
    history = [{"stage": "pr_open", "at": "2026-01-01T00:00:00+00:00", "url": PR}]
    lead, alice, root = await _review(db_session)
    bob = await _person(db_session, "bob")
    root.goal_kind = "development"
    root.status, root.ask = "in_progress", None
    root.delivery = {"stage": "pr_open", "pr_url": PR, "history": history}
    step = WorkTask(
        title="改页面",
        status="in_progress",
        parent_id=root.id,
        root_id=root.id,
        requester_bot_id=lead.id,
        principal_user_id=alice.id,
        reviewer_user_id=alice.id,
        assignee_bot_id=lead.id,
        brief="改页面",
    )
    db_session.add(step)
    await db_session.flush()
    service.to_review(step, "页面改好了")
    await db_session.commit()
    before = dict(root.delivery)
    at = datetime.fromisoformat(step.ask[service.PASS_AT])
    await _tick(db_session, at - DAY)
    await _tick(db_session, at + timedelta(minutes=1))
    assert step.status == "done"
    assert root.delivery == before and not delivery.accepted(root)
    assert delivery.needs_acceptance(root, PR, "a" * 40)
    assert "验收" in delivery.acceptance_gap(root, bob.id, PR, "a" * 40)
    assert await delivery.approver(db_session, root, str(alice.id)) is None
    kinds = set(await db_session.scalars(select(WorkTaskEvent.kind)))
    assert not kinds & {"answer", "approved", "ship", "review_pass"}
    # 交回上级时写明没人验收过。
    assert "没人验收，到期自动通过" in await flow._child_result(db_session, step)


@pytest.mark.parametrize("state", ["open", None])
async def test_open_or_unreadable_pr_holds_it_back(db_session, github, state):
    github[PR] = state
    lead, alice, root = await _review(db_session, f"改好了 {PR}")
    await _mark_sent(db_session, (await _progress_items(db_session, root))[0], "om_card")
    at = datetime.fromisoformat(root.ask[service.PASS_AT])
    await _tick(db_session, at - DAY)
    await _tick(db_session, at + timedelta(minutes=1))
    assert root.status == "review" and root.ask["held"] == "PR #7 还没合并或关闭"
    # 原因只记一次，隔一天再看。
    await _tick(db_session, at + DAY + timedelta(minutes=2))
    assert await _events(db_session, root, "review_held") == ["先不自动通过：PR #7 还没合并或关闭"]
    assert len(await _reminders(db_session)) == 1
    # 不拦了：上次告诉他的是「先不自动通过」，重新说一次哪天通过、再留一天。
    github[PR] = "merged"
    now = at + 2 * DAY + timedelta(minutes=5)
    await _tick(db_session, now)
    assert root.status == "review" and not root.ask["held"]
    assert datetime.fromisoformat(root.ask[service.PASS_AT]) == now + DAY
    said = (await _reminders(db_session))[1:]
    assert len(said) == 1 and "还没人验收就自动通过" in said[0].payload["markdown"]
    await _tick(db_session, now + DAY)
    assert root.status == "done"


async def test_recorded_open_pr_holds_it_back(db_session, github):
    entry = {"stage": "pr_open", "at": "2026-01-01T00:00:00+00:00", "url": PR}
    lead, alice, root = await _review(db_session, delivery={"history": [entry]})
    github[PR] = "open"
    assert await review_pass.blocked(db_session, root) == "PR #7 还没合并或关闭"
    github[PR] = "closed"
    assert await review_pass.blocked(db_session, root) == ""


async def test_unanswered_question_and_unverified_problem_hold_it_back(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, alice, root = await _review(db_session)
    question = WorkTask(
        title="问 alice",
        status="todo",
        parent_id=root.id,
        root_id=root.id,
        requester_bot_id=lead.id,
        assignee_user_id=alice.id,
        brief="[问题]\n口径按哪个",
        ask=service.make_ask(
            kind="question",
            to_user_id=alice.id,
            question="口径按哪个？",
            options=[{"key": "a", "label": "新"}],
        ),
    )
    db_session.add(question)
    await db_session.commit()
    assert "还没人答" in await review_pass.blocked(db_session, root)
    # 先定下、只是给他看的不算。
    question.ask = {**question.ask, "notice": True}
    await db_session.commit()
    assert await review_pass.blocked(db_session, root) == ""

    async def wrong(session, top, url):
        return "验收时说有问题、还没有复验通过的：alice 写的「按钮点不动」。改好了再发一张"

    monkeypatch.setattr(delivery, "disputed", wrong)
    assert "按钮点不动" in await review_pass.blocked(db_session, root)


@pytest.mark.parametrize("option", ["reject", "other"])
async def test_sent_back_once_waits_for_the_reviewer_to_look_again(db_session, option):
    lead, alice, root = await _review(db_session)
    await service.answer(
        db_session, root, alice, ask_id=root.ask["id"], option="reject", text="配色不对"
    )
    if option == "other":
        event = await db_session.scalar(
            select(WorkTaskEvent).where(WorkTaskEvent.kind == "review_reject")
        )
        event.kind = "review_other"
    service.to_review(root, "配色改了")
    await db_session.commit()
    assert "还没复验" in await review_pass.blocked(db_session, root)


async def test_paused_goal_is_left_alone(db_session):
    lead, alice, root = await _review(db_session)
    root.status, root.waiting_on = "waiting", {"kind": "paused"}
    step = WorkTask(
        title="改页面", status="todo", parent_id=root.id, root_id=root.id, assignee_bot_id=lead.id
    )
    db_session.add(step)
    await db_session.flush()
    assert await review_pass.blocked(db_session, step) == "整件事暂停着"


async def test_paused_goal_is_not_nagged_about(db_session):
    lead, alice, root = await _review(db_session)
    step = WorkTask(
        title="改页面",
        brief="改页面",
        status="in_progress",
        parent_id=root.id,
        root_id=root.id,
        requester_bot_id=lead.id,
        principal_user_id=alice.id,
        reviewer_user_id=alice.id,
        assignee_bot_id=lead.id,
    )
    db_session.add(step)
    await db_session.flush()
    service.to_review(step, "页面改好了")
    root.status, root.ask, root.waiting_on = "waiting", None, {"kind": "paused"}
    await db_session.commit()
    at = datetime.fromisoformat(step.ask[service.PASS_AT])
    await _tick(db_session, at - DAY)
    await _tick(db_session, at + timedelta(minutes=1))
    assert (
        step.status == "review" and await _events(db_session, step, "review_auto_pass_soon") == []
    )
    # 继续以后照样先提醒、留一天。
    root.waiting_on = {"kind": "children", "codes": []}
    await db_session.commit()
    now = at + DAY + timedelta(minutes=2)
    await _tick(db_session, now)
    assert (
        step.status == "review"
        and len(await _events(db_session, step, "review_auto_pass_soon")) == 1
    )
    await _tick(db_session, now + DAY)
    assert step.status == "done"


async def test_shipping_below_is_not_cut_off(db_session):
    """下面平台还在合并、发布：自动通过会把它一并取消，先不通过。"""
    lead, alice, root = await _review(db_session)
    step = WorkTask(
        title="问：发吗",
        brief="[问题]\n发吗",
        status="waiting",
        waiting_on={"kind": "ship", "steps": [], "memo": {}},
        parent_id=root.id,
        root_id=root.id,
        assignee_user_id=alice.id,
    )
    db_session.add(step)
    await db_session.commit()
    assert "平台还在" in await review_pass.blocked(db_session, root)


async def test_one_row_is_not_locked_while_reading_for_the_next(db_session, monkeypatch):
    """读 GitHub 可能很慢：看下一件之前，前一件已经写好、不锁着，验收人点得动。"""
    lead, alice, root = await _review(db_session)
    other = WorkTask(
        title="改页面",
        brief="b",
        status="in_progress",
        requester_bot_id=lead.id,
        principal_user_id=alice.id,
        reviewer_user_id=alice.id,
        assignee_bot_id=lead.id,
    )
    db_session.add(other)
    await db_session.flush()
    service.to_review(other, "好了")
    await db_session.commit()
    open_changes = []

    async def blocked(session, row):
        open_changes.append(session.in_transaction() and bool(session.info.get("wrote")))
        session.info["wrote"] = True
        return ""

    commit = type(db_session).commit

    async def committed(self):
        self.info["wrote"] = False
        await commit(self)

    monkeypatch.setattr(review_pass, "blocked", blocked)
    monkeypatch.setattr(type(db_session), "commit", committed)
    await _tick(db_session, datetime.fromisoformat(root.ask[service.PASS_AT]) - DAY / 2)
    assert open_changes == [False, False]


async def test_what_a_person_delivered_never_passes_itself(db_session):
    lead, alice, root = await _review(db_session)
    bob = await _person(db_session, "bob")
    row = await service.create(
        db_session,
        alice,
        title="整理名单",
        assignee=service.Assignee("human", bob.id),
        review_required=True,
    )
    await service.answer(db_session, row, bob, ask_id=row.ask["id"], option=service.DONE)
    root.status, root.ask = "done", None
    await db_session.commit()
    assert row.status == "review" and service.PASS_AT not in row.ask
    assert "自动通过" not in str(cards.ask_card(row, row.ask, BASE))
    for days in (0, 3, 30):
        assert await _tick(db_session, datetime.now(UTC) + days * DAY) == 0
    assert row.status == "review" and service.PASS_AT not in row.ask


@pytest.mark.parametrize("dated", [False, True])
async def test_reviews_from_before_count_from_now(db_session, dated: bool):
    """新版上线前就在等的（人要求验收的没有日期，写明请谁验收的有）：从平台第一次看到起算 3 天。"""
    lead, alice, root = await _review(db_session)
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    now = datetime.now(UTC)
    old = {k: v for k, v in root.ask.items() if k not in (service.PASS_AT, "reminded")}
    root.ask = {**old, **({"auto_pass_at": (now - DAY).isoformat()} if dated else {})}
    await db_session.commit()
    assert await _tick(db_session, now) == 0
    assert root.status == "review"
    assert datetime.fromisoformat(root.ask[service.PASS_AT]) == now + service.AUTO_PASS_AFTER
    assert "auto_pass_at" not in root.ask  # 退回旧版也不会按旧日期直接通过
    await _tick(db_session, now + 2 * DAY + timedelta(minutes=1))
    assert root.status == "review" and len(await _reminders(db_session)) == 1
    await _tick(db_session, now + 3 * DAY + timedelta(minutes=2))
    assert root.status == "done"


async def test_a_late_reminder_still_leaves_a_day(db_session):
    """平台停了几天：先提醒，再留一天，不会没提醒就通过。"""
    lead, alice, root = await _review(db_session)
    late = datetime.fromisoformat(root.ask[service.PASS_AT]) + 2 * DAY
    await _tick(db_session, late)
    assert root.status == "review"
    assert datetime.fromisoformat(root.ask[service.PASS_AT]) == late + DAY
