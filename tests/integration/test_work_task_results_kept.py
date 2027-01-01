"""存下的子任务结果、人在子任务上说的话，直到交给一轮且那一轮正常结束才算处理。

这里看几种容易半路丢掉的：它当轮就交付、那一轮被人停掉、说明太长被截断、并进别人的一轮；
以及等审批、等人补充时又来了别的事。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import Task, WorkTask, WorkTaskFeishuGrant, WorkTaskRun
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    feishu_access,
    flow,
    recover,
    service,
    turns,
    wakeups,
)
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import _turns
from tests.integration.test_work_task_no_gaps import _breaks, _redone
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_results import REPORT, WORDS, _notes, _ready, _runs
from tests.integration.test_work_task_waits import (
    BASE,
    _answers,
    _call,
    _child_done,
    _ends,
    _opens,
    _runs_a_turn,
    _speaks,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

B_REPORT = "B 的汇报正文"


async def _settles(s, child: WorkTask) -> None:
    await flow.settle(
        s.db, child, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()


async def _stops(s, turn: Task, *, running: bool, reason: str = "user_stop") -> None:
    assert await tasks.request_cancel(s.db, turn.id, reason)
    await s.db.commit()
    await s.db.refresh(turn)
    if running:
        await _ends(s, turn, "已停止", log_status="stopped")
        return
    await tasks.finish(s.db, turn.id, status="cancelled", error_code=reason)
    await recover.lost(s.db, turn, error_code=None, reason="已停止", now=utcnow(), base_url=BASE)
    await s.db.commit()
    await s.db.refresh(s.row)


# ---- 它当轮就交付 ----------------------------------------


@pytest.mark.parametrize("what", ["result", "words"])
@pytest.mark.parametrize("how", ["tool", "text"])
async def test_it_cannot_deliver_over_what_it_has_not_seen(db_session, monkeypatch, what, how):
    """它跑着时子任务有了结果、有人在子任务上说了话：没看到就交付的，先不算，这些照样交给它。"""
    s = await _ready(db_session, monkeypatch)
    child = s.children[0]
    child.principal_user_id = s.alice.id
    if what == "words":
        child.status = "done"
    s.row.goal_kind, s.row.review_required = "operation", False
    await s.db.commit()
    turn = s.turn = await _runs(s)
    if what == "result":
        await _child_done(s, child)
    else:
        assert await execute.tell_parent(s.db, child, s.alice, WORDS)
        await s.db.commit()
    if how == "tool":
        refused = await _call(s, "submit_result", result="好了", output="o", digest="d", report="r")
        assert refused["error"] == "unseen_results" and child.code in refused["message"]
        # 结果当场给它看；人说的话要以他的身份另起一轮，只说一声。
        assert (REPORT in refused["message"]) == (what == "result")
        await _ends(s, turn, "先看新来的。")
    else:
        await _ends(s, turn, f"{s.row.code} 完成：都好了")
    if what == "result" and how == "tool":
        assert s.row.status == "in_progress"
        assert REPORT not in _notes(await _turns(s.db, s.row))  # 当场看过了，不再交一遍
        return
    assert s.row.status == "waiting"
    (back,) = await _turns(s.db, s.row)
    assert (REPORT if what == "result" else WORDS) in back.payload["work_note"]
    s.turn = back
    await _opens(s, back)
    made = await _call(s, "submit_result", result="好了", output="o", digest="d", report="r")
    assert made.get("ok"), made
    await _ends(s, back, f"{s.row.code} 完成：好了")
    assert s.row.status == "done"


async def test_it_delivers_in_the_same_turn_after_seeing_the_result(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.goal_kind, s.row.review_required = "operation", False
    turn = s.turn = await _runs(s)
    await _child_done(s, s.children[0])
    args = {"result": "好了", "output": "o", "digest": "d", "report": "r"}
    assert "error" in await _call(s, "submit_result", **args)
    assert (await _call(s, "submit_result", **args)).get("ok")
    await _ends(s, turn, f"{s.row.code} 完成：好了")
    assert s.row.status == "done" and await _turns(s.db, s.row) == []


async def test_what_cannot_be_handed_over_does_not_block_the_delivery(db_session, monkeypatch):
    """存着的叫不起来一轮：不能把任务卡在排队里，照常交付。"""
    s = await _ready(db_session, monkeypatch)
    s.row.goal_kind, s.row.review_required = "operation", False
    turn = await _runs(s)
    await _child_done(s, s.children[0])

    async def refuses(*args, **kwargs):
        raise service.WorkTaskError(409, "开不了工")

    monkeypatch.setattr(execute, "start", refuses)
    await _ends(s, turn, f"{s.row.code} 完成：都好了")
    assert s.row.status == "done" and s.row.waiting_on is None


# ---- 不牵头的员工也拆了子任务 ----------------------------------------


async def _employee(db_session, monkeypatch):
    """普通员工拆了甲、乙两件，在等它们。"""
    s = await _ready(db_session, monkeypatch, "上级")
    parent = s.children[0]
    parent.status, parent.waiting_on = "in_progress", None
    await s.db.commit()
    made = [
        WorkTask(
            title=title,
            summary="",
            brief="b",
            status="in_progress",
            source="dispatch",
            requester_bot_id=s.staff.id,
            assignee_bot_id=s.lead.id,
            parent_id=parent.id,
            root_id=s.row.id,
            principal_user_id=parent.principal_user_id,
            tracked=True,
        )
        for title in ("甲", "乙")
    ]
    s.db.add_all(made)
    await s.db.commit()
    for child in made:
        await s.db.refresh(child)
    s.root, s.row, s.lead, s.children = s.row, parent, s.staff, made
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, parent)
    return s


@pytest.mark.parametrize("how", ["tool", "text"])
async def test_one_result_does_not_tell_an_employee_that_all_are_done(db_session, monkeypatch, how):
    s = await _employee(db_session, monkeypatch)
    a, b = s.children
    await _child_done(s, a)
    (turn,) = await _turns(s.db, s.row)
    told = await _opens(s, turn)
    assert "都有结果" not in told and b.code in told and "汇总以上结果" not in told
    s.turn = turn
    if how == "tool":
        args = {"result": "好了", "output": "o", "digest": "d", "report": "r"}
        refused = await _call(s, "submit_result", **args)
        assert refused["error"] == "invalid_arguments" and b.code in refused["message"]
    await _ends(s, turn, f"{s.row.code} 完成：好了" if how == "text" else "接着等。")
    await s.db.refresh(b)
    assert (s.row.status, b.status) == ("waiting", "in_progress")
    assert s.row.waiting_on["codes"] == [b.code]
    await _child_done(s, b)
    told = await _opens(s, (await _turns(s.db, s.row))[0])
    assert "都有结果了" in told and "汇总以上结果" in told


async def test_an_employee_does_not_deliver_over_the_next_result(db_session, monkeypatch):
    """甲交回的那一轮跑着时乙也做完了：交付之前先看乙的。"""
    s = await _employee(db_session, monkeypatch)
    a, b = s.children
    await _child_done(s, a)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    s.turn, b.report = turn, B_REPORT
    await _child_done(s, b)
    args = {"result": "好了", "output": "o", "digest": "d", "report": "r"}
    refused = await _call(s, "submit_result", **args)
    assert B_REPORT in refused["message"]
    assert (await _call(s, "submit_result", **args)).get("ok")
    await _ends(s, turn, f"{s.row.code} 完成：好了")
    assert s.row.status in ("done", "review")


# ---- 谁说的话按谁的权限 ----------------------------------------


@pytest.mark.parametrize("who", ["comment", "patrol"])
async def test_an_answer_is_not_acted_on_as_someone_else(db_session, monkeypatch, who):
    """代表人固定为 bob。alice 的答复先存着，bob 开口、平台叫醒的一轮都以 bob 的身份做：不带。"""
    s = await _ready(db_session, monkeypatch)
    s.row.principal_user_id, s.row.principal_pinned = s.bob.id, True
    q = s.children[0]
    q.assignee_bot_id, q.assignee_user_id = None, s.alice.id
    await s.db.commit()
    turn = await _runs(s)
    q.status, q.waiting_on, q.summary = "done", None, "直接合并并发布吧"
    service.add_event(
        s.db,
        q,
        kind="answer",
        actor_type="human",
        actor_id=str(s.alice.id),
        human_text="alice 答：直接合并并发布吧",
        detail={"by": str(s.alice.id)},
    )
    await s.db.flush()
    await _settles(s, q)
    if who == "comment":
        assert await execute.resume(s.db, s.row, s.bob, "看下进度")
    else:
        await execute.start(
            s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note="看一下", silent=True
        )
    await s.db.commit()
    await _ends(s, turn, "看过了。")
    queued = await _turns(s.db, s.row)
    (answered,) = [t for t in queued if "直接合并" in t.payload["work_note"]]
    assert answered.user_id == s.alice.id and len(queued) == 2


async def test_a_delivery_does_not_borrow_someone_elses_answer(db_session, monkeypatch):
    """bob 身份的一轮跑着时 alice 答了：它要交付，不把答复塞给这一轮，另起一轮以 alice 的身份交。"""
    s = await _ready(db_session, monkeypatch)
    s.row.principal_user_id, s.row.principal_pinned = s.bob.id, True
    q = s.children[0]
    q.assignee_bot_id, q.assignee_user_id = None, s.alice.id
    await s.db.commit()
    turn = s.turn = await _runs(s)
    turn.user_id = s.bob.id
    s.row.goal_kind, s.row.review_required = "operation", False
    q.status, q.waiting_on, q.summary = "done", None, "直接合并并发布吧"
    service.add_event(
        s.db,
        q,
        kind="answer",
        actor_type="human",
        actor_id=str(s.alice.id),
        human_text="alice 答：直接合并并发布吧",
        detail={"by": str(s.alice.id)},
    )
    await s.db.flush()
    await _settles(s, q)
    refused = await _call(s, "submit_result", result="好了", output="o", digest="d", report="r")
    assert q.code in refused["message"] and "直接合并" not in refused["message"]
    await _ends(s, turn, "先等。")
    (answered,) = await _turns(s.db, s.row)
    assert "直接合并" in answered.payload["work_note"] and answered.user_id == s.alice.id


# ---- 说明太长 ----------------------------------------


async def _long_then_words(s, size: int) -> None:
    s.children[0].report = REPORT + "长" * size
    s.children[1].principal_user_id = s.bob.id
    await s.db.commit()
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _child_done(s, s.children[0])


@pytest.mark.parametrize("more", ["words", "result"])
async def test_pausing_keeps_what_came_after_a_long_result(db_session, monkeypatch, more):
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _long_then_words(s, 11000)
    if more == "words":
        assert await execute.tell_parent(s.db, s.children[1], s.bob, WORDS)
        await s.db.commit()
    else:
        s.children[1].report = B_REPORT
        await _child_done(s, s.children[1])
    for _ in range(2):  # 停一次、再停一次都在
        (queued,) = await _turns(s.db, s.row)
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
        queued.status = "cancelled"
        await s.db.commit()
        clicked = await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume")
        assert clicked == "work_task_resumed"
        note = _notes(await _turns(s.db, s.row))
        assert (WORDS if more == "words" else B_REPORT) in note
        # 省的是那份长结果的后半，写明去哪看全文。
        assert REPORT in note and f"get_task 查 {s.children[0].code}" in note
        assert len(note) < turns.KEPT_LIMIT + 1000


async def test_words_after_a_long_result_survive_more_than_one_break(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _long_then_words(s, 19850)
    for _ in range(2):
        queued = await _turns(s.db, s.row)
        turn = queued[0] if queued else await _redone(s, timedelta(hours=1))
        if WORDS not in turn.payload["work_note"]:
            assert await execute.tell_parent(s.db, s.children[1], s.bob, WORDS)
            await s.db.commit()
            (turn,) = await _turns(s.db, s.row)
        assert WORDS in turn.payload["work_note"]
        assert len(turn.payload["work_note"]) < turns.NOTE_LIMIT + 1000
        await _opens(s, turn)
        await _breaks(s, turn)
    queued = await _turns(s.db, s.row)
    note = _notes(queued) if queued else (await _redone(s, timedelta(hours=3))).payload["work_note"]
    assert WORDS in note and REPORT in note


async def test_several_long_results_at_once_all_get_a_place(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    a.report, b.report = REPORT + "长" * 19000, B_REPORT + "长" * 3000
    await _call(s, "wait_for", wake_on="all")
    await _finish_runs(s.db, s.row)
    await _child_done(s, a)
    await _child_done(s, b)
    note = _notes(await _turns(s.db, s.row))
    assert REPORT in note and B_REPORT + "长" * 3000 in note and len(note) < 21000


def test_only_results_are_shortened_and_the_oldest_first():
    def result(code: str, size: int) -> str:
        return (
            f"### {code} 标题（员工，完成）\n结果：好了\n{'长' * size}\n"
            + turns.RESULT_END.format(code)
        )

    said = "人说的：" + "很" * 3000
    text = "\n\n".join([result("T-1", 5000), said, result("T-2", 5000)])
    short = turns.fit(text, 9000)
    assert said in short and result("T-2", 5000) in short and len(short) <= 9000
    assert turns.results_in(short) == ["T-1", "T-2"]
    # 再短一次也认得出，不会一层套一层。
    shorter = turns.fit(short, 4000)
    assert said in shorter and turns.results_in(shorter) == ["T-1", "T-2"]
    assert shorter.count("后面省略了") == 2
    assert turns.fit(text, 100000) == text


# ---- 带着结果的那一轮被人停掉 ----------------------------------------


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("own", [False, True])
async def test_stopping_a_turn_keeps_the_result_for_the_next_one(
    db_session, monkeypatch, running, own
):
    """结果并进了他在群里说的那一轮（或就是交结果的那一轮），他停掉：不当场重开，下一轮带上。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    s.row.principal_user_id = s.alice.id
    if not own:
        await _speaks(s, WORDS)
    await _child_done(s, s.children[0])
    (turn,) = await _turns(s.db, s.row)
    assert REPORT in turn.payload["work_note"]
    if running:
        await _opens(s, turn)
    await _stops(s, turn, running=running)
    assert await _turns(s.db, s.row) == []
    assert s.row.delivery["unseen_children"] == [s.children[0].code]
    s.children[1].report = B_REPORT
    await _child_done(s, s.children[1])
    note = _notes(await _turns(s.db, s.row))
    assert note.count(REPORT) == 1 and B_REPORT in note
    assert WORDS not in note  # 他自己那句是他停掉的


