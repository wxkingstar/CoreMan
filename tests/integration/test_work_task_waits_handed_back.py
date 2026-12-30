"""几样东西同时在等时，谁有了结果都要交回：合并发布、子任务、没答的卡、测试系统的写操作，一样都不能
因为别的事叫起来一轮、任务转给了人而丢掉。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import InteractionState, Task, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.systems_catalog import work_writes
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    control,
    feishu_access,
    flow,
    recover,
    results,
    retest,
    service,
    turns,
    waits,
    wakeups,
)
from tests.integration.test_work_task_approval import _answer
from tests.integration.test_work_task_direct_ship import DELIVERED, _asks, _direct, _done
from tests.integration.test_work_task_github_hooks import _latest_turn, _turns
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_handover import _hand_over
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_reach import _tick as _reach
from tests.integration.test_work_task_reach import _unseen
from tests.integration.test_work_task_recover import SAID, _asked, _begin, _lead_waits, _reap
from tests.integration.test_work_task_retest import _shipping
from tests.integration.test_work_task_ship import _click
from tests.integration.test_work_task_ship_github import CIPHER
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
from tests.integration.test_work_task_waits import _child as _led_child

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


async def _employee(db, monkeypatch) -> SimpleNamespace:
    """直接派给普通员工（不是调度员）的事。"""
    case = await _direct(db, monkeypatch)
    case.lead.group_role = "member"
    await db.commit()
    return case


async def _child(case, *more: str) -> WorkTask:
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
    case.db.add(child)
    kept = {"codes": [child.code, *more], "wake_on": "any"}
    case.row.waiting_on = {waits.KEPT: waits.shape(kept)}
    await case.db.commit()
    return child


def _asks_approval(row: WorkTask, user) -> None:
    row.ask = {
        "id": "a1",
        "kind": "approve",
        "holds": True,
        "question": "把旧接口删掉？",
        "action": "把旧接口删掉",
        "to_user_id": str(user.id),
        "options": [],
    }
    service.wait_on_ask(row)


async def _history(db, row: WorkTask) -> str:
    found = await db.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == row.id)
    )
    return "\n".join(text or "" for text in found)


async def _settles(case, child: WorkTask, before_status: str) -> None:
    await flow.settle(
        case.db, child, before_ask=None, before_status=before_status, actor_id=None, base_url=BASE
    )
    await case.db.commit()


async def _merge_failed_meanwhile(case) -> tuple[SimpleNamespace, Task, WorkTask, str]:
    """暂停着时合并失败了，先记着；他点了继续推进。返回接着跑的那一轮和它看到的说明。"""
    row = case.row
    question = await _asks(case)
    await _click(case.db, question, case.bob, "ship_ok")
    await _finish_runs(case.db, row)
    row.status = "waiting"
    row.waiting_on = waits.keep(row, {"kind": "paused", "human_text": "暂停了"})
    await case.db.commit()
    before = question.status
    question.status, question.summary = "done", "合并失败：有冲突"
    await _settles(case, question, before)
    await control.resume(case.db, row, case.bob, case.lead, where="任务页")
    await case.db.commit()
    turn = await _latest_turn(case.db, row)
    s = _view(case)
    s.cipher = CIPHER
    return s, turn, question, await _opens(s, turn, speaker=case.bob)


async def test_a_child_sent_back_to_work_is_not_a_result_any_more(db_session, monkeypatch):
    """暂停期间卡住过、又重新开工的子任务：说要等时不当成已经有结果，照旧等齐。"""
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    first, second = await _led_child(s, "第一件"), await _led_child(s, "第二件")
    codes = [first.code, second.code]
    s.row.waiting_on = {waits.KEPT: waits.shape({"codes": codes})}
    s.row.delivery = {**(s.row.delivery or {}), results.UNSEEN: [first.code]}
    await s.db.commit()
    # 先建的那件后来又改过：数据库里它排到了后面，等的顺序仍按建的先后。
    for _ in range(2):
        await s.db.execute(
            update(WorkTask)
            .where(WorkTask.id == first.id)
            .values(created_at=WorkTask.created_at + timedelta(seconds=1))
        )
    await s.db.commit()
    out = await _use(s.db, s.row, s.lead, s.turn, "wait_for", {"wake_on": "all"})
    assert "已经有结果" not in out["next"]
    left = waits.current(s.row)
    assert left["codes"] == codes and left.get("wake_on") != "any"


async def test_a_result_it_has_not_seen_is_shown_before_the_delivery(db_session, monkeypatch):
    case = await _employee(db_session, monkeypatch)
    s, turn, question, told = await _merge_failed_meanwhile(case)
    # 开轮时就说明已经有结果，不写成没等到。
    assert f"{question.code} 有了结果" in told and "没有等到" not in told
    out = await _use(db_session, case.row, case.lead, turn, "submit_result", DELIVERED)
    assert out["error"] == "unseen_results" and "合并失败" in out["message"]
    # 这一轮断了重来，经过里也看得到。
    assert "合并失败" in await _history(db_session, case.row)
    # 看过了，同一轮就能交付。
    out = await _use(db_session, case.row, case.lead, turn, "submit_result", DELIVERED)
    assert out.get("ok"), out
    await _ends(s, turn, "交付了。")
    assert case.row.status == "review" and case.row.waiting_on is None


async def test_a_delivery_put_off_after_seeing_the_result_is_not_a_delivery(
    db_session, monkeypatch
):
    """看了结果决定先不交付，只回了一句：不算做完，带着结果再叫它一轮；那一轮再定。"""
    case = await _employee(db_session, monkeypatch)
    s, turn, _, _ = await _merge_failed_meanwhile(case)
    out = await _use(db_session, case.row, case.lead, turn, "submit_result", DELIVERED)
    assert out["error"] == "unseen_results"
    await _use(db_session, case.row, case.lead, turn, "wait_for", {})
    await _ends(s, turn, "合并有冲突，先不交付。")
    assert case.row.status == "waiting" and case.row.waiting_on["kind"] == "queue"
    again = await _latest_turn(db_session, case.row)
    assert again.id != turn.id and "合并失败" in again.payload["work_note"]
    # 只多叫一轮，不来回叫。
    await _opens(s, again, speaker=case.bob)
    await _ends(s, again, "冲突解决了。")
    assert case.row.status == "review"


@pytest.mark.parametrize("more", ["child", "approval"])
async def test_a_result_is_shown_even_if_it_waits_for_something_else(
    db_session, monkeypatch, more: str
):
    """还有一件没结果（等齐才叫），或正等人批准：要交付也当场给它看，不来回叫它先结束这一轮。"""
    case = await _employee(db_session, monkeypatch)
    row, s = case.row, _view(case)
    child = await _child(case, "T-SLOW")
    child.status, child.summary = "done", "改好了页面"
    row.waiting_on = {waits.KEPT: waits.shape({"codes": ["T-SUB", "T-SLOW"], "ci": CI8})}
    if more == "approval":
        _asks_approval(row, case.bob)
    await db_session.commit()
    out = await _use(db_session, row, case.lead, case.turn, "submit_result", DELIVERED)
    assert "改好了页面" in out["message"] and waits.current(row)["codes"] == ["T-SLOW"]
    assert waits.current(row)["ci"] == CI8
    assert (await _use(db_session, row, case.lead, case.turn, "submit_result", DELIVERED))["ok"]
    await _finish_runs(db_session, row)
    await _ends(s, case.turn, "交付了。")
    assert row.status == "review"


@pytest.mark.parametrize("more", ["nothing", "approval"])
async def test_a_result_it_has_not_seen_is_handed_back_if_it_only_says_done(
    db_session, monkeypatch, more: str
):
    """只在回复里写了完成：先交回；在等的 CI、没点的批准卡都还在。"""
    case = await _employee(db_session, monkeypatch)
    row = case.row
    child = await _child(case)
    child.status, child.summary = "done", "改好了页面"
    row.waiting_on = {waits.KEPT: waits.shape({"codes": ["T-SUB"], "ci": CI8})}
    if more == "approval":
        _asks_approval(row, case.bob)
    await db_session.commit()
    await _finish_runs(db_session, row)
    await _ends(_view(case), case.turn, f"{row.code} 完成：改好了")
    assert "改好了页面" in "".join(await _notes(db_session, row))
    assert row.status == "waiting" and waits.current(row)["ci"] == CI8
    if more == "approval":
        assert service.holds(row) and row.waiting_on[waits.KEPT]["ci"] == CI8


@pytest.mark.parametrize("ending", ["said", "wait_for"])
async def test_an_answer_that_comes_while_a_lead_waits_to_retry_is_not_lost(
    db_session, monkeypatch, ending: str
):
    """牵头的手里有卡，又问了一个人、还没说要等就断了，停在等重来：他答了先记着，之后交回。"""
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    ask_id = await _stuck(s)
    question = await _led_child(s)
    s.row.waiting_on = waits.keep(s.row, {"kind": wakeups.RETRY, "human_text": "等重来"})
    s.row.status = "waiting"
    await s.db.commit()
    question.status, question.summary = "done", "用新口径"
    await flow.settle(
        s.db,
        question,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await s.db.commit()
    assert s.row.waiting_on["kind"] == wakeups.RETRY and results.stored(s.row) == [question.code]
    # 重来的那一轮结束，答案交回；没答的卡还在。
    s.row.waiting_on, s.row.status = waits.keep(s.row, {}), "in_progress"
    await s.db.commit()
    await _finish_runs(s.db, s.row)
    if ending == "wait_for":
        # 还派着别的没做完，要等齐：有了的答案不跟着压着。
        slow = await _led_child(s, "慢的那件")
        out = await _use(s.db, s.row, s.lead, s.turn, "wait_for", {"wake_on": "all"})
        assert question.code in out["next"]
    await _ends(s, s.turn, "接上了。")
    if ending == "wait_for":
        # 其余的仍按它说的等齐，不变成有一件就叫。
        left = waits.current(s.row)
        assert left["codes"] == [slow.code] and left.get("wake_on") != "any"
        assert results.HAND_NOW not in (s.row.delivery or {})
    assert "用新口径" in "".join(await _notes(s.db, s.row))
    assert s.row.ask["id"] == ask_id and waits.card(s.row)


@pytest.mark.parametrize("how", ["approval", "feishu"])
async def test_a_result_it_has_not_seen_survives_waiting_for_someone(
    db_session, monkeypatch, how: str
):
    case = await _employee(db_session, monkeypatch)
    s, turn, question, _ = await _merge_failed_meanwhile(case)
    if how == "approval":
        args = {"what": "等权限"}
        out = await _use(db_session, case.row, case.lead, turn, "wait_for_approval", args)
        assert out.get("ok")
    else:
        grant = SimpleNamespace(id=uuid.uuid4(), user_id=case.bob.id)
        feishu_access.park(case.row, grant, case.bob)
        await db_session.commit()
    await _ends(s, turn, "等着。")
    assert case.row.waiting_on["kind"] in (service.APPROVAL, feishu_access.WAITING_KIND)
    assert waits.current(case.row)["codes"] == [question.code]


@pytest.mark.parametrize("waiting", [wakeups.RETRY, "quota", service.WRITING])
async def test_a_card_out_does_not_wake_a_task_that_waits_for_its_quota(
    db_session, monkeypatch, waiting: str
):
    """手里有卡、又停在等重来或等平台写完：有了结果先记着，不叫起来白跑、占掉能重来的次数。"""
    case = await _employee(db_session, monkeypatch)
    row = case.row
    question = await _asks(case)
    await _click(db_session, question, case.bob, "ship_ok")
    await _finish_runs(db_session, row)
    service.stuck(row, "要人定用哪个域名", handler=case.alice, candidates=[])
    row.waiting_on = waits.keep(row, {"kind": waiting, "human_text": "x"})
    await db_session.commit()
    before = question.status
    question.status, question.summary = "done", "已合并"
    await _settles(case, question, before)
    assert row.waiting_on["kind"] == waiting and waits.card(row)
    assert waits.current(row)["codes"] == [question.code] and await case.note() == ""


@pytest.mark.parametrize("said", ["待确认：合并 PR #7 到默认分支", "完成：改好了", ""])
async def test_a_child_that_got_stuck_meanwhile_is_handed_back(db_session, monkeypatch, said: str):
    """这一轮跑着时在等的子任务卡住了（不是做完）：收尾改成等合并卡时照样交回。"""
    case = await _employee(db_session, monkeypatch)
    child = await _child(case, (await _asks(case)).code)
    service.stuck(child, "缺少设计稿", handler=case.bob, candidates=[])
    await _settles(case, child, "in_progress")
    await _finish_runs(db_session, case.row)
    await _ends(_view(case), case.turn, f"{case.row.code} {said}" if said else "看过了。")
    assert "缺少设计稿" in "".join(await _notes(db_session, case.row))


@pytest.mark.parametrize("ending", ["stuck", "error"])
async def test_a_child_that_finished_is_handed_back_after_a_failed_turn(
    db_session, monkeypatch, ending: str
):
    case = await _employee(db_session, monkeypatch)
    child = await _child(case)
    child.status, child.summary = "done", "改好了页面"
    await _settles(case, child, "in_progress")
    await _finish_runs(db_session, case.row)
    if ending == "stuck":
        await _ends(_view(case), case.turn, f"{case.row.code} 卡住了：要人定域名")
    else:
        await _ends(
            _view(case), case.turn, "执行出错", log_status="error", error_code="agent_error"
        )
    assert "改好了页面" in "".join(await _notes(db_session, case.row))
    assert waits.card(case.row)


async def test_what_it_cancelled_itself_is_not_waited_for(db_session, monkeypatch):
    case = await _employee(db_session, monkeypatch)
    question = await _asks(case)
    kept = {"codes": [question.code, "T-X"], "wake_on": "any"}
    case.row.waiting_on = {waits.KEPT: waits.shape(kept)}
    await db_session.commit()
    args = {"code": question.code, "reason": "换一张新的"}
    out = await _use(db_session, case.row, case.lead, case.turn, "cancel_task", args)
    assert out.get("ok"), out
    assert waits.current(case.row)["codes"] == ["T-X"]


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


async def test_a_turn_in_between_does_not_finish_the_task_while_the_platform_writes(
    db_session, monkeypatch
):
    """平台还在写时他答了卡：那一轮只回了一句，不算做完，剩下的照样写完、交回来。"""
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.requester_bot_id, s.row.requester_user_id = None, s.alice.id
    ask_id = await _stuck(s)
    await _writes_directly(s, turn, monkeypatch)
    batch = InteractionState(
        bot_id=turn.bot_id,
        kind="systems_batch",
        scope_key=str(turn.id),
        status="submitted",
        state={"direct": True, "origin_task_id": turn.id},
        expires_at=utcnow() + timedelta(hours=1),
    )
    s.db.add(batch)
    await s.db.commit()
    await _answers(s, s.bob, ask_id)
    answered = await _latest_turn(s.db, s.row)
    assert "一批写操作" in await _opens(s, answered, speaker=s.bob)
    await _ends(s, answered, f"{s.row.code} 完成：域名用 example.com。")
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == service.WRITING
    assert await work_writes.moved_on(s.db, turn.id) == ""
    # 写完了就照常能交付。
    batch.state = {**batch.state, "finished_at": utcnow().isoformat()}
    await s.db.commit()
    assert not await work_writes.writing(s.db, s.row)


async def test_a_delivery_while_the_platform_writes_still_waits_for_the_approval(
    db_session, monkeypatch
):
    """等人批准、平台又在写测试系统时交付了：仍写着等他批准，写完也不会停在「正在执行」。"""
    case = await _employee(db_session, monkeypatch)
    row = case.row
    _asks_approval(row, case.bob)
    before = dict(row.waiting_on)
    case.turn.payload = {**(case.turn.payload or {}), "work_task_id": row.id}
    batch = InteractionState(
        bot_id=case.turn.bot_id,
        kind="systems_batch",
        scope_key=str(case.turn.id),
        status="submitted",
        state={"direct": True, "origin_task_id": case.turn.id},
        expires_at=None,
    )
    db_session.add(batch)
    await db_session.commit()
    assert (await _use(db_session, row, case.lead, case.turn, "submit_result", DELIVERED))["ok"]
    await _finish_runs(db_session, row)
    await _ends(_view(case), case.turn, "交付了。")
    assert row.status == "waiting" and row.waiting_on == before and row.ask["id"] == "a1"


async def test_writing_while_waiting_for_approval_still_waits_for_the_approval(
    db_session, monkeypatch
):
    """在等人批准时插进来的一轮写了测试系统：仍写着等他点，不会一直停在「正在执行」。"""
    _webhook(monkeypatch)
    s = await _lead(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    _asks_approval(s.row, s.bob)
    await s.db.commit()
    before = dict(s.row.waiting_on)
    await _writes_directly(s, turn, monkeypatch)
    assert s.row.status == "waiting" and s.row.waiting_on == before
    assert s.row.ask["id"] == "a1"


async def test_a_batch_whose_turn_was_lost_is_said_not_to_have_run(db_session):
    """提交了一批、还没收尾进程就没了：这一批不会再跑。当场作废，重来的那一轮看到的是实话。"""
    _, row, _, _, _, _ = await _started(db_session)
    turn = await _begin(db_session, row)
    batch = InteractionState(
        bot_id=turn.bot_id,
        kind="systems_batch",
        scope_key=str(turn.id),
        status="open",
        state={"direct": True, "origin_task_id": turn.id, "count": 3},
        expires_at=utcnow() + timedelta(hours=2),
    )
    db_session.add(batch)
    await db_session.commit()
    assert await work_writes.writing(db_session, row)
    await _reap(db_session, turn)
    row = await _fresh(db_session, row)
    await db_session.refresh(batch)
    assert batch.status == "cancelled" and not await work_writes.writing(db_session, row)
    assert "3 项）没有执行" in await _history(db_session, row)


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


async def _both_waited(case) -> tuple[SimpleNamespace, WorkTask, WorkTask]:
    """直接派的员工停着，在等自己派出去的一件和一张合并卡。"""
    s = _view(case)
    s.cipher = CIPHER
    question = await _asks(case)
    child = await _child(case)
    # 编号按真实的样子写：停掉一轮时，靠说明里的编号认出它带着哪几件的结果。
    child.code = "T-901"
    await _finish_runs(case.db, case.row)
    case.row.status = "waiting"
    case.row.waiting_on = waits.shape({"codes": [child.code, question.code], "wake_on": "any"})
    await case.db.commit()
    return s, child, question


@pytest.mark.parametrize("submits", [False, True])
async def test_a_stuck_child_is_handed_back_once_while_the_ship_card_is_open(
    db_session, monkeypatch, submits: bool
):
    """派出去的一件停下等人、交回过了，合并卡还没人点：它交付不了也不反复叫；那件之后真的做完了
    才再交一次。"""
    case = await _employee(db_session, monkeypatch)
    s, child, question = await _both_waited(case)
    row = case.row
    service.stuck(child, "缺权限", handler=None, candidates=[])
    await _settles(case, child, "in_progress")
    (turn,) = await _turns(db_session, row)
    assert "缺权限" in await _opens(s, turn, speaker=case.bob)
    if submits:
        await _use(db_session, row, case.lead, turn, "submit_result", DELIVERED)
    await _ends(s, turn, f"{row.code} 完成：改好了，等合并")
    assert await _turns(db_session, row) == [] and row.status == "waiting"
    assert set(row.waiting_on["codes"]) == {child.code, question.code}
    child.status, child.ask, child.waiting_on = "done", None, None
    child.summary = "有权限了，做好了"
    service.add_event(
        db_session, child, kind="done", actor_type="bot", actor_id=None, human_text="做完了"
    )
    await _settles(case, child, "waiting")
    (again,) = await _turns(db_session, row)
    assert "有权限了，做好了" in again.payload["work_note"]


async def _stopped_with_another_queued(case) -> tuple[SimpleNamespace, Task]:
    """带着子任务结果的一轮跑着时，合并有了结果、另排了一轮；带着结果的那一轮随后被停掉。"""
    s, child, question = await _both_waited(case)
    await _click(case.db, question, case.bob, "ship_ok")
    child.status, child.summary = "done", "页面改好了"
    await _settles(case, child, "in_progress")
    (first,) = await _turns(case.db, case.row)
    assert "页面改好了" in await _opens(s, first, speaker=case.bob)
    before, question.status, question.summary = question.status, "done", "合并没成功：有冲突"
    await _settles(case, question, before)
    first.cancel_requested_at = utcnow()
    await case.db.commit()
    await _ends(s, first, "", log_status="stopped")
    first.status = "cancelled"
    await case.db.commit()
    (queued,) = await _turns(case.db, case.row)
    assert "页面改好了" not in await _opens(s, queued, speaker=case.bob)
    return s, queued


async def test_a_result_put_back_is_shown_before_delivery(db_session, monkeypatch):
    """被停掉的那一轮带着的子任务结果，后面已经排好的那一轮没看到：交付之前先给它看；看完没有
    再交付的，照旧交回它。"""
    case = await _employee(db_session, monkeypatch)
    s, queued = await _stopped_with_another_queued(case)
    row = case.row
    queued.status = "running"
    await db_session.commit()
    out = await _use(db_session, row, case.lead, queued, "submit_result", DELIVERED)
    assert out["error"] == "unseen_results" and "页面改好了" in out["message"]
    await _ends(s, queued, "看过了。")
    assert row.status == "waiting"
    (again,) = await _turns(db_session, row)
    assert "页面改好了" in again.payload["work_note"]


async def test_a_result_put_back_is_handed_over_before_a_spoken_delivery(db_session, monkeypatch):
    """同上，它没用工具、只写了「完成」：先不算，带着结果再叫它一轮。"""
    case = await _employee(db_session, monkeypatch)
    s, queued = await _stopped_with_another_queued(case)
    await _ends(s, queued, f"{case.row.code} 完成：改好了")
    assert case.row.status == "waiting"
    (again,) = await _turns(db_session, case.row)
    assert "页面改好了" in again.payload["work_note"]
