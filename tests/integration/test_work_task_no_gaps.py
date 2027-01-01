"""几条线碰到一起时：在等的 CI、断掉那一轮的说明、GitHub 上没交出去的动静，都不能丢，也不重交。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.chat import dispatch
from coreman.core.db.models import (
    Bot,
    RuntimeNode,
    Task,
    User,
    WorkTask,
    WorkTaskMessage,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    flow,
    github_hooks,
    patrol,
    recover,
    service,
    sources,
    turns,
    waits,
    wakeups,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    NEW_HEAD,
    PR,
    _event,
    _message,
    _turns,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_waits import (
    BASE,
    MERGED,
    PR8,
    _answers,
    _call,
    _check,
    _child,
    _child_done,
    _ci,
    _employee_in_a_turn,
    _ends,
    _lead,
    _opens,
    _runs_a_turn,
    _speaks,
    _stuck,
    _tick,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

SAID = "按钮改成蓝色"
MINUTE = timedelta(minutes=1)


async def _lead_on_a_live_node(db_session, monkeypatch):
    """运行节点一直连得上：一轮断了是一分钟后重来，不是等节点。"""
    s = await _lead(db_session, monkeypatch)
    for node in await db_session.scalars(select(RuntimeNode)):
        node.heartbeat_at = utcnow() + timedelta(days=30)
    await db_session.commit()
    return s


async def _said(s, how: str) -> Task:
    """有人补了一句，任务会话里排了一轮：在群里说的，或在任务页写的。"""
    if how == "group":
        await _speaks(s, SAID)
    else:
        assert await execute.resume(s.db, s.row, s.bob, SAID)
        await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    return turn


async def _breaks(s, turn: Task, code: str = "run_interrupted", body: str = "断了") -> None:
    await _ends(s, turn, body, log_status="error", error_code=code)


async def _redone(s, after: timedelta = 2 * MINUTE) -> Task:
    """到点重来的那一轮。"""
    assert await wakeups.tick(s.db, utcnow() + after) == 1
    await s.db.commit()
    await s.db.refresh(s.row)
    (turn,) = await _turns(s.db, s.row)
    return turn


def _http(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---- 同时等几个 PR，GitHub 只答得上来一个 ----------------------------------------


async def test_one_unreadable_pr_does_not_hold_up_or_end_the_wait_of_another(
    db_session, monkeypatch
):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s, PR, PR8)
    down, asked = True, 0

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        path = request.url.path
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}, "state": "open"})
        if path.endswith(f"/{HEAD}/check-runs"):
            return httpx.Response(200, json={"check_runs": [_check()]})
        asked += 1
        if down:
            return httpx.Response(503)
        if path.endswith("/pulls/8"):
            return httpx.Response(200, json={"head": {"sha": NEW_HEAD}, "state": "open"})
        assert path.endswith(f"/{NEW_HEAD}/check-runs")
        return httpx.Response(200, json={"check_runs": [_check(conclusion="failure")]})

    # 登记时没有令牌，不知道当前提交：补上，和有令牌时登记的一样。
    first, second = waits.cis(s.row.waiting_on)
    s.row.waiting_on = waits.with_cis(
        s.row.waiting_on, [{**first, "head_sha": HEAD}, {**second, "head_sha": NEW_HEAD}]
    )
    await s.db.commit()
    tick = {"cfg": github_hooks.Config(token="t0ken"), "http": _http(reply)}
    await _ci(s)
    # 两个 PR 都过了「多久还没有检查」的时间：读得到的有结论，读不到的不能说成没触发。
    assert await _tick(s, timedelta(minutes=5), **tick) == 1
    (woke,) = await _turns(s.db, s.row)
    note = woke.payload["work_note"]
    assert "PR " + PR in note and "全部通过" in note
    assert PR8 not in note and "没有触发" not in note
    (left,) = waits.cis(waits.current(s.row))
    assert (left["pr_url"], left["head_sha"], left["unread"]) == (PR8, NEW_HEAD, 1)

    # 那一轮跑着时、没到再读的时候都不问。
    before = asked
    assert await _tick(s, timedelta(minutes=5.2), **tick) == 0 and asked == before
    await _runs_a_turn(s)
    assert s.row.waiting_on["kind"] == "ci"
    assert await _tick(s, timedelta(minutes=5.4), **tick) == 0 and asked == before
    assert await _tick(s, timedelta(minutes=8), **tick) == 0 and asked > before
    (left,) = waits.cis(s.row.waiting_on)
    assert left["unread"] == 2

    down = False
    await _ci(s, run_id=2, conclusion="failure", number=8)
    assert await _tick(s, timedelta(minutes=30), **tick) == 1
    (woke,) = await _turns(s.db, s.row)
    assert PR8 in woke.payload["work_note"] and "没通过" in woke.payload["work_note"]


# ---- 在等 CI 时插进来的一轮断了 ----------------------------------------


@pytest.mark.parametrize("how", ["group", "page"])
async def test_a_turn_broken_while_waiting_for_ci_is_redone_and_ci_still_counts(
    db_session, monkeypatch, how
):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s, PR, PR8)
    turn = await _said(s, how)
    await _opens(s, turn)
    await _breaks(s, turn)
    waiting = s.row.waiting_on
    assert waiting["kind"] == "retry" and waiting["turns"] == [turn.id]
    assert "turns" not in waiting["kept"] and len(waits.cis(waiting["kept"])) == 2
    await _ci(s)
    assert await _tick(s) == 0  # 停着等重来：CI 的结论先不交

    again = await _redone(s)
    assert again.payload["work_note"].count(SAID) == 1
    assert turns.INTERRUPTED in again.payload["work_note"]
    assert "turns" not in s.row.waiting_on
    await _opens(s, again)
    # 重来的又断了：话还在，在等的也还在。
    await _breaks(s, again)
    third = await _redone(s, timedelta(minutes=5))
    assert third.payload["work_note"].count(SAID) == 1
    await _opens(s, third)
    await _ends(s, third, "改好了。")
    assert [ci["number"] for ci in waits.cis(s.row.waiting_on)] == [7, 8]
    assert "turns" not in s.row.waiting_on
    assert await _tick(s, timedelta(minutes=6)) == 1
    (woke,) = await _turns(s.db, s.row)
    assert "全部通过" in woke.payload["work_note"] and SAID not in woke.payload["work_note"]


async def test_ci_does_not_wait_for_a_postponed_turn(db_session, monkeypatch):
    """还约好了时间（或在等子任务）的：任务照旧等，断掉的那一轮排在以后重来，CI 有结论照样先交。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    at = utcnow() + timedelta(hours=5)
    await _call(s, "wait_for", wake_at=at.isoformat())
    await _wait_ci(s, PR, PR8)
    before = dict(s.row.waiting_on)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn, "rate_limited", "try again in 3 hours")
    assert s.row.waiting_on == before
    (later,) = await _turns(s.db, s.row)
    assert later.run_after > utcnow() + timedelta(hours=2) and SAID in later.payload["work_note"]
    await _ci(s)
    assert await _tick(s) == 1
    (woke,) = [t for t in await _turns(s.db, s.row) if t.id != later.id]
    assert "全部通过" in woke.payload["work_note"] and SAID not in woke.payload["work_note"]
    await _opens(s, woke)
    await _ends(s, woke)
    assert [ci["number"] for ci in waits.cis(s.row.waiting_on)] == [8]
    assert s.row.waiting_on["wake_at"] == at.isoformat()
    # 别的一轮做成了：说明额度回来了，排在以后的提前到现在。
    await s.db.refresh(later)
    assert later.status == "queued" and later.run_after <= utcnow()


