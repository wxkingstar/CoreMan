"""停下、转交、断了的时候两件事都要成立：想停的停得下来，有了的结果有人交给它。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent, WorkTaskMessage
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    control,
    flow,
    handover,
    later,
    progress,
    reach,
    recover,
    results,
    retest,
    service,
    sources,
    stop,
    tools,
    waits,
)
from coreman.runtime.worker import work_task_control_cards
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_carry import SAND, _case
from tests.integration.test_work_task_control import _click as _control
from tests.integration.test_work_task_events_and_flow import _handed_back, _taken_over
from tests.integration.test_work_task_github_hooks import _latest_turn, _message, _turns
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_reach import _tick as _reach
from tests.integration.test_work_task_reach import _unseen
from tests.integration.test_work_task_results import REPORT, _done_with, _ready, _runs
from tests.integration.test_work_task_retest import _retests, _shipping
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_waits import _call, _ends, _opens, _speaks
from tests.integration.test_work_task_waits_handed_back import (
    CIPHER,
    _answer,
    _asks,
    _child,
    _employee,
    _notes,
    _settles,
    _view,
)

FAILED = "合并没成功：有冲突"


# ---- 直接派给员工的事：没有巡检兜底，那一轮怎么结束都要交回 ----------------------------------


@pytest.mark.parametrize("how", ["said", "error", "stopped", "lost", "lost_stopped"])
async def test_a_direct_task_is_told_however_its_turn_ends(db_session, monkeypatch, how):
    """它停着等合并卡，暂停、继续之后又跑起一轮，这时合并没成：那一轮说完、出错、被人停掉、断了，
    都要把结果交回它。"""
    case = await _employee(db_session, monkeypatch)
    db, row, s = db_session, case.row, _view(case)
    s.cipher = CIPHER
    question = await _asks(case)
    await _click(db, question, case.bob, "ship_ok")
    await _finish_runs(db, row)
    row.status, row.waiting_on = "waiting", waits.shape({"codes": [question.code]})
    row.waiting_on = waits.keep(row, {"kind": "paused", "human_text": "暂停了"})
    await db.commit()
    await control.resume(db, row, case.bob, case.lead, where="任务页")
    await db.commit()
    turn = await _latest_turn(db, row)
    await _opens(s, turn, speaker=case.bob)
    turn.status = "running"
    await db.commit()
    before = question.status
    question.status, question.summary = "done", FAILED
    await _settles(case, question, before)
    stopped = how in ("stopped", "lost_stopped")
    turn.cancel_requested_at = utcnow() if stopped else None
    if how.startswith("lost"):
        turn.status = "failed"
        await recover.lost(
            db,
            turn,
            error_code=None if stopped else "agent_error",
            reason="没跑成",
            now=utcnow(),
            base_url=BASE,
        )
        await db.commit()
    elif how == "said":
        await _ends(s, turn, "好的。")
    else:
        code = {"error_code": "agent_error"} if how == "error" else {}
        await _ends(s, turn, "", log_status=how, **code)
    assert "".join(await _notes(db, row)).count(FAILED) == 1


async def _kid(case, number: int):
    child = await _child(case)
    child.code = f"T-{number}"
    await case.db.commit()
    return child


async def _stopped(s, turn, how: str) -> None:
    """带着结果的这一轮被人停掉：正常收尾的、断了没走收尾的、还没开始的。"""
    turn = await s.db.merge(turn)
    if how != "unstarted":
        await _opens(s, turn, speaker=s.bob)
    turn.status, turn.cancel_requested_at = "running", utcnow()
    await s.db.commit()
    if how == "settled":
        await _ends(s, turn, "", log_status="stopped")
    turn.status = "cancelled"
    if how != "settled":
        await recover.lost(s.db, turn, error_code=None, reason="停了", now=utcnow(), base_url=BASE)
    await s.db.commit()
    await s.db.refresh(s.row)


@pytest.mark.parametrize("how", ["settled", "lost", "unstarted"])
@pytest.mark.parametrize("first", ["child", "merge"])
async def test_stopping_a_direct_task_stops_it(db_session, monkeypatch, how, first):
    """它在等两样，先有结果的那一样交给它的那一轮被人停掉：不马上又叫起来，结果存着，和后一样一起
    交。"""
    case = await _employee(db_session, monkeypatch)
    db, row, s = db_session, case.row, _view(case)
    s.cipher, s.bob = CIPHER, case.bob
    later_one = await _kid(case, 902)
    if first == "merge":
        done = await _asks(case)
        await _click(db, done, case.bob, "ship_ok")
    else:
        done = await _kid(case, 901)
    await _finish_runs(db, row)
    codes = [done.code, later_one.code]
    row.status, row.waiting_on = "waiting", waits.shape({"codes": codes, "wake_on": "any"})
    await db.commit()
    before = done.status
    done.status, done.summary = "done", FAILED
    await _settles(case, done, before)
    (turn,) = await _turns(db, row)
    assert FAILED in turn.payload["work_note"]
    await _stopped(s, turn, how)
    assert await _turns(db, row) == [] and results.stored(row) == [done.code]
    assert row.waiting_on["kind"] == "human" and row.waiting_on["codes"] == [later_one.code]
    before = later_one.status
    later_one.status, later_one.summary = "done", "都改好了"
    await _settles(case, later_one, before)
    (turn,) = await _turns(db, row)
    assert FAILED in turn.payload["work_note"] and "都改好了" in turn.payload["work_note"]


async def test_a_result_that_came_during_the_stopped_turn_is_still_told(db_session, monkeypatch):
    """带着前一样结果的那一轮跑着时后一样也有了结果：停掉后交一次，两样都带上；再停就停住了。"""
    case = await _employee(db_session, monkeypatch)
    db, row, s = db_session, case.row, _view(case)
    s.cipher, s.bob = CIPHER, case.bob
    one, two = await _kid(case, 901), await _kid(case, 902)
    await _finish_runs(db, row)
    row.status, row.waiting_on = (
        "waiting",
        waits.shape({"codes": [one.code, two.code], "wake_on": "any"}),
    )
    await db.commit()
    one.status, one.summary = "done", "文档好了"
    await _settles(case, one, "in_progress")
    (turn,) = await _turns(db, row)
    await _opens(s, turn, speaker=case.bob)
    turn.status, turn.cancel_requested_at = "running", utcnow()
    two.status, two.summary = "done", "页面好了"
    await _settles(case, two, "in_progress")
    await _ends(s, turn, "", log_status="stopped")
    turn.status = "cancelled"
    await db.commit()
    (turn,) = await _turns(db, row)
    note = turn.payload["work_note"]
    assert note.count("文档好了") == note.count("页面好了") == 1
    await _stopped(s, turn, "settled")
    assert await _turns(db, row) == [] and len(results.stored(row)) == 2


# ---- 牵头的 ------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["stopped", "error", "reassigned"])
async def test_an_answer_is_not_lost_with_the_turn_that_brought_it(db_session, monkeypatch, how):
    """它问人的、合并卡发布卡的编号是 T-12-Q1 这样：带着答复的那一轮没做成，答复照样留给下一轮。"""
    s = await _ready(db_session, monkeypatch, "A")
    s.turn = await _runs(s)
    asked = await _call(
        s,
        "ask_human",
        question="用哪个口径",
        options=["按天", "按周"],
        context="两种都行，影响报表",
        must="unsure",
        to_user_id=str(s.alice.id),
    )
    question = await s.db.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    await _call(s, "wait_for")
    await _ends(s, s.turn, "问了。")
    await _finish_runs(s.db, s.row)
    await _answer(s.db, question, s.alice, question.ask["options"][0]["key"])
    await s.db.refresh(s.row)
    (turn,) = await _turns(s.db, s.row)
    assert "按天" in turn.payload["work_note"]
    await _opens(s, turn)
    if how == "reassigned":
        await stop.stop_turns(s.db, s.row, "换人")
        await s.db.commit()
        assert results.stored(s.row) == [question.code]
        return
    turn.cancel_requested_at = utcnow() if how == "stopped" else None
    code = {"error_code": "agent_error"} if how == "error" else {}
    await _ends(s, turn, "", log_status=how, **code)
    await _speaks(s, "接着做吧")
    (turn,) = await _turns(s.db, s.row)
    assert "按天" in turn.payload["work_note"]


async def _sticks(s, child) -> None:
    service.stuck(child, "缺权限", handler=None, candidates=[])
    await flow.settle(
        s.db,
        child,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await s.db.commit()
    await s.db.refresh(s.row)


async def test_waiting_for_either_is_kept_after_both_were_stuck(db_session, monkeypatch):
    """它写明有一件有结果就叫。两件都卡住、一起交回过，它回了一句、没再说在等：接着做之后，先做完
    的那件马上交，不等另一件。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, s.row)
    await _speaks(s, "进展怎么样")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    for child in s.children:
        await _sticks(s, child)
    await _ends(s, turn, "都在做。")
    (back,) = await _turns(s.db, s.row)
    await _opens(s, back)
    await _ends(s, back, "两件都在等人开权限。")
    assert waits.current(s.row)["wake_on"] == "any"
    for child in s.children:
        child.status, child.ask, child.waiting_on = "in_progress", None, None
        service.add_event(s.db, child, kind="started", actor_type="bot", actor_id=None)
    await s.db.commit()
    await _done_with(s, s.children[0], REPORT)
    (told,) = await _turns(s.db, s.row)
    assert REPORT in told.payload["work_note"]


