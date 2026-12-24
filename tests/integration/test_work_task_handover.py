"""AI 员工牵头的事转交给人：只换个人点这张卡，或整件事由他负责、AI 停下。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.errors import ApiError
from coreman.api.routers import work_tasks
from coreman.core.db.models import InboundEvent, OutboxItem, Task, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    aftercare,
    cards,
    due,
    flow,
    handover,
    nudges,
    progress,
    service,
    view,
)
from coreman.runtime.worker import work_task_cards
from tests.integration.test_work_task_approval import _answer, _child, _queued
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_nudges import _progress_card_sent
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_reach import _dispatcher, _events, _fail, _tick


async def _ask(db_session, row, lead, turn, person, question="退货口径按哪个？") -> WorkTask:
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": question,
            "options": ["A", "B"],
            "context": "c",
            "must": "only_he",
            "to_user_id": str(person.id),
        },
    )
    assert asked.get("code"), asked
    await db_session.commit()
    return await _child(db_session, asked)


async def _step(db_session, row, lead, turn, bot) -> WorkTask:
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": "改页面", "brief": "b", "assignee": {"type": "bot", "id": str(bot.id)}},
    )
    await db_session.commit()
    return await _child(db_session, made)


async def _hand_over(db_session, row, user, person, **extra: Any) -> None:
    """任务页上转交：和接口一样，改完收尾。"""
    before_ask, before_status = row.ask, row.status
    await handover.hand_over(
        db_session, row, user, service.Assignee("human", person.id), base_url=BASE, **extra
    )
    await flow.settle(
        db_session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=user.id,
        base_url=BASE,
    )
    await db_session.commit()


async def _refused(db_session, row, user, person, **extra: Any) -> str:
    with pytest.raises(service.WorkTaskError) as exc:
        await _hand_over(db_session, row, user, person, **extra)
    return exc.value.message


# ---- 只换个人点 ------------------------------------------------------------------------------


async def test_by_default_only_the_person_on_the_card_changes(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, bob)
    before = question.ask
    await _hand_over(db_session, row, alice, carol, note="口径是她定的")
    # AI 员工照样牵头；换的只是那张卡问谁，问的内容、选项都不变。
    assert row.assignee_bot_id == lead.id and row.assignee_user_id is None
    assert question.ask["id"] != before["id"] and question.ask["options"] == before["options"]
    assert question.ask["to_user_id"] == str(carol.id) and question.assignee_user_id == carol.id
    # 为什么问、结果是什么原样留着；谁换的、附的话写在下面。
    assert question.ask["why"] == before["why"]
    assert "原来问的是bob" in question.ask["said"] and "口径是她定的" in question.ask["said"]
    await _answer(db_session, question, carol, question.ask["options"][0]["key"])
    assert question.status == "done"


async def test_when_several_cards_wait_it_asks_which(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    first = await _ask(db_session, row, lead, turn, bob)
    second = await _ask(db_session, row, lead, turn, bob, "发哪个渠道？")
    said = await _refused(db_session, row, alice, carol)
    assert "选换哪一张" in said and first.code in said and second.code in said
    await _hand_over(db_session, row, alice, carol, card=second.code)
    assert first.ask["to_user_id"] == str(bob.id)
    assert second.ask["to_user_id"] == str(carol.id)
    # 有一张问的就是转交的人：不用选。
    mine = await _ask(db_session, row, lead, turn, alice, "叫什么名字？")
    await _hand_over(db_session, row, alice, carol)
    assert mine.ask["to_user_id"] == str(carol.id)


async def test_without_a_card_there_is_nobody_to_change(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    said = await _refused(db_session, row, alice, bob, mode="card")
    assert "整件事由他负责" in said and row.assignee_bot_id == lead.id


SHIPPING = {
    "merge": {"pr_url": "https://example.com/o/web/pull/1", "preview_url": "https://example.com/p"},
    "release": {
        "owner": "o",
        "repo": "web",
        "env": "prod",
        "repo_url": "https://example.com/o/web",
    },
}


@pytest.mark.parametrize("kind", ["merge", "release"])
async def test_a_shipping_card_only_moves_within_the_list(db_session, monkeypatch, kind: str):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, alice)
    gate = {"approvers": [str(alice.id), str(bob.id)]}
    question.ask = {**question.ask, kind: SHIPPING[kind]}
    question.ask = {**question.ask, "gate": gate}
    # 不用验收的事：能不能换只看名单（要验收的见 test_work_task_acceptance_prs）。
    row.goal_kind = "operation"
    await db_session.commit()
    before = question.ask
    for at in (row, question):
        said = await _refused(db_session, at, alice, carol)
        assert "放行名单" in said and "alice、bob" in said
        assert question.ask == before
    # 整件事转交时停下，也不会让合并卡落到名单外的人手上；交给 AI 员工更不行。
    with pytest.raises(service.WorkTaskError, match="不能交给 AI 员工"):
        await handover.hand_over(
            db_session, question, alice, service.Assignee("bot", staff[0].id), base_url=BASE
        )
    await _hand_over(db_session, row, alice, bob)
    assert question.ask["to_user_id"] == str(bob.id) and question.ask[kind] == before[kind]
    # 没登记放行名单的：换不了人。
    question.ask = {k: v for k, v in question.ask.items() if k != "gate"}
    await db_session.commit()
    assert "没有登记放行名单" in await _refused(db_session, row, alice, alice)


async def test_the_new_reviewer_gets_the_full_time_to_answer(db_session, monkeypatch):
    """验收卡快到「没人回自动通过」时换了人：从换到他手上重新算。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    item = {"kind": "check", "to_id": str(bob.id), "to_name": "bob", "text": "看看配色"}
    aftercare.to_check(row, item, "配色已上线")
    soon = utcnow() + timedelta(minutes=2)
    row.ask = {**row.ask, "auto_pass_at": soon.isoformat()}
    await db_session.commit()
    await _hand_over(db_session, row, alice, carol)
    assert row.ask["to_user_id"] == str(carol.id)
    assert await due.auto_pass(db_session, soon + timedelta(minutes=1), BASE) == 0
    left = datetime.fromisoformat(row.ask["auto_pass_at"]) - utcnow()
    assert left > aftercare.AUTO_PASS_AFTER - timedelta(minutes=5)
    late = utcnow() + aftercare.AUTO_PASS_AFTER + timedelta(minutes=5)
    assert await due.auto_pass(db_session, late, BASE) == 1