async def test_a_reaped_turn_keeps_the_ci_too(db_session, monkeypatch):
    """不是正常收尾断的（工作进程没了）也一样；重来的次数用完停下等人，CI 照旧算数。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s)
    turn = await _said(s, "page")
    for minutes in (2, 4):
        await _opens(s, turn)
        await _lost(s, turn)
        assert s.row.waiting_on["kind"] == "retry" and s.row.waiting_on["kept"]["ci"]
        turn = await _redone(s, timedelta(minutes=minutes))
    await _opens(s, turn)
    await _lost(s, turn)
    assert s.row.waiting_on["kind"] == "human" and s.row.ask["kind"] == "handle"
    assert s.row.waiting_on["turns"] == [turn.id] and s.row.waiting_on["ci"]["pr_url"] == PR
    ask_id = s.row.ask["id"]
    # CI 有结论照样叫它，断掉那几轮的话一起带上；卡还在，等的 CI 摘掉。
    await _ci(s)
    assert await _tick(s, timedelta(minutes=6)) == 1
    (woke,) = await _turns(s.db, s.row)
    assert "全部通过" in woke.payload["work_note"] and SAID in woke.payload["work_note"]
    await _runs_a_turn(s, "看过了，还等他处理。")
    assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"
    assert not {"ci", "turns"} & set(s.row.waiting_on)


async def _lost(s, turn: Task) -> None:
    """这一轮没走到收尾，由看护、兜底替它收。"""
    turn.status = "failed"
    await recover.lost(
        s.db,
        turn,
        error_code="worker_lost",
        reason="平台处理出错，这一轮中断了",
        now=utcnow(),
        base_url=BASE,
    )
    await s.db.commit()
    await s.db.refresh(s.row)


# ---- 人手里还有没答的卡 ----------------------------------------


async def test_a_card_survives_a_broken_turn_and_the_note_is_told_once(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    ask_id = await _stuck(s)
    turn = await _said(s, "group")
    await _opens(s, turn)
    await _breaks(s, turn)
    assert s.row.waiting_on["kind"] == "retry" and s.row.ask["id"] == ask_id
    # 重来的次数用完：接着等他答那张卡，不换成一张「卡住了」。
    for minutes in (2, 4):
        turn = await _redone(s, timedelta(minutes=minutes))
        await _opens(s, turn)
        await _breaks(s, turn)
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "human")
    assert s.row.ask["id"] == ask_id and "哪个域名" in s.row.waiting_on["human_text"]
    assert s.row.waiting_on["turns"] == [turn.id]

    await _answers(s, s.bob, ask_id)
    queued = await _turns(s.db, s.row)
    assert sum(t.payload["work_note"].count(SAID) for t in queued) == 1
    for each in queued:
        await _opens(s, each)
        await _ends(s, each, "好的。")
    # 交过了就不再交。
    assert "turns" not in (s.row.waiting_on or {})
    for each in await _turns(s.db, s.row):
        assert SAID not in each.payload["work_note"]


async def test_giving_up_on_a_retry_goes_back_to_the_card(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    ask_id = await _stuck(s)
    turn = await _said(s, "group")
    await _opens(s, turn)
    await _breaks(s, turn)
    s.lead.enabled = False
    await s.db.commit()
    assert await wakeups.tick(s.db, utcnow() + 2 * MINUTE) == 0
    await s.db.commit()
    await s.db.refresh(s.row)
    assert s.row.ask["id"] == ask_id and s.row.waiting_on["kind"] == "human"
    assert s.row.waiting_on["turns"] == [turn.id]


async def test_a_turn_that_cannot_be_handed_over_leaves_ci_and_card(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s)
    turn = await _said(s, "page")
    await work._close(s.db, s.row, "执行员工的运行时不可用", turn.id, BASE)
    turn.status = "failed"
    await s.db.commit()
    assert s.row.waiting_on["ci"]["pr_url"] == PR and s.row.waiting_on["turns"] == [turn.id]
    card = s.row.ask["id"]
    # 再有一轮因为别的原因也交不出去：两轮都记着，CI 照旧等。
    await _speaks(s, "标题也改")
    first, second = await _turns(s.db, s.row)
    for each in (first, second):
        await work._close(s.db, s.row, "执行员工的运行时不可用", each.id, BASE)
        each.status = "failed"
    await s.db.commit()
    assert s.row.waiting_on["turns"] == [first.id, second.id]
    assert s.row.waiting_on["ci"]["pr_url"] == PR and s.row.ask["id"] == card
    await _ci(s)
    assert await _tick(s) == 1
    notes = "".join(t.payload["work_note"] for t in await _turns(s.db, s.row))
    assert SAID in notes and "标题也改" in notes and "全部通过" in notes


# ---- 暂停 ----------------------------------------


@pytest.mark.parametrize("paused", ["running", "retrying"])
async def test_waits_and_the_broken_note_both_survive_a_pause(db_session, monkeypatch, paused):
    """在等 CI，插进来的一轮断在暂停期间（或断了之后才暂停）：继续后说明和在等的都在，各一份。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    at = utcnow() + timedelta(hours=5)
    await _call(s, "wait_for", wake_at=at.isoformat())
    await _wait_ci(s, PR, PR8)
    turn = await _said(s, "page")
    await _opens(s, turn)
    if paused == "retrying":
        await _breaks(s, turn)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    if paused == "running":
        await _breaks(s, turn)
    else:
        # 排着等重来的那一轮随暂停停掉，马上被收走：说明已经留下了，不再记一遍。
        (stopped,) = await _turns(s.db, s.row)
        assert stopped.cancel_requested_at is not None and stopped.run_after <= utcnow()
        await _lost(s, stopped)
    before = dict(s.row.waiting_on)
    assert before["kind"] == "paused" and "turns" not in before

    # 暂停期间什么都不自动叫它、不动它的等待：到点重来、换了账号、CI 跑完、GitHub 有动静、巡检。
    await _ci(s)
    await _event(s.db, "pull_request", MERGED)
    later = utcnow() + timedelta(hours=6)
    assert await _tick(s) == 0
    assert await wakeups.quota_restored(s.db, later, bot_id=s.lead.id) == 0
    assert await wakeups.tick(s.db, later) == 0 and await patrol.tick(s.db, later) == 0
    await s.db.refresh(s.row)
    assert s.row.waiting_on == before and await _turns(s.db, s.row) == []

    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (resumed,) = await _turns(s.db, s.row)
    note = resumed.payload["work_note"]
    assert note.count(SAID) == 1 and "暂停期间 GitHub 上有这些动静" in note
    # 停下的那一轮的说明不算 GitHub 上的动静。
    assert note.index(SAID) < note.index("暂停期间 GitHub 上有这些动静")
    assert "github_wake" not in s.row.delivery
    await _opens(s, resumed)
    await _ends(s, resumed, "接着推。")
    assert [ci["number"] for ci in waits.cis(s.row.waiting_on)] == [7, 8]
    assert s.row.waiting_on["wake_at"] == at.isoformat()
    assert await _tick(s) == 1