async def test_a_result_it_read_while_paused_is_still_handed_over(db_session, monkeypatch):
    """暂停着，有人问进展，它查了那件子任务、答了一句：没有接着推，继续后照样带上结果。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    assert await _control(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await _done_with(s, s.children[0], REPORT)
    before = dict(s.row.waiting_on)
    event = await _message(s.db, s.row, s.lead, timedelta())
    session_key = work_session_key(s.row.code)
    await tasks.enqueue(
        s.db,
        tasks.NewTask(
            bot_id=s.lead.id,
            kind="chat",
            user_id=s.alice.id,
            inbound_event_id=event.id,
            session_key=session_key,
            dedupe_key="asks-while-paused",
            payload={"platform_user_id": "ou_alice", "bot_key": s.lead.bot_key},
        ),
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    intake = SimpleNamespace(
        model=None,
        session_key=session_key,
        bot=s.lead,
        speaker=SimpleNamespace(user_id=s.alice.id, display_name="alice"),
        chat_type="group",
        text="进展怎么样了",
        inbound=event,
    )
    ctx = SimpleNamespace(
        work_choice=None, task=turn, public_base_url=BASE, work_board={}, cipher=s.cipher
    )
    await work.note(s.db, ctx, intake)
    await work.mark_started(s.db, ctx, intake)
    turn.status = "running"
    await s.db.commit()
    who = tools.Capability(turn.id, s.lead.id, None, "chat")
    read = await tools.get_task(s.db, s.lead, who, {"code": s.children[0].code})
    assert REPORT in str(read)
    await s.db.commit()
    await _ends(s, turn, "A 做完了，B 还在做。这件事暂停着。")
    assert s.row.waiting_on == before and results.stored(s.row) == [s.children[0].code]
    assert await _control(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (turn,) = await _turns(s.db, s.row)
    assert REPORT in turn.payload["work_note"]


async def test_results_while_a_person_was_in_charge_come_with_the_first_turn(
    db_session, monkeypatch
):
    """转给人负责的这段时间里做完的，他交回 AI 时一起带上，不用它自己去翻。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _taken_over(s)
    await _done_with(s, s.children[0], REPORT)
    await _handed_back(s)
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_note"].count(REPORT) == 1