@pytest.mark.parametrize("body", [{"mode": "card"}, {"mode": "whole", "children": "stop"}])
async def test_passing_a_card_while_someone_clicks_it(
    db_engine, db_session, monkeypatch, body: dict[str, str]
):
    """任务页上换人、停掉下面的，正好有人在点那张卡：一个做成、另一个照实说变了，不会互相等死。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, bob)
    await _use(db_session, row, lead, turn, "wait_for", {})
    await _finish_runs(db_session, row)
    await db_session.commit()
    ids = (question.id, bob.id, question.ask["id"], question.ask["options"][0]["key"])
    factory, holding = make_session_factory(db_engine), asyncio.Event()
    real = flow.resume_parent

    async def slowly(*args: Any, **kwargs: Any) -> Any:
        # 点的人已经锁住了问题那一行，还没锁到上面的整件事。
        holding.set()
        await asyncio.sleep(0.3)
        return await real(*args, **kwargs)

    monkeypatch.setattr(flow, "resume_parent", slowly)

    async def click() -> None:
        question_id, person_id, ask_id, option = ids
        async with factory() as session:
            at = await session.get(WorkTask, question_id, with_for_update=True)
            person = await session.get(User, person_id)
            before = at.ask
            await service.answer(session, at, person, ask_id=ask_id, option=option)
            await flow.settle(
                session,
                at,
                before_ask=before,
                before_status="todo",
                actor_id=person_id,
                base_url=BASE,
            )
            await session.commit()

    app = SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(public_base_url=BASE)))
    code, alice_id = row.code, alice.id
    to = {"type": "human", "id": str(carol.id)}

    async def assign() -> str:
        await asyncio.wait_for(holding.wait(), 20)
        async with factory() as session:
            user = await session.get(User, alice_id)
            args = work_tasks.AssignIn(assignee=to, **body)
            try:
                await work_tasks.assign_work_task(
                    code, args, SimpleNamespace(app=app), user=user, session=session
                )
            except ApiError as exc:
                return exc.message
        return ""

    _, said = await asyncio.gather(click(), assign())
    await db_session.refresh(question)
    await db_session.refresh(row)
    assert question.status == "done"
    if body["mode"] == "card":
        assert "没有在等人点的卡" in said and row.assignee_bot_id == lead.id
    else:
        assert said == "" and row.assignee_user_id == carol.id


# ---- 整件事由他负责 ---------------------------------------------------------------------------


async def test_the_whole_thing_needs_a_choice_for_what_is_left(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    step = await _step(db_session, row, lead, turn, staff[0])
    question = await _ask(db_session, row, lead, turn, alice)
    said = await _refused(db_session, row, alice, bob, mode="whole")
    assert "停掉还是继续" in said and step.code in said and question.code in said
    assert row.assignee_bot_id == lead.id
    # 任务页转交时照着列。
    listed = (await view.detail(db_session, row, alice))["handover"]
    assert [i["code"] for i in listed["steps"]] == [step.code]
    assert [i["code"] for i in listed["questions"]] == [question.code]
    assert [(i["code"], i["only"]) for i in listed["cards"]] == [(question.code, None)]


async def test_stopping_the_rest_leaves_only_him(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    step = await _step(db_session, row, lead, turn, staff[0])
    question = await _ask(db_session, row, lead, turn, alice)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="stop")
    assert row.assignee_user_id == bob.id and row.assignee_bot_id is None
    assert "会一并取消" not in row.ask["why"]
    assert [o["label"] for o in service.options_of(row, row.ask)] == [
        "已完成",
        "交给 AI 接着做",
        "转给别人",
        "不该我做",
    ]
    for child in (step, question):
        await db_session.refresh(child)
        assert child.status == "cancelled" and child.ask is None
    # 正在跑的几轮都叫停：牵头的、子任务的。
    for code in (row.code, step.code):
        open_turns = await db_session.scalars(
            select(Task).where(Task.session_key == f"work:{code}").with_only_columns(Task)
        )
        assert all(
            t.status == "cancelled" or t.cancel_requested_at is not None for t in open_turns
        ), code
    # 进展卡照样画得出来，他手上的卡在上面。
    rendered = await progress.render(db_session, row, BASE)
    assert rendered is None or "交给 AI 接着做" in str(rendered.card)


async def _click(db_session, bot, row, user: str, level: str) -> tuple[str, str]:
    inbound = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"action:{level}:{user}",
        kind="card_action",
        chat_type="single",
        chat_id=f"oc_{user}",
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"message_id": "om_told"},
    )
    db_session.add(inbound)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(row),
        "event_key": cards.EVENT_KEY,
        "level": level,
        "selected": {},
    }
    ctx = SimpleNamespace(public_base_url=BASE)
    out = await work_task_cards.handle(db_session, ctx, bot, inbound, action)
    await db_session.commit()
    update = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{inbound.id}:card_update")
    )
    return out, str(update.payload["card"]) if update is not None else ""


async def test_what_keeps_going_reports_to_him_and_he_can_hand_it_back(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, alice)
    await _use(db_session, row, lead, turn, "wait_for", {})
    await _finish_runs(db_session, row)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="keep")
    await db_session.refresh(question)
    assert question.status != "cancelled"
    # 继续的那些，他点「已完成」会跟着取消：卡上写明。
    assert "下面还没结束的子任务会一并取消" in row.ask["why"]

    await _answer(db_session, question, alice, question.ask["options"][0]["key"])
    told = [
        item
        for item in await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:child:%"))
        )
    ]
    assert [t.target for t in told] == [{"user_id": "ou_bob"}]
    text = str(told[0].payload["card"])
    assert question.code in text and "交给 AI 接着做" in text and "现在由你负责" in text
    assert await _queued(db_session, row) == []  # AI 停下了，不会自己接着跑

    # 他后来在自己的卡上换过一次编号：通知卡上的按钮照样能点。
    level = f"{row.ask['id']}:{cards.RESUME_AI}"
    await _answer(db_session, row, bob, service.ACCEPT)
    assert "会一并取消" not in row.ask["why"]  # 下面都有结果了
    out, shown = await _click(db_session, lead, row, "bob", level)
    assert out == "answered" and f"交给{lead.name}做" in shown
    await db_session.refresh(row)
    assert row.assignee_bot_id == lead.id and row.assignee_user_id is None
    (resumed,) = await _queued(db_session, row)
    assert resumed.user_id == bob.id
    assert "交给 AI 接着做" in resumed.payload["work_note"]
    assert "不要重做" in resumed.payload["work_note"]
    # 已经交回去了：再点不出错，写明现状。
    out, shown = await _click(db_session, lead, row, "bob", level + " ")
    assert out in ("ignored", "stale", "needs_text")


async def test_a_plain_task_in_his_hands_is_handed_on_as_before(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    plain = await service.create(
        db_session, alice, title="整理名单", assignee=service.Assignee("human", bob.id)
    )
    await _hand_over(db_session, plain, alice, carol)
    assert plain.assignee_user_id == carol.id and plain.ask["kind"] == "accept"


async def test_a_card_answered_meanwhile_is_not_passed_on(db_engine, db_session, monkeypatch):
    """页面开着的时候他已经答了：不能把答过的又翻出来换个人问。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    carol = await _person(db_session, "carol")
    question = await _ask(db_session, row, lead, turn, bob)
    async with AsyncSession(db_engine, expire_on_commit=False) as other:
        at = await other.get(WorkTask, question.id, with_for_update=True)
        await service.answer(
            other, at, bob, ask_id=at.ask["id"], option=at.ask["options"][0]["key"]
        )
        await other.commit()
    assert "刷新" in await _refused(db_session, row, alice, carol)
    await db_session.refresh(question)
    assert question.status == "done" and question.assignee_user_id == bob.id