async def test_what_was_paused_is_not_crowded_out_by_github_news(db_session, monkeypatch):
    """继续时还停在等人批准：停下那一轮的说明留到他答复之后，GitHub 动静再多也不挤掉、不省略它。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    long = SAID + "，" + "细" * 7000 + "，到此为止"
    assert await execute.resume(s.db, s.row, s.bob, long)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    service.ask_approve(s.row, s.alice.id, "删掉旧接口")
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await _breaks(s, turn)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    assert await _tick(s) == 0 and service.holds(s.row)
    for number in range(github_hooks.WAKES_MAX + 5):
        github_hooks._queue(s.row, utcnow(), f"第 {number} 条动静" + "x" * 900)
    s.row.ask, s.row.status, s.row.waiting_on = None, "in_progress", None
    await s.db.commit()
    assert await _tick(s) == 1
    (woke,) = await _turns(s.db, s.row)
    note = woke.payload["work_note"]
    assert SAID in note and "到此为止" in note and "第 14 条动静" in note
    assert "没列出来" in note  # 省略的只是更早的动静


# ---- CI 有结论，却叫不起来 ----------------------------------------


async def test_a_ci_result_that_cannot_be_handed_over_is_kept_and_retried(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    child = await _child(s)
    at = utcnow() + timedelta(hours=5)
    await _call(s, "wait_for", wake_on="any", wake_at=at.isoformat())
    await _wait_ci(s, PR, PR8)
    principal = await s.db.get(User, s.row.principal_user_id)
    principal.status = "disabled"
    await s.db.commit()
    await _ci(s)
    start = timedelta(minutes=2)
    assert await _tick(s, start) == 0 and await _turns(s.db, s.row) == []
    # 有结论的那个不再等，话留着；其余在等的一样不少。
    waiting = s.row.waiting_on
    assert [ci["number"] for ci in waits.cis(waiting)] == [8]
    assert waiting["codes"] == [child.code] and waiting["wake_at"] == at.isoformat()
    (kept,) = s.row.delivery["github_wake"]
    assert "全部通过" in kept["note"] and kept["tries"] == 1
    assert await _tick(s, start + MINUTE / 2) == 0

    principal.status = "active"
    await s.db.commit()
    assert await _tick(s, start + MINUTE * 1.1) == 1
    (woke,) = await _turns(s.db, s.row)
    assert "全部通过" in woke.payload["work_note"] and "github_wake" not in s.row.delivery
    await _runs_a_turn(s)
    waiting = s.row.waiting_on
    assert [ci["number"] for ci in waits.cis(waiting)] == [8]
    assert waiting["codes"] == [child.code] and waiting["wake_at"] == at.isoformat()
    await _child_done(s, child)
    (back,) = await _turns(s.db, s.row)
    assert back.payload["work_trigger"] == "resume"


@pytest.mark.parametrize("how", ["group", "page", "patrol"])
async def test_a_kept_ci_result_is_not_lost_with_the_turn_that_carried_it(
    db_session, monkeypatch, how
):
    """没交出去的结论跟着别的一轮一起交，那一轮又断了：重来时、并进别的一轮时都还带着。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s)
    principal = await s.db.get(User, s.row.principal_user_id)
    principal.status = "disabled"
    await s.db.commit()
    await _ci(s)
    assert await _tick(s) == 0
    principal.status = "active"
    await s.db.commit()
    if how == "patrol":
        note = f"{turns.PATROL_HEAD}{s.row.code} 有一阵没动静了。"
        start = {"bot": s.lead, "trigger": "patrol", "triggered_by": {}, "note": note}
        await execute.start(s.db, s.row, silent=True, **start)
        await s.db.commit()
        (turn,) = await _turns(s.db, s.row)
    else:
        turn = await _said(s, how)
    assert "全部通过" in turn.payload["work_note"] and "github_wake" not in s.row.delivery
    await _opens(s, turn)
    if how == "patrol":
        # 后面已经排着一轮：巡检的话不转达，跟着它的结论要转达。
        await execute.start(
            s.db,
            s.row,
            bot=s.lead,
            trigger="resume",
            triggered_by={},
            note="子任务好了",
            silent=True,
        )
        await s.db.commit()
        await _breaks(s, turn)
        (again,) = await _turns(s.db, s.row)
        assert turns.PATROL_HEAD not in again.payload["work_note"]
        assert "子任务好了" in again.payload["work_note"]
    else:
        await _breaks(s, turn)
        again = await _redone(s)
        assert SAID in again.payload["work_note"]
    assert again.payload["work_note"].count("全部通过") == 1


