"""由人做、由人验收的事：卡上写的和点了之后做的一致；退回旧版时新发的卡不会被误读。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    aftercare,
    cards,
    due,
    handover,
    review_pass,
    service,
    view,
    waiting_digest,
)
from coreman.runtime.gateway_feishu import reply_buttons
from tests.integration.test_work_task_done_card import _handed, _labels, _made_on_the_web
from tests.integration.test_work_task_follow_up import _answer, _deliver, _items, _planned
from tests.integration.test_work_task_progress import BASE, _person, _setup
from tests.integration.test_work_task_waiting_digest import TEN, _age, _cards, _click
from tests.integration.whose_helpers import needs


async def _below(db_session, row: WorkTask, bot, **fields: Any) -> WorkTask:
    child = WorkTask(
        **{
            "title": "改页面",
            "status": "in_progress",
            "source": "agent",
            "parent_id": row.id,
            "root_id": row.id,
            "assignee_bot_id": bot.id,
            "tracked": True,
            **fields,
        }
    )
    db_session.add(child)
    await db_session.commit()
    return child


def _ship(user, **fields: Any) -> dict[str, Any]:
    return {
        "status": "waiting",
        "assignee_bot_id": None,
        "assignee_user_id": user.id,
        "waiting_on": {
            "kind": "ship",
            "state": "queued",
            "user_id": str(user.id),
            "human_text": "正在发布",
            "steps": [{"do": "release", "card": {"env": "prod"}}],
            "memo": {},
            **fields,
        },
    }


async def _mine(db_session, user) -> list[int]:
    return [t.id for t in await needs(db_session, user)]


# ---- 做完、验收 ------------------------------------------------------------------------------


async def test_done_says_what_happens_to_what_is_left(db_session):
    """要别人验收：点「已完成」下面的接着做，通过时才取消；验收卡上写明还有哪几件。"""
    lead, alice, bob, row = await _made_on_the_web(db_session, review_required=True)
    child = await _below(db_session, row, lead)
    row.ask = await service.hand_card(db_session, row, bob.id, "alice")
    assert "继续做" in row.ask["why"] and "验收通过时还没结束的才取消" in row.ask["why"]
    text = str(waiting_digest.card([_item(row)], bob, BASE, utcnow()))
    assert "继续做" in text
    assert view.ask_out(row, {}, bob)["closes"] == []
    await _answer(db_session, row, bob, service.DONE)
    await db_session.refresh(child)
    assert row.status == "review" and child.status == "in_progress"
    assert child.code in service.why_of(row.ask) and "一并取消" in service.why_of(row.ask)
    assert child.code in str(cards.ask_card(row, row.ask, BASE))
    assert "pass" in view.ask_out(row, {}, alice)["closes"]
    # 换人验收，这一句还在。
    await service.update(db_session, row, alice, fields={"reviewer_user_id": bob.id})
    assert child.code in service.why_of(row.ask)
    await _answer(db_session, row, bob, "pass")
    await db_session.refresh(child)
    assert row.status == "done" and child.status == "cancelled"


def _item(row: WorkTask) -> waiting_digest.Item:
    return waiting_digest.Item(row, row, "等你做完", row.title, utcnow(), False, below=True)


@pytest.mark.parametrize("review", [True, False])
async def test_closing_it_while_the_platform_ships_asks_twice(db_session, review: bool):
    """下面有平台正在发布的：第一次点只写明后果，再点一次才算，不会不声不响丢掉。"""
    lead, alice, bob, row = await _made_on_the_web(db_session, review_required=review)
    child = await _below(db_session, row, lead, **_ship(alice))
    who, option = (alice, "pass") if review else (bob, service.DONE)
    if review:
        await _answer(db_session, row, bob, service.DONE)
    before = row.ask["id"]
    await _answer(db_session, row, who, option)
    assert row.status == ("review" if review else "todo") and row.ask["id"] != before
    assert child.code in row.ask["noted"] and "再点一次" in row.ask["noted"]
    await db_session.refresh(child)
    assert child.status == "waiting"
    assert "再点一次" in str(waiting_digest.card([_item(row)], who, BASE, utcnow()))
    await _answer(db_session, row, who, option)
    await db_session.refresh(child)
    assert row.status == "done" and child.status == "cancelled"


async def test_his_own_work_needs_no_second_click(db_session):
    """做的人就是验收的人：点「已完成」就结束，不再给自己发一张验收卡。"""
    lead, alice, bob, row = await _made_on_the_web(
        db_session, review_required=True, reviewer_user_id=None
    )
    row.reviewer_user_id = bob.id
    row.ask = await service.hand_card(db_session, row, bob.id, "alice")
    assert "验收" not in row.ask["why"]
    await _answer(db_session, row, bob, service.DONE, "放进共享表了")
    assert row.status == "done" and row.ask is None
    said = await db_session.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "delivered")
        .limit(1)
    )
    assert "验收人就是他自己" in said


# ---- 输入框和「提问」 --------------------------------------------------------------------------


def _form(card: dict[str, Any]) -> list[Any]:
    return next(e for e in card["body"]["elements"] if e["tag"] == "form")["elements"]


def _buttons(element: Any) -> list[str]:
    if isinstance(element, dict):
        if element.get("tag") == "button":
            return [element["text"]["content"]]
        return [b for value in element.values() for b in _buttons(value)]
    return [b for one in element for b in _buttons(one)] if isinstance(element, list) else []


def _inputs(element: Any) -> list[dict[str, Any]]:
    if isinstance(element, dict):
        if element.get("tag") == "input":
            return [element]
        return [b for value in element.values() for b in _inputs(value)]
    return [b for one in element for b in _inputs(one)] if isinstance(element, list) else []


async def test_the_result_box_has_no_button_of_its_own(db_session):
    """「提问」和别的选项排在一起：输入框旁边只有它时，写了结果的人会点成提问。"""
    lead, alice, bob, row = await _made_on_the_web(db_session)
    form = _form(cards.ask_card(row, row.ask, BASE))
    (alone,) = [e for e in form if _inputs(e)]
    assert alone["tag"] == "input"
    assert "结果说明" in alone["placeholder"]["content"]
    assert "要问的" in alone["placeholder"]["content"]
    names = _buttons(form)
    assert names[0] == "已完成" and "提问" in names


async def test_answering_the_ai_keeps_its_own_button(db_session):
    """AI 员工派给他的照旧：写一句话就是回复它。"""
    *_, child = await _handed(db_session)
    form = _form(cards.ask_card(child, child.ask, BASE))
    assert [_buttons(e) for e in form if _inputs(e)] == [["提交"]]


async def test_he_is_not_asked_to_question_himself(db_session):
    """他自己提的事自己做：没有人可问，不出「提问」；结果照样能写。"""
    lead, alice, bob, row = await _made_on_the_web(db_session)
    await service.ask_own(db_session, row, alice.id)
    card = cards.ask_card(row, row.ask, BASE)
    names = _buttons(card)
    assert "提问" not in names and names[0] == "已完成"
    assert len(_inputs(card)) == 1
    out = view.ask_out(row, {}, alice)
    assert out["other"] is False
    assert view.ask_out(row, {}, bob)["options"]
    # 早先发出去的卡上还有：点了照样收下。
    await _answer(db_session, row, alice, service.OTHER, "先记一笔")
    assert "先记一笔" in row.ask["noted"]


# ---- 换个人点 ----------------------------------------------------------------------------------


async def test_whoever_runs_the_whole_thing_may_change_who_does_a_step(db_session):
    """AI 员工派给同事的事：整件事的发起人不是它的代表人，任务页上列了就要换得成。"""
    lead, _, alice, bob, parent, turn, child = await _handed(db_session)
    carol = await _person(db_session, "carol")
    child.principal_user_id = bob.id
    await db_session.commit()
    assert not service.can_manage(child, alice) and service.can_manage(parent, alice)
    await handover.hand_over(
        db_session,
        parent,
        alice,
        service.Assignee("human", carol.id),
        mode="card",
        card=child.code,
        base_url=BASE,
    )
    await db_session.commit()
    assert child.assignee_user_id == carol.id and child.ask["to_user_id"] == str(carol.id)
    # 别处的转交照旧核对。
    with pytest.raises(service.WorkTaskError):
        await service.assign(db_session, child, alice, service.Assignee("human", alice.id))


# ---- 先放着 ------------------------------------------------------------------------------------


async def _parked(db_session):
    lead, helper, alice, root = await _setup(db_session)
    root.reviewer_user_id = alice.id
    service.to_review(root, "页面改好了")
    await _age(db_session, root, 72)
    await db_session.commit()
    text = str(waiting_digest.card([_review(root)], alice, BASE, utcnow()))
    assert "不再提醒，也不自动通过" in text and "会暂停整件事" not in text
    out, _ = await _click(db_session, lead, None, "alice", root.id)
    assert out == "work_task_parked"
    await db_session.refresh(root)
    return lead, alice, root


def _review(row: WorkTask) -> waiting_digest.Item:
    return waiting_digest.Item(row, row, "等你验收", row.title, utcnow(), False)


async def test_parked_review_is_left_alone(db_session):
    """他说先放着：到了日子不 @ 他、也不自动通过，卡上写明；他随时能点。"""
    lead, alice, root = await _parked(db_session)
    now = datetime.now(UTC)
    for days in (2, 3, 4, 30):
        assert await review_pass.tick(db_session, now + timedelta(days=days), BASE) == 0
    assert root.status == "review"
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(OutboxItem)
            .where(OutboxItem.dedupe_key.like("%:auto_pass_soon%"))
        )
        == 0
    )
    assert "先放着了" in str(cards.ask_card(root, root.ask, BASE))
    assert "先放着了" in view.ask_out(root, {}, alice)["held"]
    await _answer(db_session, root, alice, "pass")
    assert root.status == "done"


async def test_parking_does_not_follow_to_a_new_reviewer(db_session):
    lead, alice, root = await _parked(db_session)
    bob = await _person(db_session, "bob")
    await handover.hand_over(
        db_session, root, alice, service.Assignee("human", bob.id), mode="card", base_url=BASE
    )
    assert "parked" not in root.ask and "自动通过" in review_pass.note(root.ask)


# ---- 安排给 AI 员工的后续 ----------------------------------------------------------------------


async def _reminded(db_session, row: WorkTask) -> int:
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(WorkTaskEvent)
            .where(
                WorkTaskEvent.work_task_id == row.id,
                WorkTaskEvent.kind.in_(("due_soon", "overdue")),
            )
        )
    )


@pytest.mark.parametrize("dated", [False, True])
async def test_what_waits_for_the_pass_is_not_chased_one_by_one(db_session, dated: bool):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    items = _items(helper, "补重试测试")
    if dated:
        items[0]["due_at"] = (utcnow() + timedelta(days=5)).isoformat()
    await _deliver(db_session, root, lead, items, review=alice)
    (task,) = await _planned(db_session, root)
    assert (task.due_at is not None) is dated
    later = utcnow() + timedelta(days=6)
    await due.tick(db_session, later, BASE)
    assert await _reminded(db_session, task) == 0 and task.overdue_notified_at is None
    # 通过、开工以后照常：没写截止的从开工那天起算 3 天。
    await _answer(db_session, root, alice, "pass")
    await db_session.refresh(task)
    assert task.claimed_at is not None and task.due_at is not None
    if not dated:
        assert timedelta(days=2) < task.due_at - utcnow() <= aftercare.DEFAULT_DUE
    await due.tick(db_session, later, BASE)
    assert await _reminded(db_session, task) == 1


async def test_what_he_put_off_is_not_chased(db_session):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    items = _items(helper, "补重试测试")
    items[0]["due_at"] = (utcnow() + timedelta(days=5)).isoformat()
    await _deliver(db_session, root, lead, items, review=alice)
    await _answer(db_session, root, alice, "pass_only")
    (task,) = await _planned(db_session, root)
    for days in (4.5, 6, 7):
        await due.tick(db_session, utcnow() + timedelta(days=days), BASE)
    assert await _reminded(db_session, task) == 0


# ---- 群里的「全部开工」 --------------------------------------------------------------------------


async def test_the_gateway_says_who_may_start_the_rest(db_session, monkeypatch):
    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    carol = await _person(db_session, "carol")
    boss = await _person(db_session, "boss")
    boss.role = "platform_admin"
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"))

    def click(who: str) -> Any:
        return SimpleNamespace(
            kind="card_action",
            card_action={
                "event_key": aftercare.START_EVENT,
                "task_id": cards.card_task_id(root),
                "level": "start",
            },
            sender=SimpleNamespace(platform_user_id=f"ou_{who}"),
        )

    assert carol.id and await reply_buttons._follow_denied(db_session, click("carol"))
    for who in ("alice", "boss"):
        assert not await reply_buttons._follow_denied(db_session, click(who))
    # 当场答复，不入队；能点的照常入队。
    queued: list[Any] = []

    async def enqueue(_session: Any, _bot: Any, message: Any, **_: Any) -> None:
        queued.append(message)

    async def settled(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(reply_buttons, "enqueue_inbound", enqueue)
    monkeypatch.setattr(reply_buttons, "settle", settled)
    denied = await reply_buttons.admit(db_session, lead, click("carol"), lease_generation=1)
    assert denied == "follow_denied" and queued == []
    assert (
        await reply_buttons.admit(db_session, lead, click("alice"), lease_generation=1)
        != "follow_denied"
    )
    assert len(queued) == 1
    # 别的按钮不归它管。
    other = click("carol")
    other.card_action["event_key"] = "work_task_control"
    assert not await reply_buttons._follow_denied(db_session, other)
    from coreman.runtime.gateway_feishu.channel import card_toast

    assert "只有这件事的发起人" in card_toast("follow_denied")["content"]


# ---- 待我处理 ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "listed"),
    [
        ({}, False),
        ({"state": "verify"}, False),
        ({"state": "token"}, True),
        ({"memo": {"confirm_at": "2026-01-01T00:00:00+00:00"}}, True),
        ({"memo": {"blocked": {"text": "等审批"}}}, True),
        ({"state": "token", "paused": True}, False),
    ],
)
async def test_what_the_platform_is_doing_is_not_on_my_list(db_session, extra, listed: bool):
    """点了同意、平台在合并发布：不在「待我处理」里；停下来等他的才在。"""
    lead, helper, alice, root = await _setup(db_session)
    child = await _below(db_session, root, helper, **_ship(alice, **extra))
    assert (child.id in await _mine(db_session, alice)) is listed


async def test_handing_it_to_the_ai_takes_it_off_my_list(db_session):
    lead, _, _, bob, parent, turn, child = await _handed(db_session)
    lead.group_role = "dispatcher"
    await db_session.commit()
    assert child.id in await _mine(db_session, bob)
    # 写了一句回复，卡还在他手上：仍在列表里。
    await _answer(db_session, child, bob, service.OTHER, "我这周出差")
    assert child.id in await _mine(db_session, bob)
    await _answer(db_session, child, bob, service.TRY_AI)
    assert child.status == "waiting" and child.id not in await _mine(db_session, bob)


# ---- 退回旧版 ----------------------------------------------------------------------------------


async def test_an_older_version_does_not_misread_new_cards(db_session):
    """旧版按存着的选项核对，不认识的就退回去让他重点；存了新选项，它会当成拒绝、退回。"""
    lead, alice, bob, row = await _made_on_the_web(db_session)
    assert {o["key"] for o in row.ask["options"]} == {"accept", "decline"}
    assert "已完成" in _labels(row)
    await service.ask_own(db_session, row, bob.id)
    assert {o["key"] for o in row.ask["options"]} == {"accept", "decline"}
    assert _labels(row)[0] == "已完成"
    _, helper, alice, root = await _setup_again(db_session)
    await _deliver(db_session, root, lead, _items(helper, "补重试测试"), review=alice)
    assert root.ask["options"] == service.REVIEW_OPTIONS
    assert [o["key"] for o in service.options_of(root, root.ask)] == ["pass", "pass_only", "reject"]
    # 旧版的自动通过只看 auto_pass_at：新卡上没有，到点不会绕过现在的检查。
    assert "auto_pass_at" not in root.ask
    assert view.ask_out(root, {}, alice)["auto_pass_at"] == root.ask[service.PASS_AT]


async def _setup_again(db_session):
    """同一个用例里已经建过员工和人：直接借来用。"""
    from coreman.core.db.models import Bot, User

    lead = await db_session.scalar(select(Bot).where(Bot.bot_key != "data_bot").limit(1))
    helper = await db_session.scalar(select(Bot).where(Bot.id != lead.id).limit(1))
    helper.enabled = True
    alice = await db_session.scalar(select(User).where(User.login_name == "alice"))
    root = WorkTask(
        title="对接",
        status="in_progress",
        source="web",
        requester_user_id=alice.id,
        principal_user_id=alice.id,
        assignee_bot_id=lead.id,
        tracked=True,
    )
    db_session.add(root)
    await db_session.flush()
    root.root_id = root.id
    return lead, helper, alice, root


@pytest.mark.parametrize("old", [True, False])
async def test_a_release_during_the_morning_sends_no_second_card(db_session, old: bool):
    """10 点到 10 点半之间发布或退回：旧版今天发过的认得出，新发的旧版也认得出。"""
    lead, alice, bob, row = await _made_on_the_web(db_session)
    lead.group_role = "dispatcher"
    await _age(db_session, row, 30)
    if old:
        db_session.add(
            OutboxItem(
                bot_id=lead.id,
                platform="feishu",
                kind="send",
                dedupe_key=f"waiting-digest:{lead.id}:{bob.id}:2099-12-03",
                target={"user_id": "ou_b"},
                payload={"card": {}},
            )
        )
    await db_session.commit()
    assert await waiting_digest.tick(db_session, TEN, BASE) == (0 if old else 1)
    (item,) = await _cards(db_session)
    assert item.dedupe_key == f"waiting-digest:{item.bot_id}:{bob.id}:2099-12-03"