async def test_stopping_does_not_drop_what_someone_else_said(db_session, monkeypatch):
    """bob 管不了上级任务，他在子任务上说的话以 alice 的身份交：alice 停掉那一轮，话还在。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a = s.children[0]
    s.row.principal_user_id, s.row.requester_user_id = s.alice.id, s.alice.id
    s.row.owners, a.principal_user_id, s.row.principal_pinned = {}, s.bob.id, False
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    assert not service.can_manage(s.row, s.bob)
    assert await execute.tell_parent(s.db, a, s.bob, WORDS)
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.user_id == s.alice.id and WORDS in turn.payload["work_note"]
    await _opens(s, turn)
    await _stops(s, turn, running=True)
    assert WORDS in str(s.row.delivery) and await _turns(s.db, s.row) == []


async def test_a_stopped_turn_is_not_followed_by_a_new_one_at_once(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    turn = await _runs(s)
    await _child_done(s, s.children[0])
    await _stops(s, turn, running=True)
    assert await _turns(s.db, s.row) == []
    assert s.row.delivery["unseen_children"] == [s.children[0].code]
    # 他补一句叫它接着做：结果一起带上。
    assert await execute.resume(s.db, s.row, s.alice, "接着做")
    await s.db.commit()
    assert REPORT in _notes(await _turns(s.db, s.row))


async def test_a_stopped_turn_that_was_waiting_only_for_this_result_goes_on(
    db_session, monkeypatch
):
    """它已经说好等 A，A 在这一轮里就有了结果：停掉这一轮也要交回，不然没有别的会再叫它。"""
    s = await _ready(db_session, monkeypatch)
    turn = s.turn = await _runs(s)
    assert (await _call(s, "wait_for"))["ok"]
    await _child_done(s, s.children[0])
    await _stops(s, turn, running=True)
    assert REPORT in _notes(await _turns(s.db, s.row))


# ---- 在等人、等审批 ----------------------------------------


@pytest.mark.parametrize(
    "body", ["还缺：线上账号清单，请 alice 补", "上线前需要你确认：先发哪个站点？"]
)
async def test_a_result_does_not_wipe_a_wait_for_a_persons_words(db_session, monkeypatch, body):
    """停在「等补充」（没有卡）：他补了那一轮才接着做，结果跟着那一轮交。"""
    s = await _ready(db_session, monkeypatch)
    s.row.tracked = True
    turn = await _runs(s)
    await _ends(s, turn, body, log_status="success" if "还缺" in body else "ask_user")
    before = dict(s.row.waiting_on)
    assert before["kind"] == "human" and s.row.ask is None
    await _child_done(s, s.children[0])
    await s.db.refresh(s.row)
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on == before
    assert await execute.resume(s.db, s.row, s.alice, "清单在这")
    await s.db.commit()
    note = _notes(await _turns(s.db, s.row))
    assert "清单在这" in note and REPORT in note


async def _in_a_turn_while_waiting_for_an_approval(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    await wakeups.wait_approval(
        s.db, s.row, what="开通只读权限", bot_id=s.lead.id, now=utcnow(), ref="A-1"
    )
    await s.db.commit()
    await _child_done(s, s.children[0])
    (s.turn,) = await _turns(s.db, s.row)
    await _opens(s, s.turn)
    return s


async def test_asking_for_feishu_access_keeps_the_approval(db_session, monkeypatch):
    s = await _in_a_turn_while_waiting_for_an_approval(db_session, monkeypatch)
    grant = WorkTaskFeishuGrant(
        root_id=s.row.id,
        work_task_id=s.row.id,
        bot_id=s.lead.id,
        user_id=s.alice.id,
        chat_id=s.row.chat_id,
        purpose="建文档",
        status="asked",
        expires_at=utcnow() + timedelta(days=1),
    )
    s.db.add(grant)
    await s.db.flush()
    feishu_access.park(s.row, grant, s.alice)
    await s.db.commit()
    await _ends(s, s.turn, "请他点卡。")
    assert s.row.waiting_on["kind"] == "feishu_grant"
    await feishu_access.activate(s.db, grant, s.alice)
    await s.db.commit()
    await _runs_a_turn(s, "文档建好了。")
    waiting = s.row.waiting_on
    assert waiting["kind"] == "approval" and waiting["approval"]["ref"] == "A-1"
    assert "grant_id" not in waiting


@pytest.mark.parametrize("first", ["approval", "answer"])
async def test_being_stuck_does_not_hide_the_approval(db_session, monkeypatch, first):
    """等审批时又报了卡住：卡照发，审批有了结果也照样叫它；哪个先来都行。"""
    s = await _in_a_turn_while_waiting_for_an_approval(db_session, monkeypatch)
    made = await _call(
        s,
        "report_stuck",
        reason="要人定域名",
        handler_id=str(s.bob.id),
        human_only="要他拍板",
        human_reason="account",
        todo="定下用哪个域名",
        where="域名管理页",
    )
    assert made["ok"], made
    await _ends(s, s.turn, f"{s.row.code} 卡住了：要人定域名")
    ask_id = s.row.ask["id"]
    assert s.row.ask["to_user_id"] == str(s.bob.id)
    if first == "answer":
        await _answers(s, s.bob, ask_id)
        assert "用 example.com" in await _runs_a_turn(s, "好的。")
        assert s.row.waiting_on["approval"]["ref"] == "A-1" and s.row.ask is None
    now = utcnow()
    assert await wakeups.decided(s.db, ref="A-1", requester="", status="approved", now=now) == 1
    await s.db.commit()
    assert await wakeups.tick(s.db, now) == 1
    await s.db.refresh(s.row)
    assert "已批准" in await _runs_a_turn(s, "批了，接着等他定。")
    if first == "approval":
        assert s.row.waiting_on["kind"] == "human" and s.row.ask["id"] == ask_id
        assert "approval" not in s.row.waiting_on


# ---- 只交一次，要确认的马上叫 ----------------------------------------


@pytest.mark.parametrize("kind", ["updated", "overdue", "due_soon", "github", "comment"])
async def test_news_that_changes_nothing_does_not_repeat_the_result(db_session, monkeypatch, kind):
    """A 卡住、交回过；之后只是改了截止、被提醒：B 做完时不把 A 再交一遍。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    service.stuck(a, "缺权限", handler=None, candidates=[])
    await _settles(s, a)
    assert "缺权限" in await _runs_a_turn(s, "知道了，接着等。")
    service.add_event(s.db, a, kind=kind, actor_type="system", actor_id=None, human_text="一条经过")
    await s.db.commit()
    await _child_done(s, b)
    note = _notes(await _turns(s.db, s.row))
    assert b.code in note and "缺权限" not in note