# ---- 它停着等人填表：平台要告诉它的先等着 ------------------------------------------------------

FORM = {"kind": "human", "credential": ["X"], "human_text": "等 bob 填写凭证"}


async def test_asking_for_a_tester_does_not_wash_away_the_form(db_session, monkeypatch):
    case, question = await _shipping(db_session, monkeypatch, tester=False)
    await _finish_runs(db_session, case.row)
    case.row.status, case.row.waiting_on = "waiting", dict(FORM)
    await db_session.commit()
    before = len(await _notes(db_session, case.row))
    assert not await retest._tell_lead(db_session, question, "没人可派", again=False)
    assert case.row.waiting_on == FORM and len(await _notes(db_session, case.row)) == before
    # 他填完了，再来就说得上。
    case.row.status, case.row.waiting_on = "waiting", waits.shape({"codes": [question.code]})
    await db_session.commit()
    assert await retest._tell_lead(db_session, question, "没人可派", again=False)


async def test_an_unreachable_person_is_told_once_the_form_is_filled(db_session, monkeypatch):
    row, (question,), woken = await _unseen(db_session, monkeypatch, "问一")
    codes, row.waiting_on = row.waiting_on, dict(FORM)
    await db_session.commit()
    await _reach(db_session)
    await db_session.refresh(row)
    assert row.waiting_on == FORM and await woken() == []
    row.waiting_on = codes
    await db_session.commit()
    await reach.tick(db_session, utcnow() + timedelta(hours=1), BASE)
    await db_session.commit()
    (told,) = await woken()
    assert question.code in told.payload["work_note"]