@pytest.mark.parametrize("resumable", [True, False])
async def test_the_holder_hears_about_results_either_way(db_session, monkeypatch, resumable: bool):
    """早先转交的、原来那位 AI 员工他用不了的：一样告诉他，只是没有「交给 AI 接着做」。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, alice)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="keep")
    if not resumable:
        row.status, row.ask = "in_progress", None
        await db_session.commit()
    await db_session.refresh(question)
    await _answer(db_session, question, alice, question.ask["options"][0]["key"])
    (told,) = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:child:%"))
    )
    text = str(told.payload["card"])
    assert question.code in text and ("交给 AI 接着做" in text) is resumable


async def test_a_result_he_cannot_receive_is_sent_by_someone_who_can(db_session, monkeypatch):
    """牵头的员工私聊不到负责的人：结果通知换调度员补发，还不行就在经过里写明、告诉提出人。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    other = await _dispatcher(db_session, "小通")
    question = await _ask(db_session, row, lead, turn, alice)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="keep")
    await db_session.refresh(question)
    await _answer(db_session, question, alice, question.ask["options"][0]["key"])

    async def told() -> list[OutboxItem]:
        found = await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:child:%"))
            .order_by(OutboxItem.id)
        )
        return list(found)

    (first,) = await told()
    await _fail(db_session, first)
    await _tick(db_session)
    _, again = await told()
    assert again.bot_id == other.id and again.payload["card"] == first.payload["card"]
    await _fail(db_session, again)
    await _tick(db_session)
    (event,) = await _events(db_session, row)
    assert "bob没收到这张卡" in event.human_text and event.agent_detail["told"] == "owner"