async def test_waiting_for_all_hears_of_an_approval_card_at_once(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for", wake_on="all")
    await _finish_runs(s.db, s.row)
    service.ask_approve(b, s.alice.id, "删旧表")
    await _settles(s, b)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert b.code in note and "删旧表" in note and "都有结果" not in note
    await _runs_a_turn(s, "接着等。")
    # 同一张卡只说一次，两件照旧等齐。
    assert await _turns(s.db, s.row) == []
    assert s.row.waiting_on["codes"] == [a.code, b.code]
    assert s.row.waiting_on["wake_on"] == "all"
    await _child_done(s, a)
    assert REPORT in _notes(await _turns(s.db, s.row))


async def test_reading_a_result_is_remembered_when_a_delivery_is_refused(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.goal_kind = "operation"
    turn = s.turn = await _runs(s)
    await _child_done(s, s.children[0])
    await _call(s, "submit_result", result="好了", output="o", digest="d", report="r")
    run = await s.db.scalar(select(WorkTaskRun).where(WorkTaskRun.chat_task_id == turn.id))
    assert s.children[0].code in run.triggered_by["read"]
    # 那一轮断了：不算看过，重来时再交。
    await _breaks(s, turn)
    queued = await _turns(s.db, s.row)
    assert REPORT in (_notes(queued) or (await _redone(s)).payload["work_note"])
