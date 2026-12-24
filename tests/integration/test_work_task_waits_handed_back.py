"""几样东西同时在等时，谁有了结果都要交回：合并发布、子任务、没答的卡、测试系统的写操作，一样都不能
因为别的事叫起来一轮、任务转给了人而丢掉。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import Task, WorkTask
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import flow, recover, retest, service, turns, waits, wakeups
from tests.integration.test_work_task_approval import _answer
from tests.integration.test_work_task_direct_ship import _asks, _direct, _done
from tests.integration.test_work_task_github_hooks import _latest_turn
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_handover import _hand_over
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_reach import _tick as _reach
from tests.integration.test_work_task_reach import _unseen
from tests.integration.test_work_task_recover import SAID, _asked, _begin, _lead_waits, _reap
from tests.integration.test_work_task_retest import _shipping
from tests.integration.test_work_task_ship import _click
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_waits import (
    PR8,
    _answers,
    _employee_in_a_turn,
    _ends,
    _lead,
    _opens,
    _stuck,
    _webhook,
)

CI8 = {"pr_url": PR8, "repo": "o/r", "number": 8, "head_sha": "b" * 40}


def _view(case) -> SimpleNamespace:
    return SimpleNamespace(
        db=case.db, row=case.row, lead=case.lead, turn=case.turn, alice=case.alice, bob=case.bob
    )


async def _notes(db, row: WorkTask) -> list[str]:
    found = await db.scalars(
        select(Task)
        .where(Task.session_key == f"work:{row.code}")
        .order_by(Task.id)
        .execution_options(populate_existing=True)
    )
    return [str(t.payload.get("work_note") or "") for t in found]


# ---- 直接派的事：合并、发布的结果 ---------------------


@pytest.mark.parametrize("waiting", ["ci", "card"])
async def test_a_ship_card_sent_while_waiting_for_something_else_is_waited_for_too(
    db_session, monkeypatch, waiting: str
):
    """在等别的 PR 的 CI、或手里有没答的卡时发了合并卡，没说要等：平台做完照样交回。"""
    case = await _direct(db_session, monkeypatch)
    row, s = case.row, _view(case)
    if waiting == "ci":
        row.waiting_on = {waits.KEPT: waits.shape({"ci": CI8})}
    else:
        service.stuck(row, "要人定用哪个域名", handler=case.alice, candidates=[])
        row.waiting_on, row.status = waits.keep(row, {}), "in_progress"
    await db_session.commit()
    question = await _asks(case)
    await _ends(s, case.turn, "合并卡发给 bob 了，等他点。")
    assert row.status == "waiting" and row.waiting_on["codes"] == [question.code]
    assert (row.waiting_on.get("ci") == CI8) if waiting == "ci" else waits.card(row)
    await _click(db_session, question, case.bob, "ship_ok")
    await _done(case)
    note = await case.note()
    assert question.code in note and "发布到 sand" in note
    # 原来在等的还在等。
    left = waits.current(row)
    assert (left["ci"] == CI8) if waiting == "ci" else left["kind"] == "human"


@pytest.mark.parametrize("kind", ["credential", wakeups.RETRY, service.WRITING, "paused"])
async def test_a_ship_result_it_cannot_be_told_now_is_told_after_its_next_turn(
    db_session, monkeypatch, kind: str
):
    """在等人填凭证、等重来、等平台写完、暂停着：不去打断，它下一轮结束时交回。"""
    case = await _direct(db_session, monkeypatch)
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    await _finish_runs(db_session, case.row)
    row, s = case.row, _view(case)
    waiting = {"kind": "human" if kind == "credential" else kind, "human_text": "x"}
    row.status, row.waiting_on = "waiting", {**waiting, waits.KEPT: waits.shape({"ci": CI8})}
    await db_session.commit()
    # 平台自己的合并发布在暂停时会停下，这里只看结果到了怎么记。
    before = question.status
    question.status, question.summary = "done", "已合并，发布到 sand"
    await flow.settle(
        db_session, question, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    await db_session.commit()
    assert await case.note() == ""
    left = waits.current(row)
    assert row.waiting_on["kind"] == waiting["kind"] and row.waiting_on["human_text"] == "x"
    assert left["codes"] == [question.code] and left["ci"] == CI8
    # 它起来的那一轮说了句话就结束：结果这时交回，CI 照旧等。
    row.waiting_on, row.status = waits.keep(row, {}), "in_progress"
    await db_session.commit()
    await _ends(s, case.turn, "接上了。")
    note = await case.note()
    assert question.code in note and "发布到 sand" in note
    assert waits.current(row)["ci"] == CI8 and not waits.current(row).get("codes")


@pytest.mark.parametrize("said", ["待确认：合并 PR #7 到默认分支", "完成：改好了"])
async def test_a_child_that_finished_meanwhile_is_not_dropped_for_the_ship_card(
    db_session, monkeypatch, said: str
):
    """同时在等子任务、合并卡和 CI：这一轮跑着时子任务做完了，收尾改成等合并卡时照样把它交回。"""
    case = await _direct(db_session, monkeypatch)
    row, s = case.row, _view(case)
    child = WorkTask(
        code="T-SUB",
        title="改页面",
        brief="x",
        status="in_progress",
        parent_id=row.id,
        root_id=row.id,
        assignee_bot_id=case.lead.id,
        requester_bot_id=case.lead.id,
        principal_user_id=case.bob.id,
        tracked=True,
    )
    db_session.add(child)
    question = await _asks(case)
    kept = {"codes": [child.code, question.code], "wake_on": "any", "ci": CI8}
    row.waiting_on = {waits.KEPT: waits.shape(kept)}
    await db_session.commit()
    child.status, child.summary = "done", "改好了页面"
    await flow.settle(
        db_session,
        child,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    await _finish_runs(db_session, row)
    await _ends(s, case.turn, f"{row.code} {said}")
    assert "改好了页面" in "".join(await _notes(db_session, row))
    left = waits.current(row)
    assert left["codes"] == [question.code] and left["ci"] == CI8


# ---- 牵头的事 ---------------------


@pytest.mark.parametrize("waiting", ["ci", "card"])
async def test_the_answer_about_cleaning_up_reaches_a_lead_that_waits_for_something_else(
    db_session, monkeypatch, waiting: str
):
    s = await _lead(db_session, monkeypatch)
    if waiting == "ci":
        s.row.waiting_on = {waits.KEPT: waits.shape({"ci": CI8})}
    else:
        await _stuck(s, s.alice)
        s.row.waiting_on, s.row.status = waits.keep(s.row, {}), "in_progress"
    await s.db.commit()
    asked = await _use(
        s.db,
        s.row,
        s.lead,
        s.turn,
        "ask_human",
        {
            "question": "删测试单据 SO1？",
            "options": ["删", "留"],
            "context": "测完了",
            "must": "cleanup",
            "to_user_id": str(s.bob.id),
        },
    )
    question = await s.db.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await _ends(s, s.turn, "问了 bob。")
    assert question.code not in (s.row.waiting_on.get("codes") or [])
    await _answer(s.db, question, s.bob, question.ask["options"][0]["key"])
    assert question.code in "".join(await _notes(s.db, s.row))
    await s.db.refresh(s.row)
    left = waits.current(s.row)
    assert (left["ci"] == CI8) if waiting == "ci" else left["kind"] == "human"


@pytest.mark.parametrize("state", ["stopped", "queued", "running"])
async def test_a_lead_with_a_card_out_is_asked_to_send_a_tester(db_session, monkeypatch, state):
    """手里有没答的卡：叫起来一轮不会冲掉它，上线前复测没人可派时照样叫牵头的安排。"""
    case, question = await _shipping(db_session, monkeypatch, tester=False)
    row = case.row
    await _finish_runs(db_session, row)
    service.stuck(row, "要人定用哪个域名", handler=case.alice, candidates=[])
    ask_id = row.ask["id"]
    if state != "stopped":
        row.waiting_on = waits.keep(row, {"kind": "queue", "human_text": "x"})
        row.status = "waiting" if state == "queued" else "in_progress"
    await db_session.commit()
    before = len(await _notes(db_session, row))
    assert await retest._tell_lead(db_session, question, "没人可派", again=False)
    await db_session.commit()
    notes = await _notes(db_session, row)
    assert len(notes) == before + 1 and f"verifies 填 {question.code}" in notes[-1]
    assert row.ask["id"] == ask_id and waits.card(row)


@pytest.mark.parametrize("running", [False, True])
async def test_a_card_nobody_received_is_told_to_a_lead_with_a_card_out(
    db_session, monkeypatch, running: bool
):
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    codes = row.waiting_on
    service.stuck(row, "要人定用哪个域名", handler=None, candidates=[])
    row.waiting_on = {**codes, **row.waiting_on}
    if running:
        row.waiting_on, row.status = waits.keep(row, {}), "in_progress"
    await db_session.commit()
    ask_id = row.ask["id"]
    assert await _reach(db_session) == 1
    (told,) = await woken()
    assert question.code in told.payload["work_note"]
    await db_session.refresh(row)
    assert row.ask["id"] == ask_id and waits.card(row)


# ---- 平台直接写测试系统的一批 ---------------------


async def _writes_directly(s, turn: Task, monkeypatch) -> None:
    async def awaiting(*_: Any) -> Any:
        return s.alice.id

    async def where(*_: Any) -> str:
        return "direct"

    with monkeypatch.context() as patched:
        patched.setattr(systems_confirm, "awaiting", awaiting)
        patched.setattr(systems_confirm, "awaiting_where", where)
        await _ends(s, turn, "提交了一批测试数据。")


async def test_writing_to_a_test_system_leaves_the_card_to_be_clicked(db_session, monkeypatch):
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.requester_bot_id, s.row.requester_user_id = None, s.alice.id
    ask_id = await _stuck(s)
    await _writes_directly(s, turn, monkeypatch)
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == service.WRITING
    assert s.row.ask["id"] == ask_id and waits.current(s.row)["kind"] == "human"
    # 写完交回的那一轮只说了一句：还在等他，不算做完。
    result = Task(
        bot_id=s.lead.id,
        kind="chat",
        user_id=s.alice.id,
        session_key=turn.session_key,
        dedupe_key="written",
        payload={systems_confirm.RESULT_KEY: "第 1 项已执行成功", "serialize_session": True},
    )
    s.db.add(result)
    await s.db.commit()
    assert "要人定用哪个域名" in await _opens(s, result, speaker=s.alice)
    await _ends(s, result, "测试数据写好了，还在等 bob 定域名。")
    assert s.row.status == "waiting" and s.row.ask["id"] == ask_id
    await _answers(s, s.bob, ask_id)
    assert "用 example.com" in (await _latest_turn(s.db, s.row)).payload["work_note"]


async def test_writing_while_waiting_for_approval_still_waits_for_the_approval(
    db_session, monkeypatch
):
    """在等人批准时插进来的一轮写了测试系统：仍写着等他点，不会一直停在「正在执行」。"""
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.ask = {
        "id": "a1",
        "kind": "approve",
        "holds": True,
        "question": "把旧接口删掉？",
        "action": "把旧接口删掉",
        "to_user_id": str(s.bob.id),
        "options": [],
    }
    service.wait_on_ask(s.row)
    await s.db.commit()
    before = dict(s.row.waiting_on)
    await _writes_directly(s, turn, monkeypatch)
    assert s.row.status == "waiting" and s.row.waiting_on == before
    assert s.row.ask["id"] == "a1"


@pytest.mark.parametrize("how", ["worker_lost", "session_busy", "stopped"])
async def test_the_turn_after_a_batch_of_test_writes_is_not_lost(db_session, how: str):
    """批次执行完、交回它的那一轮没开就断了：能重来的重来，被停掉的停下等人，不停在「正在执行」。"""
    _, row, first, _, _, _ = await _started(db_session)
    first.status = "succeeded"
    row.status = "waiting"
    row.waiting_on = {"kind": service.WRITING, "human_text": "平台正在测试系统里执行"}
    turn = Task(
        bot_id=first.bot_id,
        kind="chat",
        user_id=first.user_id,
        session_key=first.session_key,
        dedupe_key="written",
        payload={**first.payload, systems_confirm.RESULT_KEY: "第 1 项已执行成功"},
    )
    db_session.add(turn)
    await db_session.commit()
    now = utcnow()
    if how == "worker_lost":
        now = await _reap(db_session, turn)
    else:
        turn.status = "failed"
        turn.cancel_requested_at = now if how == "stopped" else None
        await recover.lost(
            db_session,
            turn,
            error_code=None if how == "stopped" else how,
            reason="没跑成",
            now=now,
            base_url=BASE,
        )
        await db_session.commit()
    row = await _fresh(db_session, row)
    if how == "stopped":
        assert row.waiting_on["kind"] == "human" and row.ask is not None
        return
    assert row.waiting_on["kind"] == wakeups.RETRY and row.waiting_on["turns"] == [turn.id]
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (again,) = await _queued(db_session, row)
    note = again.payload["work_note"]
    assert "第 1 项已执行成功" in note and "不要重做" in note


# ---- 转给人、暂停 ---------------------


async def test_what_he_said_before_a_handover_reaches_the_ai_later(db_session, monkeypatch):
    """那一轮断了还没重来，整件事转给了人：他点「交给 AI 接着做」时，之前说的话一起交出去。"""
    lead, _, alice, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    await _reap(db_session, await _begin(db_session, row, keep=True))
    row = await _fresh(db_session, row)
    await _hand_over(db_session, row, alice, bob, mode="whole", children="keep")
    assert all(turn.cancel_requested_at for turn in await _queued(db_session, row))
    await _answer(db_session, row, bob, service.TRY_AI)
    (turn,) = [t for t in await _queued(db_session, row) if t.cancel_requested_at is None]
    note = turn.payload["work_note"]
    assert SAID in note and turns.KEPT_HEAD.strip() in note


async def test_a_paused_task_only_answers_the_person_on_its_card(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s)
    s.row.waiting_on = waits.keep(s.row, {"kind": "paused", "human_text": "暂停了"})
    turn = await _latest_turn(s.db, s.row)
    told = await _opens(s, turn, speaker=s.bob)
    assert "还暂停着" in told and "卡已经收回" not in told and "卡还有效" not in told
    assert s.row.ask["id"] == ask_id