# ---- 额度 ----------------------------------------


async def test_an_account_switch_brings_a_ci_waiting_task_forward(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s, PR, PR8)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn, "rate_limited", "try again in 3 hours")
    before = dict(s.row.waiting_on)
    assert before["reason"] == "quota" and before["turns"] == [turn.id]
    now = utcnow()
    assert datetime.fromisoformat(before["resume_at"]) > now + timedelta(hours=2)
    assert await wakeups.tick(s.db, now + 2 * MINUTE) == 0

    assert await wakeups.quota_restored(s.db, now, bot_id=s.lead.id) == 1
    await s.db.commit()
    await s.db.refresh(s.row)
    after = s.row.waiting_on
    assert datetime.fromisoformat(after["resume_at"]) == now
    assert (after["kept"], after["turns"]) == (before["kept"], before["turns"])
    again = await _redone(s, timedelta(seconds=5))
    assert again.payload["work_trigger"] == "quota" and SAID in again.payload["work_note"]
    await _opens(s, again)
    await _ends(s, again, "改好了。")
    assert [ci["number"] for ci in waits.cis(s.row.waiting_on)] == [7, 8]
    await _ci(s)
    assert await _tick(s) == 1


# ---- 断了还没重来，有人直接找它 ----------------------------------------


async def test_speaking_to_it_directly_does_not_drop_the_broken_turn(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn, "rate_limited", "try again in 3 hours")
    # 带编号 @ 它：不经过调度员，直接开了一轮。
    direct = Task(
        bot_id=s.lead.id,
        kind="chat",
        user_id=s.alice.id,
        session_key=turn.session_key,
        dedupe_key="direct",
        payload={"serialize_session": True},
    )
    s.db.add(direct)
    await s.db.commit()
    await _opens(s, direct, speaker=s.alice)
    (again,) = await _turns(s.db, s.row)
    assert SAID in again.payload["work_note"]
    await _ends(s, direct, "好的，还在做。")
    # 直接找它的那一轮只是回答：断掉的那一轮接着做，之后接着等 CI。
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "queue")
    await _opens(s, again)
    await _ends(s, again, "改好了。")
    assert s.row.waiting_on["kind"] == "ci" and "turns" not in s.row.waiting_on


