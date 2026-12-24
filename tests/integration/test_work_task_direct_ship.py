"""直接派给员工的事（没有调度员牵头）问了合并、发布：点过同意的不会随交付悄悄取消，平台做完一定
交回；关掉整件事、停掉子任务时说清平台手上那几件做到哪了。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import cascade, control, flow, handover, ship
from coreman.core.work_tasks.service import Assignee
from tests.integration.test_work_task_approval import _ends
from tests.integration.test_work_task_approval_led import _idle, _note
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import RUN_URL, SAND, Case, _case, _pause, _push

DELIVERED = {"result": "改好了", "output": "x", "digest": "x", "report": "x"}


async def _direct(db_session, monkeypatch: pytest.MonkeyPatch) -> Case:
    """直接派给 AI 员工的一件事，它正在跑一轮。"""
    case = await _case(db_session, monkeypatch, [SAND])
    row = case.row
    row.dispatcher_bot_id, row.goal_kind, row.delivery = None, None, None
    row.owners, row.principal_pinned = None, False
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    return case


async def _asks(case: Case) -> WorkTask:
    """它这一轮里发了合并卡，还没 wait_for。"""
    made = await _use(
        case.db,
        case.row,
        case.lead,
        case.turn,
        "ask_human",
        {"question": "同意吗？", "context": "x", "to_user_id": str(case.bob.id), **MERGE_CARD},
    )
    question = await case.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert question is not None
    return question


async def _submit(case: Case) -> dict[str, Any]:
    return await _use(case.db, case.row, case.lead, case.turn, "submit_result", DELIVERED)


async def _done(case: Case) -> None:
    """平台合并、发布都做完。"""
    case.github.pushes = [_push()]
    await case.tick()
    case.github.finish(42)
    await case.tick(20)


# ---- 交付时还有没了结的卡 ---------------------------------------------------------------------


@pytest.mark.parametrize("clicked", [False, True])
async def test_it_cannot_deliver_while_a_ship_card_is_open(
    db_session, monkeypatch: pytest.MonkeyPatch, clicked: bool
):
    case = await _direct(db_session, monkeypatch)
    question = await _asks(case)
    if clicked:
        await _click(db_session, question, case.bob, "ship_ok")
    refused = await _submit(case)
    assert refused["error"] == "invalid_arguments"
    assert question.code in refused["message"] and "wait_for" in refused["message"]
    # 有了结果就能交付。
    if clicked:
        await _done(case)
        assert question.status == "done"
        assert (await _submit(case)).get("ok")


@pytest.mark.parametrize("how", ["submitted", "said", "asked in words"])
async def test_a_turn_that_ends_as_done_waits_for_the_ship_card(
    db_session, monkeypatch: pytest.MonkeyPatch, how: str
):
    """交付之后、这一轮结束之前才点的同意，或只在回复里写了完成、待确认：都不算完成，等平台做完
    交回它再交付。"""
    case = await _direct(db_session, monkeypatch)
    if how == "submitted":
        # 交付时卡已经答过一次，之后又发了一张、他马上点了。
        assert (await _submit(case)).get("ok")
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    said = "待确认：合并 PR #7 到默认分支" if how == "asked in words" else "完成：改好了"
    await _ends(db_session, case.row, case.lead, case.turn, f"{case.row.code} {said}")
    assert case.row.status == "waiting" and case.row.waiting_on["codes"] == [question.code]
    assert ship.progress.shipping(question)
    await _idle(db_session, case.row)
    await _done(case)
    assert case.github.pr["merged"] and "发布到 sand" in await case.note()


# ---- 平台做完时它没在等 -----------------------------------------------------------------------


@pytest.mark.parametrize("state", ["running", "queued", "waiting for another"])
async def test_what_the_platform_did_is_handed_back_even_if_it_was_not_waiting(
    db_session, monkeypatch: pytest.MonkeyPatch, state: str
):
    case = await _direct(db_session, monkeypatch)
    row = case.row
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    if state == "queued":
        row.status, row.waiting_on = "waiting", {"kind": "queue"}
    elif state != "running":
        row.status, row.waiting_on = "waiting", {"kind": "task", "codes": ["T-X"]}
    await db_session.commit()
    await _done(case)
    note = await case.note()
    assert question.code in note and "发布到 sand" in note
    if state == "running":
        # 它这一轮接着调 wait_for：告诉它另排了一轮，不说没有可等的。
        waited = await _use(db_session, row, case.lead, case.turn, "wait_for", {})
        assert waited.get("ok") and "直接结束这一轮" in waited["next"]
        await _ends(db_session, row, case.lead, case.turn, f"{row.code} 完成：改好了")
        assert row.status == "waiting"


async def test_an_ordinary_answer_does_not_interrupt_direct_work(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """别的子任务有了结果，照旧不打断它这一轮。"""
    case = await _direct(db_session, monkeypatch)
    ask = {"question": "哪个口径？", "options": ["新", "旧"], "must": "only_he", "context": "x"}
    made = await _use(
        db_session, case.row, case.lead, case.turn, "ask_human", ask | {"to_user_id": case.bob.id}
    )
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _click(db_session, question, case.bob, question.ask["options"][0]["key"])
    assert await case.note() == ""


async def test_continuing_after_a_pause_names_what_the_platform_still_holds(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _direct(db_session, monkeypatch)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    await _finish_runs(db_session, case.row)
    await _pause(case, True)
    await control.resume(db_session, case.row, case.alice, case.lead, where="任务页")
    await db_session.commit()
    note = await case.note()
    assert question.code in note and "wait_for" in note and "不要自己去合并" in note


async def test_a_child_without_a_lead_is_not_told_to_merge_while_paused(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """没有调度员牵头的整件事暂停着：点过同意的不叫员工自己去合并，写明暂停。"""
    case = await _direct(db_session, monkeypatch)
    monkeypatch.setattr(ship, "config", lambda: ship.Config())

    async def cannot(*args: Any) -> bool:
        return False

    monkeypatch.setattr(ship, "able", cannot)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "merge_ok")
    child = WorkTask(
        code="T-SUB",
        title="改页面",
        brief="x",
        status="in_progress",
        parent_id=case.row.id,
        root_id=case.row.id,
        assignee_bot_id=case.lead.id,
        requester_bot_id=case.lead.id,
        principal_user_id=case.bob.id,
        tracked=True,
    )
    db_session.add(child)
    await db_session.commit()
    assert "你以他的身份直接做" in await _note(db_session, child, case.lead, case.bob.id)
    await _pause(case, True)
    note = await _note(db_session, child, case.lead, case.bob.id)
    assert "你以他的身份直接做" not in note and f"整件事 {case.row.code} 暂停着" in note
    assert await ship.cleared(db_session, case.row, case.bob) == []


# ---- 随整件事取消 -----------------------------------------------------------------------------


async def _told(db_session) -> list[str]:
    items = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:dropped:%"))
    )
    return [f"{item.target['user_id']} {item.payload['card']}" for item in items]


@pytest.mark.parametrize("how", ["closed", "taken over"])
@pytest.mark.parametrize("sent", [False, True])
async def test_dropping_what_he_agreed_to_is_written_down_and_told(
    db_session, monkeypatch: pytest.MonkeyPatch, how: str, sent: bool
):
    """alice 关掉整件事、或转给别人时选了停掉：平台手上的合并、发布一起放下，记下做到哪、什么停不
    下来，并告诉点同意的 bob。"""
    case = await _direct(db_session, monkeypatch)
    row = case.row
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    if sent:
        case.github.pushes = [_push()]
        await case.tick()
    if how == "closed":
        before = row.status
        row.status = "cancelled"
        await flow.settle(
            db_session,
            row,
            before_ask=None,
            before_status=before,
            actor_id=case.alice.id,
            base_url=BASE,
        )
    else:
        case.alice.role = "platform_admin"
        await handover.hand_over(
            db_session,
            row,
            case.alice,
            Assignee("human", case.alice.id),
            mode=handover.WHOLE,
            children=handover.STOP,
            base_url=BASE,
        )
    await db_session.commit()
    said = (
        "发到 sand 的发布已经触发，取消不了，会自己跑完"
        if sent
        else "没做的不做了：合并、发布到 sand"
    )
    events = list(
        await db_session.scalars(select(WorkTaskEvent).where(WorkTaskEvent.kind == "cascade"))
    )
    assert question.status == "cancelled" and said in events[-1].human_text
    event = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert said in event.human_text and "重开" not in event.human_text
    (told,) = await _told(db_session)
    assert said in told and (f"（{RUN_URL}/42）" in told) is sent


async def test_who_closes_it_himself_is_not_told_again(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _direct(db_session, monkeypatch)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    case.row.status = "cancelled"
    done = await cascade.close_descendants(
        db_session, case.row, actor_type="human", actor_id=str(case.bob.id), base_url=BASE
    )
    assert "没做的不做了" in done.line("关掉了") and await _told(db_session) == []


# ---- 整件事转给点同意的那个人 ---------------------------------------------------------------


@pytest.mark.parametrize("ok", [True, False])
async def test_the_one_who_clicked_hears_how_it_went_when_he_is_in_charge(
    db_session, monkeypatch: pytest.MonkeyPatch, ok: bool
):
    """他点了同意，整件事又转给了他：没有 AI 员工接着推，合并、发布成没成都要告诉他。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.ask(MERGE_CARD)
    await _click(db_session, question, case.bob, "ship_ok")
    to = Assignee("human", case.bob.id)
    await handover.hand_over(
        db_session, case.row, case.alice, to, mode="whole", children="keep", base_url=BASE
    )
    await db_session.commit()
    if ok:
        await _done(case)
    else:
        case.github.pushes = [_push()]
        await case.tick()
        case.github.finish(42, "failure")
        await case.tick(20)
    await db_session.refresh(question)
    assert question.status == "done"
    (told,) = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{case.row.id}:child:%"))
    )
    assert told.target == {"user_id": "ou_bob"}
    assert question.code in str(told.payload["card"])
