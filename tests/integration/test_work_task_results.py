"""子任务有了结果、有人在子任务上说了话：牵头的不管停在哪、在不在跑，都不丢，也不重复交。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import AuthNonce, Task, WorkTask, WorkTaskEvent, WorkTaskFeishuGrant
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    batches,
    execute,
    feishu_access,
    flow,
    folding,
    github_hooks,
    patrol,
    service,
    tools,
    turns,
    waits,
    wakeups,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import PR, _turns
from tests.integration.test_work_task_group_create import _person
from tests.integration.test_work_task_no_gaps import (
    MINUTE,
    _breaks,
    _lead_on_a_live_node,
    _lost,
    _redone,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_waits import (
    BASE,
    _answers,
    _call,
    _child,
    _child_done,
    _ci,
    _ends,
    _opens,
    _runs_a_turn,
    _speaks,
    _stuck,
    _tick,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

REPORT = "A 的汇报正文"
WORDS = "口径改成按天"


async def _ready(db_session, monkeypatch, *titles: str):
    """牵头的手里有几件子任务，自己的回合都结束了。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    s.children = [await _child(s, title) for title in titles or ("A",)]
    await _finish_runs(s.db, s.row)
    s.children[0].report = REPORT
    await s.db.commit()
    return s


async def _runs(s, note: str = "看一下") -> Task:
    """它正在跑一轮。"""
    s.row.status, s.row.waiting_on = "in_progress", None
    await execute.start(
        s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note=note, silent=True
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    return turn


def _notes(queued: list[Task]) -> str:
    return "\n".join(str(t.payload["work_note"]) for t in queued)


async def _done_with(s, child: WorkTask, report: str) -> None:
    child.report = report
    await _child_done(s, child)
    await s.db.refresh(s.row)


async def _reworked(s, child: WorkTask, report: str) -> None:
    child.status = "in_progress"
    service.add_event(s.db, child, kind="started", actor_type="bot", actor_id=None)
    await s.db.commit()
    await _done_with(s, child, report)


async def _drain(s) -> str:
    """把排着的都跑完，返回看到过的说明。"""
    seen = ""
    for _ in range(6):
        queued = await _turns(s.db, s.row)
        if not queued:
            break
        seen += await _opens(s, queued[0])
        await _ends(s, queued[0], "看过了，接着等。")
    return seen


# ---- 牵头的正在跑 ----------------------------------------


async def test_a_result_during_a_turn_is_handed_back_when_it_ends(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    turn = await _runs(s)
    await _child_done(s, s.children[0])
    assert await _turns(s.db, s.row) == []  # 先存着，不在它后面另排一轮
    await _ends(s, turn, "看过了。")
    (back,) = await _turns(s.db, s.row)
    assert back.payload["work_trigger"] == "resume" and REPORT in back.payload["work_note"]
    assert "unseen_children" not in s.row.delivery
    assert _notes(await _turns(s.db, s.row)).count(REPORT) == 1
    await _opens(s, back)
    await _ends(s, back, "看过了。")
    assert REPORT not in _notes(await _turns(s.db, s.row))


async def test_wait_for_does_not_drop_a_result_that_came_first(db_session, monkeypatch):
    """在等 A、B 时被 CI 叫醒，跑着时 A 有了结果，它又说接着等：只剩 B 没结果，A 照样交回。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for", wake_on="all")
    await _wait_ci(s)
    await _ci(s)
    assert await _tick(s) == 1
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _child_done(s, a)
    assert (await _call(s, "wait_for"))["ok"]
    await _ends(s, turn, "接着等。")
    (back,) = await _turns(s.db, s.row)
    assert REPORT in back.payload["work_note"]
    await _opens(s, back)
    await _ends(s, back, "接着等。")
    assert s.row.waiting_on["codes"] == [b.code]


@pytest.mark.parametrize("how", ["read", "changed", "broken"])
async def test_a_result_read_in_the_same_turn_is_not_handed_back_again(
    db_session, monkeypatch, how
):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    turn = await _runs(s)
    await _done_with(s, a, REPORT)
    who = tools.Capability(turn.id, s.lead.id, None, "chat")
    assert REPORT in str(await tools.get_task(s.db, s.lead, who, {"code": a.code}))
    await s.db.commit()
    if how == "changed":
        await _reworked(s, a, "返工后的汇报")
    assert (await _call(s, "wait_for"))["ok"]
    if how == "broken":
        await _breaks(s, turn)
        assert REPORT in _notes(await _turns(s.db, s.row))
        return
    await _ends(s, turn, "接着等 B。")
    told = _notes(await _turns(s.db, s.row))
    assert told.count("返工后的汇报") == (1 if how == "changed" else 0) and REPORT not in told
    if how == "read":
        assert told == "" and s.row.waiting_on["codes"] == [b.code]
        assert "unseen_children" not in s.row.delivery


async def test_a_turn_that_never_settled_still_hands_the_result_back(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    turn = await _runs(s)
    await _child_done(s, s.children[0])
    await _lost(s, turn)
    assert s.row.waiting_on["kind"] == "retry" and await _turns(s.db, s.row) == []
    again = await _redone(s)
    assert again.payload["work_note"].count(REPORT) == 1


# ---- 牵头的停在别的地方 ----------------------------------------


@pytest.mark.parametrize("how", ["card", "ci", "approval", "time"])
async def test_a_result_wakes_the_lead_wherever_it_waits(db_session, monkeypatch, how):
    """在等人、等 CI、等审批、等约好的时间：当场叫一轮，那一轮没另作安排就接着等。"""
    s = await _ready(db_session, monkeypatch)
    at = (utcnow() + timedelta(hours=3)).isoformat()
    s.children[0].status = "waiting"  # 停下等人、交回过的，之后又做完了
    if how == "card":
        await _stuck(s)
    elif how == "ci":
        s.row.waiting_on = {"kind": "ci", "ci": {"pr_url": PR, "number": 7, "since": at}}
        s.row.status = "waiting"
        s.row.waiting_on = waits.current(s.row)
    elif how == "approval":
        await wakeups.wait_approval(
            s.db, s.row, what="开通只读权限", bot_id=s.lead.id, now=utcnow(), ref="A-1"
        )
    else:
        s.row.status = "waiting"
        s.row.waiting_on = waits.shape({"wake_at": at})
    await s.db.commit()
    before, ask = dict(s.row.waiting_on), s.row.ask
    await _child_done(s, s.children[0])
    (turn,) = await _turns(s.db, s.row)
    assert REPORT in turn.payload["work_note"]
    told = await _opens(s, turn)
    assert {
        "card": "要人定用哪个域名",
        "ci": "PR #7 的 CI",
        "approval": "开通只读权限",
        "time": "再接着做",
    }[how] in told
    await _ends(s, turn, "知道了。")
    assert (s.row.status, s.row.waiting_on) == ("waiting", before) and s.row.ask == ask
    assert await _turns(s.db, s.row) == []


@pytest.mark.parametrize("how", ["paused", "quota", "grant"])
async def test_a_stopped_lead_gets_the_result_with_the_turn_that_goes_on(
    db_session, monkeypatch, how
):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    grant = None
    if how == "paused":
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    elif how == "quota":
        github_hooks._queue(s.row, utcnow(), "PR 有动静")
        await s.db.commit()
        assert await _tick(s) == 1
        await _runs_a_turn(s, "try again in 3 hours", log_status="error", error_code="rate_limited")
        assert s.row.waiting_on["kind"] == "retry"
    else:
        grant = await _grant(s)
    before, ask = dict(s.row.waiting_on), s.row.ask
    await _child_done(s, a)
    await s.db.refresh(s.row)
    assert (s.row.waiting_on, s.row.ask) == (before, ask)
    assert await _turns(s.db, s.row) == []
    if how == "paused":
        # 巡检、GitHub 的动静、别的子任务都不动它。
        b.principal_user_id = s.alice.id
        await patrol.tick(s.db, utcnow() + timedelta(hours=5))
        assert await execute.tell_parent(s.db, b, s.alice, WORDS)
        await s.db.commit()
        await s.db.refresh(s.row)
        assert s.row.waiting_on == before and await _turns(s.db, s.row) == []
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
        (turn,) = await _turns(s.db, s.row)
    elif how == "quota":
        turn = await _redone(s, timedelta(hours=4))
    else:
        await feishu_access.activate(s.db, grant, s.alice)
        await s.db.commit()
        (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_note"].count(REPORT) == 1
    # 这一轮又断了：带着它重来。
    await _opens(s, turn)
    await _breaks(s, turn)
    seen = _notes(await _turns(s.db, s.row))
    if not seen:
        seen = (await _redone(s, timedelta(hours=8))).payload["work_note"]
    assert seen.count(REPORT) == 1
    for each in await _turns(s.db, s.row):
        await _opens(s, each)
        await _ends(s, each, "接着等。")
    later = _notes(await _turns(s.db, s.row))
    assert REPORT not in later
    # 她在子任务上说的，以她的身份单独一轮，不并进以别人的身份做的那一轮。
    assert (WORDS in later) == (how == "paused")
    await _drain(s)
    assert s.row.waiting_on["codes"] == [b.code]


async def _grant(s) -> WorkTaskFeishuGrant:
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
    return grant


async def test_a_result_redone_after_rework_counts_as_new(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, _ = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _child_done(s, a)
    assert REPORT in await _runs_a_turn(s, "接着等 B。")
    assert await _turns(s.db, s.row) == []
    await _reworked(s, a, "返工后的汇报")
    (back,) = await _turns(s.db, s.row)
    assert "返工后的汇报" in back.payload["work_note"]


async def test_a_handed_back_child_is_not_handed_back_with_the_next_one(db_session, monkeypatch):
    """A 停下等人、已经交回过：之后 B 做完，只交 B。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    service.stuck(a, "缺权限", handler=None, candidates=[])
    await flow.settle(
        s.db, a, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()
    assert "缺权限" in await _runs_a_turn(s, "知道了，接着等。")
    await _done_with(s, b, "B 的汇报正文")
    (back,) = await _turns(s.db, s.row)
    assert "B 的汇报正文" in back.payload["work_note"]
    assert "缺权限" not in back.payload["work_note"]


async def test_a_child_the_lead_closed_itself_is_not_reported_to_it(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, _ = s.children
    turn = await _runs(s)
    service.stuck(a, "缺权限", handler=None, candidates=[])
    await flow.settle(
        s.db, a, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()
    assert (await _call(s, "cancel_task", code=a.code, reason="不做了"))["ok"]
    assert (await _call(s, "wait_for"))["ok"]
    await _ends(s, turn, "接着等。")
    assert await _turns(s.db, s.row) == []


async def test_what_was_kept_moves_on_to_the_next_batch(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.row.delivery = {}
    turn = await _runs(s)
    await _child_done(s, s.children[0])
    new = await batches.open_next(s.db, s.row, "验列表页")
    assert "unseen_children" not in s.row.delivery
    turn.status = "succeeded"
    s.row.status = "done"
    await batches.start(s.db, new, base_url=BASE)
    await s.db.commit()
    assert REPORT in _notes(await _turns(s.db, new))


# ---- 子任务上有人说话 ----------------------------------------


@pytest.mark.parametrize("how", ["running", "ci", "card"])
async def test_words_on_a_child_reach_a_lead_that_is_not_waiting_for_it(
    db_session, monkeypatch, how
):
    s = await _ready(db_session, monkeypatch)
    child = s.children[0]
    child.principal_user_id = s.alice.id
    turn = None
    if how == "running":
        turn = await _runs(s)
    elif how == "ci":
        await _wait_ci(s)
    else:
        await _stuck(s)
    await s.db.commit()
    assert await execute.tell_parent(s.db, child, s.alice, WORDS)
    await s.db.commit()
    if turn is not None:
        assert await _turns(s.db, s.row) == []
        await _ends(s, turn, "看过了。")
    (told,) = await _turns(s.db, s.row)
    note = told.payload["work_note"]
    assert note.count(WORDS) == 1 and child.code in note and "alice" in note
    await _opens(s, told)
    await _ends(s, told, "知道了。")
    assert WORDS not in _notes(await _turns(s.db, s.row))
    if how != "running":
        assert s.row.waiting_on.get("ci") if how == "ci" else s.row.ask


# ---- 并进排着的一轮 ----------------------------------------


async def test_what_comes_while_a_turn_is_queued_goes_into_it(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B", "C")
    a, b, c = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _child_done(s, a)
    (queued,) = await _turns(s.db, s.row)
    later = utcnow() + timedelta(minutes=1)
    queued.priority, queued.run_after = -5, later
    await s.db.commit()
    await _done_with(s, b, "B 的汇报正文")
    c.principal_user_id = s.bob.id
    assert await execute.tell_parent(s.db, c, s.bob, WORDS)
    await s.db.commit()
    (only,) = await _turns(s.db, s.row)
    await s.db.refresh(only)
    assert only.id == queued.id and only.priority == 0 and only.run_after < later
    note = only.payload["work_note"]
    assert note.index(REPORT) < note.index("B 的汇报正文") < note.index(WORDS)
    # 经过里每次都记下是谁、为什么。
    claims = await s.db.scalar(
        select(func.count()).where(
            WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind == "claimed"
        )
    )
    assert claims >= 3
    # 断了：三样一起重来。
    await _opens(s, only)
    await _breaks(s, only)
    again = _notes(await _turns(s.db, s.row)) or (await _redone(s)).payload["work_note"]
    assert [again.count(t) for t in (REPORT, "B 的汇报正文", WORDS)] == [1, 1, 1]


async def test_words_of_different_people_are_never_put_together(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    assert await execute.resume(s.db, s.row, s.bob, "bob 说的")
    assert await execute.resume(s.db, s.row, s.alice, "alice 说的")
    assert await execute.resume(s.db, s.row, s.bob, "bob 又说")
    await s.db.commit()
    for turn in await _turns(s.db, s.row):
        note = turn.payload["work_note"]
        assert not ("bob" in note and "alice 说的" in note)
    assert _notes(await _turns(s.db, s.row)).count("bob 又说") == 1


async def test_a_turn_already_taken_is_left_alone(db_session, db_engine, monkeypatch):
    from coreman.core.db.session import make_session_factory

    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _child_done(s, a)
    (queued,) = await _turns(s.db, s.row)
    async with make_session_factory(db_engine)() as other:
        # 工作进程正要认领它：锁不到，另排一轮。
        await other.execute(select(Task.id).where(Task.id == queued.id).with_for_update())
        await _done_with(s, b, "B 的汇报正文")
        await other.rollback()
    first, second = await _turns(s.db, s.row)
    assert "B 的汇报正文" not in first.payload["work_note"]
    assert "B 的汇报正文" in second.payload["work_note"]


@pytest.mark.parametrize("how", ["approved", "discussion", "silent"])
async def test_turns_done_differently_are_not_put_together(db_session, monkeypatch, how):
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    await _child_done(s, s.children[0])
    (queued,) = await _turns(s.db, s.row)
    more = {
        "approved": {"work_trigger": "approved"},
        "discussion": {"work_mode": "discussion"},
        "silent": {"work_silent": True},
    }[how]
    queued.payload = {**queued.payload, **more}
    await s.db.commit()
    if how == "silent":
        # 有人在等答复的一轮，不并进不出声的一轮。
        assert await execute.resume(s.db, s.row, s.alice, WORDS)
        await s.db.commit()
        (first, *rest) = await _turns(s.db, s.row)
        if rest:
            assert WORDS not in first.payload["work_note"]
        else:
            assert first.payload["work_silent"] is True
        return
    await _done_with(s, s.children[1], "B 的汇报正文")
    first, second = await _turns(s.db, s.row)
    assert "B 的汇报正文" not in first.payload["work_note"]
    assert "B 的汇报正文" in second.payload["work_note"]


async def test_a_result_joins_the_turn_someone_started_by_speaking(db_session, monkeypatch):
    """他在群里说的那一轮还排着：结果并进去，他的原话、回复挂在哪都不变；他撤回了，结果还在。"""
    s = await _ready(db_session, monkeypatch)
    s.row.principal_user_id = s.alice.id
    await _speaks(s, WORDS)
    (queued,) = await _turns(s.db, s.row)
    event = queued.inbound_event_id
    await _child_done(s, s.children[0])
    (only,) = await _turns(s.db, s.row)
    assert (only.id, only.inbound_event_id) == (queued.id, event)
    assert only.payload["work_trigger"] == "dispatch"
    assert WORDS in only.payload["work_note"] and REPORT in only.payload["work_note"]
    others = only.payload[turns.OTHERS_KEY]
    assert REPORT in others and WORDS not in others


def test_when_too_long_the_oldest_platform_news_goes_first():
    said = {"said": True, "text": "人说的" + "很" * 9000}
    news = [{"said": False, "text": f"第 {i} 件" + "长" * 4000} for i in range(4)]
    note = folding.render([news[0], said, *news[1:]])
    assert said["text"] in note and "第 3 件" in note and "第 0 件" not in note
    assert "省略" in note and len(note) <= turns.NOTE_LIMIT
    # 人说的再长也不省。
    long = [{"said": True, "text": "甲" * 15000}, {"said": True, "text": "乙" * 15000}]
    assert "甲" * 15000 in folding.render(long) and "乙" * 15000 in folding.render(long)


# ---- 经过 ----------------------------------------


async def test_the_history_keeps_the_newest(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    for i in range(12):
        service.add_event(
            s.db,
            s.row,
            kind="comment",
            actor_type="human",
            actor_id=None,
            human_text=f"第 {i} 条",
            detail={"text": f"原话 {i}：" + "字" * 1400},
        )
    await s.db.commit()
    told = await work._history(s.db, s.row)
    assert told is not None and "原话 11" in told and "原话 0：" not in told
    assert told.index("第 10 条") < told.index("第 11 条")
    total = await s.db.scalar(
        select(func.count()).where(
            WorkTaskEvent.work_task_id == s.row.id, WorkTaskEvent.kind.in_(work.HISTORY_KINDS)
        )
    )
    assert f"省略了更早的 {total - told.count('原话 ')} 条" in told


# ---- 同一轮先等、再报卡住 ----------------------------------------


@pytest.mark.parametrize("wait", ["task", "ci", "queue"])
async def test_stuck_and_waiting_in_one_turn_both_count(db_session, monkeypatch, wait):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, _ = s.children
    turn = await _runs(s)
    s.turn = turn
    if wait == "ci":
        await _wait_ci(s)
    else:
        assert (await _call(s, "wait_for"))["ok"]
    if wait == "queue":
        await execute.start(
            s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note="又一轮", silent=True
        )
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
    await _ends(s, turn, f"{s.row.code} 卡住了：要人定域名")
    assert s.row.ask["kind"] == "handle" and s.row.ask["to_user_id"] == str(s.bob.id)
    if wait == "queue":
        assert s.row.waiting_on["kind"] == "queue"
        assert "要人定域名" in await _runs_a_turn(s, "等他定。")
    waiting = s.row.waiting_on
    assert waiting["kind"] == "human"
    if wait == "ci":
        assert waiting["ci"]["pr_url"] == PR
        return
    assert a.code in waiting["codes"]
    ask_id = s.row.ask["id"]
    await _child_done(s, a)
    assert REPORT in await _runs_a_turn(s, "还等他。")
    assert s.row.ask["id"] == ask_id
    await _answers(s, s.bob, ask_id)
    assert "用 example.com" in _notes(await _turns(s.db, s.row))


async def test_an_employee_stuck_while_waiting_goes_back_to_the_lead(db_session, monkeypatch):
    """派出去的员工同一轮先等 CI、再报卡住：卡住的结果照样交回牵头的，CI 也还等着。"""
    s = await _ready(db_session, monkeypatch, "A")
    child = s.children[0]
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    root, lead = s.row, s.lead
    s.row, s.lead = child, s.staff
    turn = await _turns(s.db, child)
    turn = turn[0]
    await _opens(s, turn)
    s.turn = turn
    await _wait_ci(s)
    made = await _call(
        s,
        "report_stuck",
        reason="缺仓库权限",
        human_only="要管理员开通",
        human_reason="account",
        todo="开通仓库权限",
        where="仓库设置页",
    )
    assert made["ok"], made
    await _ends(s, turn, f"{child.code} 卡住了：缺仓库权限")
    assert flow.settled(child) and child.waiting_on["ci"]["pr_url"] == PR
    s.row, s.lead = root, lead
    assert "缺仓库权限" in _notes(await _turns(s.db, root))


# ---- 审批的结果先到 ----------------------------------------


async def test_an_approval_decided_before_registering_is_told_at_once(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.children[0].status = "done"
    turn = await _runs(s)
    s.db.add(AuthNonce(kind="approval_callback", value="tower:A-9:alice:approved"))
    s.db.add(AuthNonce(kind="approval_callback", value="tower:A-99:alice:rejected"))
    await s.db.commit()
    told = await _call(s, "wait_for_approval", what="开通只读权限", ref="#a-9")
    assert told["ok"] and told["decided"] == "approved" and "已批准" in told["next"]
    assert s.row.status == "in_progress" and not waits.current(s.row)
    # 它查过还没批，又登记一次：照常等，不反复拿同一个结论挡回去。
    again = await _call(s, "wait_for_approval", what="开通只读权限", ref="A-9")
    assert again["ok"] and "decided" not in again
    assert s.row.waiting_on["kind"] == "approval"
    await _ends(s, turn, "在等审批。")
    assert s.row.waiting_on["kind"] == "approval"


async def test_an_unknown_approval_is_waited_for(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    s.children[0].status = "done"
    s.db.add(AuthNonce(kind="approval_callback", value="tower:A-99:alice:rejected"))
    await s.db.commit()
    for ref in ("A-9", ""):
        told = await _call(s, "wait_for_approval", what="开通只读权限", ref=ref)
        assert "decided" not in told and s.row.waiting_on["kind"] == "approval"


@pytest.mark.parametrize("how", ["approval", "grant"])
async def test_waiting_for_an_approval_keeps_the_rest(db_session, monkeypatch, how):
    """登记等审批、请人授权，不冲掉在等的 CI、约好的时间、没答的卡；有了结果只去掉它自己。"""
    s = await _ready(db_session, monkeypatch)
    s.children[0].status = "done"
    at = (utcnow() + timedelta(hours=30)).isoformat()
    await _call(s, "wait_for", wake_at=at)
    await _wait_ci(s)
    ask = service.ask_handle(s.bob.id, "要人定用哪个域名")
    s.row.ask = ask
    s.row.waiting_on = waits.current(s.row)
    await s.db.commit()
    await _finish_runs(s.db, s.row)
    if how == "approval":
        await wakeups.wait_approval(
            s.db, s.row, what="开通只读权限", bot_id=s.lead.id, now=utcnow(), ref="A-1"
        )
        assert s.row.waiting_on["kind"] == "approval"
        await wakeups.decided(
            s.db, ref="A-1", requester="", status="approved", now=utcnow() - MINUTE
        )
        await s.db.commit()
        assert await wakeups.tick(s.db, utcnow()) == 1
    else:
        await feishu_access.activate(s.db, await _grant(s), s.alice)
    await s.db.commit()
    await s.db.refresh(s.row)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "看过了，接着等。")
    waiting = s.row.waiting_on
    assert waiting["kind"] == "human" and s.row.ask["id"] == ask["id"]
    assert waiting["ci"]["pr_url"] == PR and waiting["wake_at"] == at
    assert "approval" not in waiting and "grant_id" not in waiting


async def test_a_decision_during_another_turn_is_not_missed(db_session, monkeypatch):
    """等审批时被别的事叫起来，跑着时审批有了结果：这一轮结束马上复查，不等下一次定时。"""
    s = await _ready(db_session, monkeypatch)
    await wakeups.wait_approval(
        s.db, s.row, what="开通只读权限", bot_id=s.lead.id, now=utcnow(), ref="A-1"
    )
    await s.db.commit()
    await _child_done(s, s.children[0])
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    s.db.add(AuthNonce(kind="approval_callback", value="tower:A-1:alice:approved"))
    await s.db.commit()
    await _ends(s, turn, "知道了。")
    assert s.row.waiting_on["kind"] == "approval"
    assert await wakeups.tick(s.db, utcnow() + timedelta(seconds=1)) == 1
    (check,) = await _turns(s.db, s.row)
    assert "已批准" in check.payload["work_note"]


# ---- 有一件就叫，还是都齐了再叫 ----------------------------------------


@pytest.mark.parametrize("how", ["default", "any", "old"])
async def test_one_result_wakes_the_lead_by_default(db_session, monkeypatch, how):
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _call(s, "wait_for", **({"wake_on": "any"} if how == "any" else {}))
    if how == "old":
        # 旧版本登记的没有写，那时约定的是等齐：都有了结果才交，一件不少。
        s.row.waiting_on = {k: v for k, v in s.row.waiting_on.items() if k != "wake_on"}
    await _finish_runs(s.db, s.row)
    await _child_done(s, s.children[0])
    if how == "old":
        assert await _turns(s.db, s.row) == [] and "wake_on" not in s.row.waiting_on
        await _child_done(s, s.children[1])
    assert REPORT in _notes(await _turns(s.db, s.row))


@pytest.mark.parametrize("how", ["done", "stuck", "cancelled", "words"])
async def test_waiting_for_all_only_holds_back_what_is_done(db_session, monkeypatch, how):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    await _call(s, "wait_for", wake_on="all")
    await _finish_runs(s.db, s.row)
    if how == "done":
        await _child_done(s, a)
        assert await _turns(s.db, s.row) == []
        await _done_with(s, b, "B 的汇报正文")
        note = _notes(await _turns(s.db, s.row))
        assert REPORT in note and "B 的汇报正文" in note and "都有结果" in note
        return
    if how == "words":
        a.principal_user_id = s.alice.id
        assert await execute.tell_parent(s.db, a, s.alice, WORDS)
        assert WORDS in _notes(await _turns(s.db, s.row))
        return
    if how == "stuck":
        service.stuck(a, "缺权限", handler=None, candidates=[])
    else:
        a.status = "cancelled"
    await flow.settle(
        s.db, a, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()
    note = _notes(await _turns(s.db, s.row))
    assert a.code in note and "都有结果" not in note
    # 其余的照旧等齐。
    await _drain(s)
    assert b.code in s.row.waiting_on["codes"] and s.row.waiting_on["wake_on"] == "all"


def test_the_rules_say_one_result_is_enough():
    from coreman.core.chat.dispatch import LEAD_POLICY

    (tool,) = [t for t in agent_tools.definitions() if t["name"] == "wait_for"]
    assert "wake_on=all" in tool["description"] and "wake_on=any" not in tool["description"]
    assert "wake_on=all" in LEAD_POLICY and "wake_on=any" not in LEAD_POLICY


# ---- 巡检 ----------------------------------------


async def test_the_question_after_an_idle_turn_does_not_lengthen_the_next_wait(
    db_session, monkeypatch
):
    s = await _ready(db_session, monkeypatch)
    s.children[0].status = "done"
    await s.db.commit()
    assert await execute.resume(s.db, s.row, s.bob, "看一下")
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _ends(s, turn, "看过了。")
    (nudged,) = await _turns(s.db, s.row)
    assert "没有在等任何子任务或人" in nudged.payload["work_note"]
    await _runs_a_turn(s, "还没安排。")
    later = utcnow() + timedelta(minutes=11)
    assert await patrol.judge(s.db, s.row, later) is not None
    # 之后的照旧一次比一次长。
    assert await patrol.tick(s.db, later) == 1
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    assert await patrol.judge(s.db, s.row, later) is None
    assert await patrol.judge(s.db, s.row, later + timedelta(minutes=10)) is not None


@pytest.mark.parametrize("what", ["due", "time", "nothing"])
async def test_a_turn_stuck_in_the_queue_does_not_hide_a_deadline(db_session, monkeypatch, what):
    s = await _ready(db_session, monkeypatch)
    at = utcnow() + timedelta(minutes=30)
    await _call(s, "wait_for", wake_at=at.isoformat())
    await _finish_runs(s.db, s.row)
    if what == "nothing":
        waits.drop(s.row, wake_at=True)
    if what == "due":
        s.row.due_at = utcnow() - MINUTE
    await execute.start(
        s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note="排着的", silent=True
    )
    await s.db.commit()
    (queued,) = await _turns(s.db, s.row)
    late = at + MINUTE if what != "due" else utcnow()
    # 刚排上的，或已经在跑：不插话。
    queued.run_after = late - MINUTE
    await s.db.commit()
    assert await patrol.judge(s.db, s.row, late) is None
    queued.run_after = late - timedelta(minutes=20)
    await s.db.commit()
    woke = await patrol.tick(s.db, late)
    await s.db.commit()
    await s.db.refresh(s.row)
    (only,) = await _turns(s.db, s.row)
    assert only.id == queued.id
    note = only.payload["work_note"]
    assert "排着的" in note
    if what == "nothing":
        assert woke == 0
        return
    assert woke == 1 and (patrol.OVERDUE_HEAD if what == "due" else patrol.WAKE_HEAD) in note
    if what == "time":
        assert "wake_at" not in waits.current(s.row)
    assert await patrol.tick(s.db, late + MINUTE) == 0
    queued.status = "running"
    s.row.due_at = late
    await s.db.commit()
    assert await patrol.judge(s.db, s.row, late + timedelta(hours=1)) is None


async def test_someone_else_cannot_pass_words_up(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch)
    dave = await _person(s.db, "dave")
    turn = await _runs(s)
    assert not await execute.tell_parent(s.db, s.children[0], dave, WORDS)
    assert WORDS not in str(s.row.delivery)
    await _ends(s, turn)
    assert WORDS not in _notes(await _turns(s.db, s.row))


async def test_a_child_reopened_before_its_result_was_read_is_awaited_once(db_session, monkeypatch):
    """结果还没交给它、那件又重开了：接着等就是了，等的编号里不写两遍。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    s.turn = await _runs(s)
    await _child_done(s, a)
    a.status, a.closed_at = "in_progress", None
    await s.db.commit()
    assert (await _call(s, "wait_for"))["ok"]
    assert sorted(waits.current(s.row)["codes"]) == [a.code, b.code]