async def test_a_node_upgrade_brings_the_broken_note_along(db_session, monkeypatch):
    """缺命令断到次数用完、停下等人，节点升级后平台自动接着做：断掉那一轮的话一起带上。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    turn = await _said(s, "page")
    monkeypatch.setattr(wakeups, "MAX_STREAK", 1)
    await _opens(s, turn)
    await _breaks(s, turn, body="coreman-worktree: command not found")
    waiting = s.row.waiting_on
    assert waiting["auto"]["cause"] == "command" and waiting["turns"] == [turn.id]
    for node in await s.db.scalars(select(RuntimeNode)):
        node.version = "next"
    await s.db.commit()
    assert await wakeups.tick(s.db, utcnow() + 2 * MINUTE) == 1
    await s.db.commit()
    # 他在等回话：那句不并进平台叫起来的、不出声的一轮，照原样重来；平台的话并进它。
    (again,) = await _turns(s.db, s.row)
    assert SAID in again.payload["work_note"] and again.payload["work_trigger"] == "comment"
    assert not again.payload["work_silent"]


async def test_a_child_result_that_cannot_be_handed_back_keeps_the_broken_turn(
    db_session, monkeypatch
):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    child = await _child(s)
    await _stuck(s)
    s.row.waiting_on = {**s.row.waiting_on, "codes": [child.code]}
    turn = await _said(s, "group")
    monkeypatch.setattr(wakeups, "MAX_STREAK", 1)
    await _opens(s, turn)
    await _breaks(s, turn)
    assert s.row.waiting_on["turns"] == [turn.id] and s.row.waiting_on["codes"] == [child.code]
    principal = await s.db.get(User, s.row.principal_user_id)
    principal.status = "disabled"
    await _child_done(s, child)
    await s.db.refresh(s.row)
    assert "没能交回" in s.row.waiting_on["human_text"]
    assert s.row.waiting_on["turns"] == [turn.id]


# ---- 缺命令停下、又攒着 GitHub 动静 ----------------------------------------


async def test_a_node_upgrade_brings_both_the_broken_note_and_kept_news(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    turn = await _said(s, "group")
    turn.payload = {**turn.payload, "work_silent": True}
    monkeypatch.setattr(wakeups, "MAX_STREAK", 1)
    await _opens(s, turn)
    await _breaks(s, turn, body="coreman-worktree: command not found")
    kept = {"at": utcnow().isoformat(), "note": "PR 冲突了", "tries": 4}
    s.row.delivery = {**(s.row.delivery or {}), "github_wake": [kept]}
    for node in await s.db.scalars(select(RuntimeNode)):
        node.version = "next"
    await s.db.commit()
    woke = await _redone_all(s)
    notes = "\n".join(t.payload["work_note"] for t in woke)
    assert notes.count(SAID) == 1 and notes.count("PR 冲突了") == 1
    # 这几轮再断，两样都还在。
    monkeypatch.setattr(wakeups, "MAX_STREAK", 5)
    originals = [await turns.original_note(s.db, t) for t in woke]
    assert sum(o.count(SAID) for o in originals) == 1
    assert sum(o.count("PR 冲突了") for o in originals) == 1


async def _redone_all(s) -> list[Task]:
    assert await wakeups.tick(s.db, utcnow() + 2 * MINUTE) == 1
    await s.db.commit()
    await s.db.refresh(s.row)
    return await _turns(s.db, s.row)


# ---- 它说了接着等原来的，之后断了 ----------------------------------------


async def test_a_turn_that_chose_to_keep_waiting_is_not_redone(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _wait_ci(s)
    turn = await _said(s, "page")
    await _opens(s, turn)
    assert (await _call(s, "wait_for"))["ok"]
    await s.db.commit()
    await _breaks(s, turn)
    # 已经安排完才断的：接着等 CI，不把做过的再做一遍。
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "ci")
    assert await _turns(s.db, s.row) == []


# ---- 原消息撤回 ----------------------------------------


async def _group_message(s, text: str) -> WorkTaskMessage:
    """群里一句话交给了它（排了一轮），平台记着它依据的是这条消息。"""
    event = await _message(s.db, s.row, s.lead, timedelta())
    event.payload = {"parts": [{"type": "text", "text": text}]}
    await dispatch.hand_off(
        s.db, s.row, event_id=event.id, requester_pid="ou_bob", note=f"他要：{text}"
    )
    mark = WorkTaskMessage(
        work_task_id=s.row.id,
        bot_id=s.lead.id,
        event_id=event.id,
        chat_id=s.row.chat_id,
        message_id=event.platform_msg_id,
        sender_pid="ou_alice",
        content=text,
        alive_at=utcnow() - MINUTE,
    )
    s.db.add(mark)
    await s.db.commit()
    return mark


async def _stopped(s, *running: Task) -> None:
    """被停掉的几轮由工作进程收走：正在做的，和还排着的。"""
    for turn in [*running, *await _turns(s.db, s.row)]:
        await s.db.refresh(turn)
        assert turn.cancel_requested_at is not None
        await _lost(s, turn)


@pytest.mark.parametrize("paused_first", [False, True])
async def test_recalled_words_do_not_come_back_but_others_do(db_session, monkeypatch, paused_first):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    # 任务页上有人说了一句，那一轮断了；群里那条消息带起的一轮把它的话并了进去。
    assert await execute.resume(s.db, s.row, s.bob, SAID)
    await s.db.commit()
    (first,) = await _turns(s.db, s.row)
    await _opens(s, first)
    await _breaks(s, first)
    mark = await _group_message(s, "把旧接口删掉")
    (turn,) = await _turns(s.db, s.row)
    assert SAID in turn.payload["work_note"]
    if paused_first:
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await sources.recalled(s.db, s.row, mark, utcnow(), BASE)
    await s.db.commit()
    assert s.row.waiting_on["kind"] == "paused"
    await _stopped(s)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (resumed,) = await _turns(s.db, s.row)
    note = resumed.payload["work_note"]
    assert "旧接口" not in note and note.count(SAID) == 1


async def test_a_recall_keeps_the_note_of_a_turn_waiting_to_be_redone(db_session, monkeypatch):
    """撤回时别人的一轮断了、正等着重来：那一轮的话留到继续之后。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    mark = await _group_message(s, "把旧接口删掉")
    await _runs_a_turn(s, "删好了。")
    for each in await _turns(s.db, s.row):  # 没安排下一步时平台叫的一轮
        await _opens(s, each)
        await _ends(s, each)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn)
    assert s.row.waiting_on["turns"] == [turn.id]
    await sources.recalled(s.db, s.row, mark, utcnow(), BASE)
    await s.db.commit()
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (resumed,) = await _turns(s.db, s.row)
    assert resumed.payload["work_note"].count(SAID) == 1