async def test_what_he_answered_himself_is_not_reported_to_him(db_session, monkeypatch):
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, bob)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="keep")
    await db_session.refresh(question)
    await _answer(db_session, question, bob, question.ask["options"][0]["key"])
    assert not list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:child:%"))
        )
    )


async def test_it_can_still_go_back_to_the_ai_after_being_declined(db_session, monkeypatch):
    """他说不该他做、提出人决定自己做或再问一次：「交给 AI 接着做」还在，指的还是原来那位。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _hand_over(db_session, row, alice, bob, mode="whole")
    await _answer(db_session, row, bob, "decline", "不归我管")
    assert row.ask["kind"] == "returned"
    await _answer(db_session, row, alice, "again", "这次归你")
    assert row.ask["helper"]["resume"] and "交给 AI 接着做" in str(service.options_of(row, row.ask))
    await _answer(db_session, row, bob, "decline", "真不归我管")
    await _answer(db_session, row, alice, service.SELF)
    assert row.ask["helper"] == {"bot_id": str(lead.id), "bot_name": lead.name, "resume": True}


async def test_being_sent_back_brings_the_card_up_again(db_session, monkeypatch):
    """自己说要做的不再 @；别人退回、重开的要让他知道。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _hand_over(db_session, row, alice, bob, mode="whole", review_required=True)
    await _answer(db_session, row, bob, service.ACCEPT)
    await _progress_card_sent(db_session, row)
    key = f"ask:{row.ask['id']}"
    assert key not in (await progress.render(db_session, row, BASE)).attn
    assert await nudges.pending_tick(db_session, utcnow()) == 0
    await _answer(db_session, row, bob, service.DONE, "好了")
    await _answer(db_session, row, alice, "reject", "少了两家")
    key = f"ask:{row.ask['id']}"
    assert key in (await progress.render(db_session, row, BASE)).attn
    assert await nudges.pending_tick(db_session, utcnow()) == 1
    await _answer(db_session, row, bob, service.DONE, "补齐了")
    await _answer(db_session, row, alice, "pass")
    await service.reopen(db_session, row, alice, "又多了一家")
    assert service.rings(row.ask)
    await service.cancel(db_session, row, alice, "不做了")
    row.assignee_user_id = alice.id
    await service.reopen(db_session, row, alice)
    assert not service.rings(row.ask)  # 自己重开自己做的


async def test_a_question_is_asked_again_rather_than_reopened(db_session, monkeypatch):
    """重开一个问题没有卡可答，只会留一件点不掉的事。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    question = await _ask(db_session, row, lead, turn, bob)
    await _answer(db_session, question, bob, question.ask["options"][0]["key"])
    with pytest.raises(service.WorkTaskError, match="再问一次"):
        await service.reopen(db_session, question, bob)
    assert question.status == "done"


async def test_a_group_task_without_steps_still_shows_him_the_card(db_session, monkeypatch):
    """群里的事还没拆步骤就转给他：卡画在群里的进展卡上，不能两头都没有；做完了卡也跟着变。"""
    lead, _, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert await progress.render(db_session, row, BASE) is None
    await _hand_over(db_session, row, alice, bob, mode="whole", review_required=False)
    posted = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == progress._key(row))
    )
    assert posted is not None and "已完成" in str(posted.payload["card"])
    assert f"{row.ask['id']}:done" in str(posted.payload["card"])
    await _answer(db_session, row, bob, service.DONE, "寄出了")
    assert row.status == "done"
    done = await progress.render(db_session, row, BASE)
    assert done is not None and "寄出了" in str(done.card)