async def test_a_changed_answer_does_not_wash_away_the_form(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A")
    s.row.status, s.row.waiting_on = "waiting", dict(FORM)
    await s.db.commit()
    await flow.hand_back_changed(s.db, s.children[0], s.bob, "口径改成按天")
    await s.db.commit()
    assert s.row.waiting_on == FORM and await _turns(s.db, s.row) == []


# ---- 点过同意、平台还没动手的：随时可以不做了 --------------------------------------------------


@pytest.mark.parametrize("paused", [False, True])
async def test_calling_it_off_during_the_retest(db_session, monkeypatch, paused):
    """合并好了、在复测，通过就自动上线：他说不上了，整件取消得掉，之后也不会上线。"""
    case, question = await _shipping(db_session, monkeypatch)
    (child,) = await _retests(case, question)
    assert question.waiting_on["steps"][0]["do"] == "verify"
    if paused:
        case.row.status = "waiting"
        case.row.waiting_on = {"kind": "paused", "human_text": "bob暂停了"}
        await db_session.commit()
        await case.tick(10)
        assert "paused" in question.waiting_on
    before = case.row.status
    await service.cancel(db_session, case.row, case.bob, "先不上了", BASE)
    await flow.settle(
        db_session,
        case.row,
        before_ask=None,
        before_status=before,
        actor_id=case.bob.id,
        base_url=BASE,
    )
    await db_session.commit()
    await case.tick(20)
    for one in (question, child):
        await db_session.refresh(one)
    assert question.status == child.status == "cancelled"
    assert not case.github.sent("/dispatches")


async def test_calling_off_the_ship_itself_says_how_far_it_got(db_session, monkeypatch):
    """在任务页取消的就是点过同意的那一件：记下没做哪几步，告诉点同意的 bob。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pr.update(mergeable=None, mergeable_state="unknown")  # GitHub 还没算出来
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert progress.shipping(question)
    case.alice.role = "platform_admin"
    await service.cancel(db_session, question, case.alice, "这周不发", BASE)
    await db_session.commit()
    event = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    assert "没做的不做了：合并、发布到 sand" in event.agent_detail["platform"]
    (told,) = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("%:dropped:%"))
    )
    assert told.target == {"user_id": "ou_bob"} and "没做的不做了" in str(told.payload["card"])
    await case.tick(20)
    assert question.status == "cancelled" and not case.github.pr["merged"]


async def _paused(case) -> None:
    case.row.status = "waiting"
    case.row.waiting_on = {"kind": "paused", "human_text": "bob暂停了"}
    await case.db.commit()
    await case.tick(10)


@pytest.mark.parametrize("children", ["stop", "keep"])
async def test_handing_over_a_paused_goal(db_session, monkeypatch, children):
    """暂停着、点过同意的还在等复测，整件转给人：选了停掉下面的照转，之后不会上线；选继续的会让它
    自己接着上线，先不转。"""
    case, question = await _shipping(db_session, monkeypatch)
    await _retests(case, question)
    await _paused(case)
    to = service.Assignee("human", case.alice.id)
    took = handover.hand_over(
        db_session, case.row, case.bob, to, mode="whole", children=children, base_url=BASE
    )
    if children == "keep":
        with pytest.raises(service.WorkTaskError, match="继续推进"):
            await took
        return
    await took
    await db_session.commit()
    await case.tick(20)
    await db_session.refresh(question)
    assert case.row.assignee_user_id == case.alice.id and question.status == "cancelled"
    assert not case.github.sent("/dispatches")


async def test_calling_off_a_merge_github_already_has(db_session, monkeypatch):
    """合并请求已经交给 GitHub、还没合上时暂停、取消：写明它可能还会合上，不说成没做。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pr.update(mergeable=None, mergeable_state="unknown")
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    memo = {**question.waiting_on["memo"], "submitted": utcnow().isoformat()}
    question.waiting_on = {**question.waiting_on, "memo": memo}
    await db_session.commit()
    await _paused(case)
    await service.cancel(db_session, question, case.bob, "不做了", BASE)
    event = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.kind == "cancelled"
        )
    )
    said = event.agent_detail["platform"]
    assert "合并请求已经提交" in said and "可能还会合上" in said
    assert said.endswith("没做的不做了：发布到 sand")