async def test_a_resend_replaces_the_recalled_words(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    mark = await _group_message(s, "查上周的退货率")
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await sources.recalled(s.db, s.row, mark, utcnow(), BASE)
    await s.db.commit()
    await _stopped(s, turn)
    again = await _message(s.db, s.row, s.lead, timedelta())
    again.payload = {"parts": [{"type": "text", "text": "查上个月的退货率"}]}
    await s.db.commit()
    await sources.review(s.db, s.row, mark, BASE)
    await s.db.commit()
    # 重发的是别人：代表人的一轮接着做没做完的，重发的内容另排一轮。
    his, resent = await _turns(s.db, s.row)
    assert "查上个月的退货率" in resent.payload["work_note"]
    assert "查上个月的退货率" not in his.payload["work_note"]
    for each in (his, resent):
        assert turns.KEPT_HEAD.strip() not in each.payload["work_note"]


async def test_what_was_kept_survives_a_recall_after_continuing(db_session, monkeypatch):
    """派给员工直接办的事：点了继续的那一轮挂在原消息上、带着停下那一轮的话；这时原消息撤回，
    只去掉原消息，带着的话还在。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    mark = await _group_message(s, "把旧接口删掉")
    (turn,) = await _turns(s.db, s.row)
    await _ends(s, turn)
    for each in await _turns(s.db, s.row):
        await _ends(s, each)
    turn = await _said(s, "page")
    await _opens(s, turn)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await _stopped(s, turn)
    note = "点了「继续推进」："
    await sources.hand_back(s.db, s.row, mark.event_id, note, kept=github_hooks.take_wakes(s.row))
    await s.db.commit()
    (resumed,) = await _turns(s.db, s.row)
    assert SAID in resumed.payload["work_note"]
    await sources.recalled(s.db, s.row, mark, utcnow(), BASE)
    await s.db.commit()
    await _stopped(s)
    kept = github_hooks.take_wakes(s.row)
    assert kept.count(SAID) == 1 and "旧接口" not in kept


# ---- 牵头的停在重来、暂停时，子任务先有了结果 ----------------------------------------


REPORT = "A 的汇报正文"


@pytest.mark.parametrize("wake_on", ["any", "all"])
@pytest.mark.parametrize("how", ["reaped", "quota", "paused"])
async def test_a_child_done_while_the_lead_is_stopped_is_handed_back(
    db_session, monkeypatch, how, wake_on
):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    a, b = await _child(s, "A"), await _child(s, "B")
    await _call(s, "wait_for", wake_on=wake_on)
    await _finish_runs(s.db, s.row)
    if how == "paused":
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    else:
        github_hooks._queue(s.row, utcnow(), "PR 有动静")
        await s.db.commit()
        assert await _tick(s) == 1
        (turn,) = await _turns(s.db, s.row)
        await _opens(s, turn)
        if how == "reaped":
            await _lost(s, turn)
        else:
            await _breaks(s, turn, "rate_limited", "try again in 3 hours")
        assert s.row.waiting_on["kind"] == "retry"
    before = dict(s.row.waiting_on)
    a.report = REPORT
    await _child_done(s, a)
    await s.db.refresh(s.row)
    # 停着时不叫它、不动它的等待。
    assert s.row.waiting_on == before and await _turns(s.db, s.row) == []

    if how == "paused":
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
        (turn,) = await _turns(s.db, s.row)
    else:
        turn = await _redone(s, timedelta(hours=4))
    told = await _opens(s, turn)
    if wake_on == "any":
        # 接着做的这一轮就带着它的结果，不另排一轮。
        assert told.count(REPORT) == 1 and f"{b.code} 已经有结果" not in told
        await _ends(s, turn, "接着等。")
    else:
        assert f"{a.code} 已经有结果" in told and f"{b.code} 已经有结果" not in told
        await _ends(s, turn, "接着等。")
        # 说好都有结果再叫：接着等 B，到时两件一起交。
        assert await _turns(s.db, s.row) == []
        assert set(s.row.waiting_on["codes"]) == {a.code, b.code}
        await _child_done(s, b)
        (back,) = await _turns(s.db, s.row)
        assert back.payload["work_trigger"] == "resume" and REPORT in back.payload["work_note"]
        told = await _opens(s, back)
        assert "已经有结果，平台" not in told
        await _ends(s, back, "接着等。")
    # 只交一次。
    assert all(REPORT not in t.payload["work_note"] for t in await _turns(s.db, s.row))
    if wake_on == "any":
        assert s.row.waiting_on["codes"] == [b.code]


@pytest.mark.parametrize("tool", ["wait_for", "wait_for_ci"])
async def test_waiting_again_keeps_the_result_that_came_meanwhile(db_session, monkeypatch, tool):
    """接着做的那一轮又登记了等待：这一轮跑着时先有结果的那件也算，这一轮结束就交回。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    a, _ = await _child(s, "A"), await _child(s, "B")
    await _call(s, "wait_for", wake_on="any")
    await _finish_runs(s.db, s.row)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume") == "work_task_resumed"
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    a.report = REPORT
    await _child_done(s, a)
    args = {"wake_on": "any"} if tool == "wait_for" else {"pr_url": PR}
    assert (await _call(s, tool, **args))["ok"]
    await _ends(s, turn, "接着等。")
    (back,) = await _turns(s.db, s.row)
    assert REPORT in back.payload["work_note"]


async def test_a_stuck_child_already_handed_back_is_not_handed_back_again(db_session, monkeypatch):
    """停下等人的子任务交回过一次了：之后别的事叫起来的一轮结束，不再把它交一遍。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    a, _ = await _child(s, "A"), await _child(s, "B")
    await _call(s, "wait_for", wake_on="any")
    await _finish_runs(s.db, s.row)
    service.stuck(a, "缺权限", handler=None, candidates=[])
    await flow.settle(
        s.db, a, before_ask=None, before_status="in_progress", actor_id=None, base_url=BASE
    )
    await s.db.commit()
    assert "缺权限" in (await _runs_a_turn(s, "知道了，接着等。"))
    for _ in range(2):
        await _said(s, "page")
        await _runs_a_turn(s, "好的。")
        assert await _turns(s.db, s.row) == []


# ---- 重来的一轮还没轮到，任务先交付了 ----------------------------------------


async def test_a_delivery_waits_for_words_still_to_be_redone(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    child = await _child(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    s.row.goal_kind = "operation"
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn)
    (later,) = await _turns(s.db, s.row)
    assert later.payload["work_redo"]
    await _child_done(s, child)
    (back,) = [t for t in await _turns(s.db, s.row) if t.id != later.id]
    await _opens(s, back)
    await _delivers(s, back)
    # 他说的话还没做：这次先不算交付，马上轮到那一轮，做完再交付。
    assert (s.row.status, s.row.waiting_on["kind"], s.row.ask) == ("waiting", "queue", None)
    await s.db.refresh(later)
    assert later.status == "queued" and later.run_after <= utcnow()
    assert "先不算交付" in await _opens(s, later)
    await _delivers(s, later)
    assert s.row.status in ("review", "done") and await _turns(s.db, s.row) == []


async def _delivers(s, turn: Task) -> None:
    s.turn = turn
    done = {
        "result": "都做完了",
        "output": "见任务页",
        "digest": "做完了",
        "report": "子任务都做完了",
    }
    made = await _call(s, "submit_result", **done)
    assert made.get("ok"), made
    await _ends(s, turn, f"{s.row.code} 完成：都做完了")


async def test_a_patrol_to_be_redone_does_not_hold_up_a_delivery(db_session, monkeypatch):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    child = await _child(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    s.row.goal_kind = "operation"
    note = f"{turns.PATROL_HEAD}{s.row.code} 有一阵没动静了。"
    await execute.start(
        s.db,
        s.row,
        bot=s.lead,
        trigger="patrol",
        triggered_by={},
        note=note,
        silent=True,
        wake=True,
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    s.row.waiting_on = {"kind": "task", "codes": [child.code]}
    await _opens(s, turn)
    await _breaks(s, turn)
    (later,) = await _turns(s.db, s.row)
    assert later.payload["work_redo"]
    await _child_done(s, child)
    (back,) = [t for t in await _turns(s.db, s.row) if t.id != later.id]
    await _opens(s, back)
    await _delivers(s, back)
    assert s.row.status in ("review", "done") and await _turns(s.db, s.row) == []


@pytest.mark.parametrize("status", ["review", "done"])
async def test_a_closed_task_is_not_reopened_by_a_redone_turn(db_session, monkeypatch, status):
    """断掉的一轮排在以后，人先把这件事标完成了：到时间不再做，任务不动。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _child(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn)
    (later,) = await _turns(s.db, s.row)
    s.row.status, s.row.waiting_on = status, None
    await s.db.commit()
    ctx = SimpleNamespace(task=later, public_base_url=BASE)
    assert await work.resolve(s.db, ctx) is None
    await s.db.commit()
    await s.db.refresh(later)
    assert later.status == "cancelled" and s.row.status == status


async def test_words_folded_into_a_patrol_are_not_dropped_with_it(db_session, monkeypatch):
    """巡检的一轮和人说的话都断在额度上、并成了一轮：之后再并进别的一轮，人说的话还在。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    child = await _child(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    note = f"{turns.PATROL_HEAD}{s.row.code} 有一阵没动静了。"
    kept = dict(s.row.waiting_on)
    await execute.start(
        s.db, s.row, bot=s.lead, trigger="patrol", triggered_by={}, note=note, silent=False
    )
    await s.db.commit()
    (patrolled,) = await _turns(s.db, s.row)
    s.row.waiting_on = kept
    await _opens(s, patrolled)
    await _breaks(s, patrolled, "rate_limited", "try again in 3 hours")
    (later,) = await _turns(s.db, s.row)
    said = await _another_turn(s, later)
    await _opens(s, said)
    await _breaks(s, said, "rate_limited", "try again in 3 hours")
    (only,) = await _turns(s.db, s.row)
    assert only.id == later.id and SAID in only.payload["work_note"]
    await s.db.commit()
    await _child_done(s, child)
    s.row.goal_kind = "operation"
    (back,) = [t for t in await _turns(s.db, s.row) if t.id != later.id]
    await _opens(s, back)
    await _delivers(s, back)
    assert s.row.waiting_on["kind"] == "queue"


async def _another_turn(s, later: Task) -> Task:
    """又排了一轮人说的话，没有并走排在以后的那一轮。"""
    turn = Task(
        bot_id=s.lead.id,
        kind="chat",
        user_id=later.user_id,
        session_key=later.session_key,
        dedupe_key="another",
        payload={
            **{k: v for k, v in later.payload.items() if k in ("work_task_id", "bot_key")},
            "platform_user_id": later.payload["platform_user_id"],
            "work_trigger": "comment",
            "work_note": SAID,
            "serialize_session": True,
        },
    )
    s.db.add(turn)
    await s.db.commit()
    return turn


# ---- 员工后面还排着重来的一轮，只答了一句话 ----------------------------------------


def _direct(s, turn: Task) -> Task:
    """带编号 @ 它：不经过调度员，直接开的一轮。"""
    return Task(
        bot_id=s.lead.id,
        kind="chat",
        user_id=s.alice.id,
        session_key=turn.session_key,
        dedupe_key="direct",
        payload={"serialize_session": True},
    )


@pytest.mark.parametrize("fired", [False, True])
async def test_answering_a_question_does_not_finish_the_broken_work(db_session, monkeypatch, fired):
    """员工做到一半断了，重来的那一轮还没轮到，先答了一句直接找它的话：不算做完。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    waits.drop(s.row, prs=[PR])
    turn.payload = {**turn.payload, "work_note": "把两步提交做完"}
    direct = _direct(s, turn)
    if fired:
        # 停着等重来时他 @ 了它，还没开始，重来的时间先到了。
        await _breaks(s, turn)
        s.db.add(direct)
        await s.db.commit()
        assert await wakeups.tick(s.db, utcnow() + 2 * MINUTE) == 1
    else:
        s.db.add(direct)
        await s.db.commit()
        await _lost(s, turn)
    await s.db.commit()
    await _opens(s, direct, speaker=s.alice)
    await _ends(s, direct, "还在做，大概半小时。")
    assert (s.row.status, s.row.waiting_on["kind"]) == ("waiting", "queue")
    (again,) = await _turns(s.db, s.row)
    assert "把两步提交做完" in again.payload["work_note"] and again.run_after <= utcnow()
    await _opens(s, again)
    await _ends(s, again, f"{s.row.code} 完成：两步都提交了")
    assert s.row.status == "done" and await _turns(s.db, s.row) == []


# ---- CI 有结论，员工怎么都叫不起来 ----------------------------------------


@pytest.mark.parametrize("why", ["employee", "principal"])
@pytest.mark.parametrize("how", ["comment", "page"])
async def test_an_employee_stopped_by_an_undeliverable_ci_can_be_called_again(
    db_session, monkeypatch, why, how
):
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    turn = await _employee_in_a_turn(s)
    s.row.parent_id = s.row.root_id = s.row.requester_bot_id = s.row.dispatcher_bot_id = None
    s.row.requester_user_id = s.alice.id
    s.row.principal_user_id = s.bob.id
    await _ends(s, turn, "在等 CI。")
    if why == "employee":
        s.lead.enabled = False
    else:
        # 代表人离职了，由发起人接手。
        s.row.principal_pinned, s.bob.status = False, "disabled"
    await _ci(s)
    for minutes in (2, 4, 10, 30):
        assert await _tick(s, MINUTE * minutes) == 0
    # 停下等人，写明为什么；不是没人管的「进行中」。
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "human"
    assert "没能交回" in s.row.waiting_on["human_text"] and s.row.ask is None
    assert s.row.waiting_on["user_id"] == str(s.alice.id)
    s.lead.enabled = True
    await s.db.commit()
    if how == "comment":
        assert await execute.resume(s.db, s.row, s.alice, "接着做吧")
    else:
        await execute.drive_start(s.db, s.row, s.alice)
    await s.db.commit()
    (woke,) = await _turns(s.db, s.row)
    assert "全部通过" in woke.payload["work_note"]
    await _opens(s, woke)
    await _ends(s, woke, f"{s.row.code} 完成：合并好了")
    assert s.row.status == "done"


# ---- 补话和换账号同时发生 ----------------------------------------


async def test_a_comment_and_an_account_switch_do_not_deadlock(db_engine, db_session, monkeypatch):
    """排着一轮等额度重来的：补话要动那一轮、再排新的一轮；换账号先锁员工、再动那一轮。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    await _child(s)
    await _call(s, "wait_for")
    await _finish_runs(s.db, s.row)
    turn = await _said(s, "page")
    await _opens(s, turn)
    await _breaks(s, turn, "rate_limited", "try again in 3 hours")
    row_id, bob_id, bot_id = s.row.id, s.bob.id, s.lead.id
    await s.db.commit()
    factory, locked = make_session_factory(db_engine), asyncio.Event()

    async def switch() -> int:
        async with factory() as session:
            bot = await session.get(Bot, bot_id)
            await session.refresh(bot, with_for_update=True)
            locked.set()
            await asyncio.sleep(0.5)
            woke = await tasks.wake_quota_waiters(session, bot_id=bot_id)
            await session.commit()
            return woke

    async def comment() -> bool:
        await locked.wait()
        async with factory() as session:
            row = await session.get(WorkTask, row_id, with_for_update=True)
            done = await execute.resume(session, row, await session.get(User, bob_id), "再改个标题")
            await session.commit()
            return done

    assert await asyncio.wait_for(asyncio.gather(switch(), comment()), 20) == [1, True]
    # 换账号先把那一轮提前到现在：他后补的并进它，两句都在，顺序不乱。
    (both,) = await _turns(s.db, s.row)
    note = both.payload["work_note"]
    assert note.index(SAID) < note.index("再改个标题")