# ---- 依据的消息撤回了 --------------------------------------------------------------------------


@pytest.mark.parametrize("merging", [False, True])
async def test_dropping_after_a_recall(db_session, monkeypatch, merging):
    """平台先暂停、问他还做不做，他选「不做了」：在等复测的一起放下；正好在合并的说明没取消成，
    那张卡照旧能再点。"""
    case, question = await _shipping(db_session, monkeypatch)
    row = case.row
    mark = WorkTaskMessage(
        work_task_id=row.id,
        bot_id=case.lead.id,
        chat_id="oc_x",
        message_id="om_1",
        state="asked",
        content="x",
        alive_at=utcnow(),
        checked_at=utcnow(),
    )
    db_session.add(mark)
    row.status = "waiting"
    row.waiting_on = {"kind": "paused", "by": sources.RECALL_KIND, "human_text": "原消息已撤回"}
    if merging:
        step = {"do": "merge", "card": {}}
        now = utcnow().isoformat()
        question.waiting_on = {**question.waiting_on, "steps": [step], "claimed_at": now}
    await db_session.commit()
    ctx = SimpleNamespace(public_base_url=BASE)
    out = await work_task_control_cards._after_recall(
        db_session, ctx, row, case.bob, sources.CHOICE_DROP
    )
    await db_session.commit()
    if merging:
        assert out == "work_task_drop_failed" and mark.state == "asked"
        assert progress.is_paused(row) and row.waiting_on["by"] == sources.RECALL_KIND
        assert "没能取消" in row.waiting_on["human_text"]
    else:
        assert out == "work_task_dropped_after_recall" and mark.state == "settled"
        assert row.status == "cancelled"
        # 等着的那次上线、替它复测的那件一起取消，之后平台也不再接着做。
        (check,) = await _retests(case, question)
        await db_session.refresh(question)
        assert (question.status, check.status) == ("cancelled", "cancelled")
        await case.tick(20)
        assert not case.github.sent("/dispatches")


async def test_a_ship_left_open_under_a_cancelled_task_stops(db_session, monkeypatch):
    """整件事已经取消，下面点过同意的那次却没一起放下：平台不合并、不发布，停下。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pr.update(mergeable=None, mergeable_state="unknown")
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.row.status, case.row.waiting_on = "cancelled", None
    await db_session.commit()
    case.github.pr.update(mergeable=True, mergeable_state="clean")
    await case.tick(20)
    await db_session.refresh(question)
    assert not case.github.pr["merged"] and not case.github.sent("/dispatches")
    assert not progress.shipping(question)


async def test_words_kept_for_later_are_not_mistaken_for_a_turn(db_session, monkeypatch):
    """`turn` 只记回合的编号：撤回时按它去找那一轮，上一个版本的进程也这样读。"""
    s = await _ready(db_session, monkeypatch, "A")
    later.keep(s.row, "note:1", "原来的话")
    later.keep(s.row, "note:1", "换成这句")
    (kept,) = s.row.delivery["github_wake"]
    assert kept["said"] == "note:1" and "turn" not in kept and "换成这句" in kept["note"]
