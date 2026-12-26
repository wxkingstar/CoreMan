"""人暂停了的事，只有人明确要求继续才接着做：过截止、在群里 @ 它、GitHub 动静都不算。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    InboundEvent,
    Task,
    WorkTask,
    WorkTaskEvent,
    WorkTaskMessage,
    WorkTaskRun,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    due,
    execute,
    flow,
    handover,
    patrol,
    progress,
    service,
    ship,
    sources,
    view,
    wakeups,
)
from coreman.runtime.worker.chat import work
from tests.fakes.github import RUN_URL
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import _handed_to_staff, _message, _turns
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import (
    CIPHER,
    PROD,
    SAND,
    Case,
    _case,
    _push,
)

PAUSED = {"kind": "paused", "human_text": "alice暂停了"}


async def _give_work(db_session, row, lead, turn, staff, title: str = "改页面") -> WorkTask:
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {"title": title, "brief": "b", "assignee": {"type": "bot", "id": str(staff.id)}},
    )
    assert made.get("code"), made
    return await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))


async def _said(db_session, row: WorkTask, bot, person, text: str, **payload: Any):
    """有人在群里 @ 执行员工、续进了这件事的会话：开始这一轮，返回（回合, 本轮块）。"""
    event = await _message(db_session, row, bot, timedelta(0))
    event.payload = {"parts": [{"type": "text", "text": text}]}
    turn = Task(
        bot_id=bot.id,
        kind="chat",
        session_key=f"work:{row.code}",
        status="running",
        inbound_event_id=event.id,
        payload=payload,
    )
    db_session.add(turn)
    await db_session.flush()
    ctx = SimpleNamespace(
        work_choice=None, task=turn, public_base_url=BASE, cipher=None, work_board={}
    )
    ctx.work_board = {(bot.id, row.chat_id or ""): "公告"}
    intake = SimpleNamespace(
        model=None,
        session_key=f"work:{row.code}",
        bot=bot,
        inbound=event,
        text=text,
        chat_type="group",
        verbosity=4,
        speaker=SimpleNamespace(user_id=person.id, display_name=person.display_name),
    )
    await work.drive_follow_up(db_session, ctx, intake)
    note = await work.note(db_session, ctx, intake)
    await work.mark_started(db_session, ctx, intake)
    await db_session.commit()
    return turn, note


async def _answered(db_session, row: WorkTask, bot, turn: Task, body: str, status="success"):
    state = await work.settle_turn(
        db_session,
        code=row.code,
        bot_id=bot.id,
        chat_task_id=turn.id,
        body=body,
        log_status=status,
        error_message=None,
        base_url=BASE,
    )
    turn.status = "succeeded"
    await db_session.commit()
    return state


# ---- A 过截止 --------------------------------------------------------------------------------


async def test_a_paused_task_past_its_deadline_stays_paused(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """过了截止也不叫醒，截止提醒照旧发给人；继续之后巡检照常叫。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.due_at = utcnow() - timedelta(minutes=1)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    paused = dict(row.waiting_on)
    assert await patrol.judge(db_session, row, utcnow()) is None
    assert await patrol.tick(db_session, utcnow()) == 0
    await db_session.commit()
    await db_session.refresh(row)
    assert progress.is_paused(row) and row.waiting_on == paused
    assert await _turns(db_session, row) == []

    # 人照旧收到一次截止提醒，任务不动。
    assert await due.tick(db_session, utcnow(), BASE) == 1
    assert await due.tick(db_session, utcnow(), BASE) == 0
    await db_session.commit()
    assert progress.is_paused(row)

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await db_session.commit()
    assert await patrol.tick(db_session, utcnow()) == 1
    (woke,) = await _turns(db_session, row)
    assert patrol.OVERDUE_HEAD in woke.payload["work_note"]


async def test_a_pause_while_the_patrol_is_thinking_is_kept(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """判断要不要叫醒时人点了暂停：不能拿之前读到的状态把它盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    row.due_at = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    row_id = row.id

    async def slow(*args: Any) -> bool:
        async with make_session_factory(db_engine)() as other:
            mine = await other.get(WorkTask, row_id, with_for_update=True)
            mine.status, mine.waiting_on = "waiting", PAUSED
            await other.commit()
        return True

    monkeypatch.setattr(patrol, "_needs_lead", slow)
    assert await patrol.tick(db_session, utcnow()) == 0
    await db_session.commit()
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)
    assert await _turns(db_session, row) == []


# ---- B 在群里接着找它 --------------------------------------------------------------------------


@pytest.mark.parametrize("direct", [False, True])
async def test_talking_to_the_employee_keeps_the_pause(
    db_session, monkeypatch: pytest.MonkeyPatch, direct: bool
):
    """带编号 @ 它、回复它的任务回复：照常回答，任务仍暂停，他的话留着，继续那一轮看得到。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    if direct:
        await _handed_to_staff(db_session, row, lead, staff)
    worker = staff[0] if direct else lead
    row.principal_pinned = False
    # 说话的不是代表人：平时会换成以他的身份做，暂停着的不换。
    asker = next(p for p in (alice, bob) if p.id != row.principal_user_id)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    paused, principal = dict(row.waiting_on), row.principal_user_id
    text = f"{row.code} 导出先按自然月"
    key = await work.continued(db_session, worker, row.chat_id, text, None, speaker_id=asker.id)
    assert key == f"work:{row.code}"

    mine, note = await _said(db_session, row, worker, asker, text)
    assert progress.is_paused(row) and row.waiting_on == paused
    assert row.principal_user_id == principal
    assert "还暂停着" in note and "继续推进" in note
    state = await _answered(db_session, row, worker, mine, "好的，记下了")
    assert "还暂停着" in state and "继续推进" in state
    assert progress.is_paused(row) and row.waiting_on == paused
    run = await db_session.scalar(select(WorkTaskRun).where(WorkTaskRun.chat_task_id == mine.id))
    assert run.ended_at is not None and run.outcome == "好的，记下了"
    assert await _turns(db_session, row) == []

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    (woke,) = await _turns(db_session, row)
    event = await db_session.get(InboundEvent, woke.inbound_event_id)
    ctx = SimpleNamespace(work_choice=None, task=woke, public_base_url=BASE, cipher=None)
    ctx.work_board = {(worker.id, row.chat_id): "公告"}
    intake = SimpleNamespace(
        model=None,
        session_key=f"work:{row.code}",
        bot=worker,
        inbound=event,
        text="",
        chat_type="group",
        verbosity=4,
        speaker=SimpleNamespace(user_id=alice.id, display_name="alice"),
    )
    note = await work.note(db_session, ctx, intake)
    assert "导出先按自然月" in note and "还暂停着" not in note
    await work.mark_started(db_session, ctx, intake)
    assert row.status == "in_progress" and row.waiting_on is None


async def test_the_turn_stopped_by_the_pause_stays_cancelled(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """点暂停停掉的那一轮收尾：不写状态行，记成被停掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    mine, _ = await _said(db_session, row, lead, alice, f"{row.code} 看下")
    await _click(db_session, lead, cipher, row, "alice", "pause")
    assert await _answered(db_session, row, lead, mine, "做到一半", status="cancelled") is None
    run = await db_session.scalar(select(WorkTaskRun).where(WorkTaskRun.chat_task_id == mine.id))
    assert run.status == "cancelled" and progress.is_paused(row)


async def test_a_pause_while_the_turn_is_starting_is_kept(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """准备这一轮时人点了暂停：开始处理不能把它盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等补充"}
    await db_session.commit()
    row_id, prepare = row.id, work.note

    async def slow(*args: Any) -> str | None:
        note = await prepare(*args)
        async with make_session_factory(db_engine)() as other:
            mine = await other.get(WorkTask, row_id, with_for_update=True)
            mine.status, mine.waiting_on = "waiting", PAUSED
            await other.commit()
        return note

    monkeypatch.setattr(work, "note", slow)
    await _said(db_session, row, lead, alice, f"{row.code} 看下")
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)


async def test_a_turn_that_cannot_be_handed_over_keeps_the_pause(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """员工停用了，排着的那一轮交不出去：只记一笔，不把暂停改成等人。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    paused = dict(row.waiting_on)
    await work._close(db_session, row, "执行员工已停用", turn.id)
    assert row.status == "waiting" and row.waiting_on == paused


async def test_the_same_message_is_kept_once(db_session, monkeypatch: pytest.MonkeyPatch):
    """暂停前说的话续出来的一轮（确认卡点了、额度恢复）：不当成暂停期间说的新话。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    mine, _ = await _said(db_session, row, lead, alice, f"{row.code} 改掉旧文案")
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _answered(db_session, row, lead, mine, "", status="cancelled")
    again = Task(
        bot_id=lead.id,
        kind="chat",
        session_key=f"work:{row.code}",
        status="running",
        inbound_event_id=mine.inbound_event_id,
        payload={"systems_result": {}},
    )
    db_session.add(again)
    await db_session.flush()
    event = await db_session.get(InboundEvent, mine.inbound_event_id)
    ctx = SimpleNamespace(work_choice=None, task=again, public_base_url=BASE)
    speaker = SimpleNamespace(user_id=alice.id, display_name="alice")
    intake = SimpleNamespace(
        model=None,
        session_key=f"work:{row.code}",
        bot=lead,
        inbound=event,
        text="改掉旧文案",
        speaker=speaker,
    )
    await work.mark_started(db_session, ctx, intake)
    await db_session.commit()
    assert progress.is_paused(row)
    kept = await db_session.scalars(
        select(WorkTaskEvent.id).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.human_text.contains("旧文案")
        )
    )
    assert list(kept) == []


async def test_asking_a_subtask_while_the_goal_is_paused_does_not_merge(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """整件事暂停着，有人 @ 做子任务的员工：不把放行人点过的合并、发布交给它直接做。"""
    case = await _case(db_session, monkeypatch, [SAND])
    row = case.row
    child = await _staff_child(case)

    async def cleared(*args: Any) -> list[str]:
        return ["bob点过同意，合并 PR"]

    monkeypatch.setattr(work.ship, "cleared", cleared)
    worker = await db_session.get(Bot, child.assignee_bot_id)
    _, note = await _said(db_session, child, worker, case.bob, f"{child.code} 合并吧")
    assert "直接做，不用再请他确认" in note
    row.status, row.waiting_on = "waiting", PAUSED
    await db_session.commit()
    _, note = await _said(db_session, child, worker, case.bob, f"{child.code} 合并吧")
    assert "bob点过同意" not in note and f"{row.code} 暂停着" in note
    assert progress.is_paused(row)


async def _staff_child(case: Case) -> WorkTask:
    staff = await case.db.scalar(
        select(Bot).where(Bot.id != case.lead.id, Bot.group_role != "dispatcher")
    )
    child = await _give_work(case.db, case.row, case.lead, case.turn, staff)
    child.platform, child.chat_id = case.row.platform, case.row.chat_id
    await case.db.commit()
    return child


# ---- C 其余入口 --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_task", {"title": "t", "brief": "b"}),
        ("ask_human", {"question": "q", "context": "c"}),
        ("wait_for", {}),
        ("wait_for_ci", {"pr_url": "https://github.com/o/r/pull/7"}),
        ("wait_for_approval", {"what": "发布单"}),
        ("handoff_task", {}),
        ("request_approval", {}),
        ("report_stuck", {}),
        ("submit_result", {"result": "r", "output": "o", "digest": "d", "report": "r"}),
        ("restart_task", {}),
        ("request_feishu_access", {"purpose": "建表"}),
    ],
)
async def test_the_answering_turn_cannot_push_a_paused_task(
    db_session, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any]
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    paused = dict(row.waiting_on)
    refused = await _use(db_session, row, lead, turn, tool, args)
    assert refused["error"] == "refused" and "继续推进" in refused["message"]
    assert progress.is_paused(row) and row.waiting_on == paused
    # 看、记、关掉不受影响。
    assert "attachments" in await _use(db_session, row, lead, turn, "list_attachments", {})


async def test_nothing_starts_a_paused_task(db_session, monkeypatch: pytest.MonkeyPatch):
    """不管从哪条路要排一轮，暂停着就排不上，说清楚怎么继续。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    for trigger in ("patrol", "resume", "retry", "quota", "runtime", "approval", "github"):
        with pytest.raises(service.WorkTaskError, match="继续推进"):
            await execute.start(db_session, row, bot=lead, trigger=trigger, triggered_by={})
    assert progress.is_paused(row) and await _turns(db_session, row) == []


async def test_continuing_from_the_task_page(db_session, monkeypatch: pytest.MonkeyPatch):
    """没有进展卡的事也要有地方点继续：任务页上能管这件事的人点了，和进展卡上点一样。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    news = {"at": utcnow().isoformat(), "note": "PR 和主干冲突了"}
    row.delivery = {**(row.delivery or {}), "github_wake": [news]}
    await db_session.commit()
    principal = row.principal_user_id
    carol = await _person(db_session, "carol")
    shown = view.task_out(row, {}, alice)
    assert shown["can_resume"] is True and shown["now"] == "alice暂停了，要接着做点「继续推进」"
    assert view.task_out(row, {}, carol)["can_resume"] is False
    with pytest.raises(service.WorkTaskError, match="管理员"):
        await execute.drive_start(db_session, row, carol)
    assert progress.is_paused(row) and await _turns(db_session, row) == []

    await execute.drive_start(db_session, row, alice)
    await db_session.commit()
    (woke,) = await _turns(db_session, row)
    assert not progress.is_paused(row) and row.principal_user_id == principal
    assert "PR 和主干冲突了" in woke.payload["work_note"] and "github_wake" not in row.delivery
    assert view.task_out(row, {}, alice)["can_resume"] is False


async def test_continuing_from_the_task_page_that_cannot_start(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """代表人停用了排不上：说清原因，仍旧暂停，攒着的话不丢。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _click(db_session, lead, cipher, row, "alice", "pause")
    await _finish_runs(db_session, row)
    row.delivery = {**(row.delivery or {}), "github_wake": [{"at": "", "note": "冲突了"}]}
    row.principal_user_id = None
    await db_session.commit()
    before = (dict(row.waiting_on), dict(row.delivery))
    with pytest.raises(service.WorkTaskError, match="没有代表人"):
        await execute.drive_start(db_session, row, alice)
    assert (row.waiting_on, row.delivery) == before and progress.is_paused(row)
    # 进展卡上点也一样，原因留在任务上，不只说再点一次。
    out = await _click(db_session, lead, cipher, row, "alice", "resume")
    assert out == "work_task_resume_failed"
    assert progress.is_paused(row) and "没有代表人" in row.waiting_on["human_text"]
    assert row.delivery == before[1]


async def test_a_child_result_does_not_undo_a_pause_made_meanwhile(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """子任务交回结果时，牵头那件是没锁着先读出来的：人刚点了暂停的，以暂停为准。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    child = await _give_work(db_session, row, lead, turn, staff[0])
    child.status, child.summary = "done", "改好了"
    row.status = "waiting"
    row.waiting_on = {"kind": "task", "codes": [child.code], "human_text": "等子任务"}
    await db_session.commit()
    await _finish_runs(db_session, row)
    await db_session.refresh(row)
    async with make_session_factory(db_engine)() as other:
        mine = await other.get(WorkTask, row.id, with_for_update=True)
        mine.waiting_on = PAUSED
        await other.commit()
    await flow.resume_parent(db_session, row.id, base_url=BASE, child=child)
    await db_session.commit()
    await db_session.refresh(row)
    assert row.waiting_on == PAUSED and await _turns(db_session, row) == []


async def _recalled(db_session, row: WorkTask, lead, state: str) -> WorkTaskMessage:
    gone = await _message(db_session, row, lead, timedelta(minutes=20))
    mark = WorkTaskMessage(
        work_task_id=row.id,
        bot_id=lead.id,
        chat_id=row.chat_id,
        message_id=gone.platform_msg_id,
        event_id=gone.id,
        sender_pid="ou_alice",
        content="导出加一列",
        alive_at=utcnow() - timedelta(minutes=15),
        state=state,
        recalled_at=utcnow() - timedelta(minutes=10) if state == "recalled" else None,
    )
    db_session.add(mark)
    await db_session.commit()
    return mark


async def test_saying_pause_takes_over_a_recall_pause(db_session, monkeypatch: pytest.MonkeyPatch):
    """消息撤回停下的，发起人又说了暂停：重发那条也不再自动接着做。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    mark = await _recalled(db_session, row, lead, "recalled")
    row.status = "waiting"
    row.waiting_on = {"kind": "paused", "by": sources.RECALL_KIND, "human_text": "原消息已撤回"}
    await db_session.commit()
    line = await dispatch.stop(
        db_session, row, requester_id=alice.id, mode="pause", reason="先停", base_url=BASE
    )
    assert "已经暂停了" in line
    await _message(db_session, row, lead, timedelta(minutes=8))
    await db_session.commit()
    await sources.tick(db_session, utcnow(), None, BASE)
    await db_session.commit()
    await db_session.refresh(row)
    assert progress.is_paused(row) and "alice" in row.waiting_on["human_text"]
    assert mark.state == "settled" and await _turns(db_session, row) == []


async def test_a_resend_does_not_undo_a_pause_made_meanwhile(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """撤回满五分钟复盘时，人刚点过暂停：重发了也不自动接着做。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    mark = await _recalled(db_session, row, lead, "recalled")
    await _message(db_session, row, lead, timedelta(minutes=8))
    row.status = "waiting"
    row.waiting_on = {"kind": "paused", "by": sources.RECALL_KIND, "human_text": "原消息已撤回"}
    await db_session.commit()
    await db_session.refresh(row)
    async with make_session_factory(db_engine)() as other:
        mine = await other.get(WorkTask, row.id)
        mine.waiting_on = PAUSED
        await other.commit()
    await sources.review(db_session, row, mark, BASE)
    await db_session.commit()
    await db_session.refresh(row)
    assert row.waiting_on == PAUSED and await _turns(db_session, row) == []


async def test_asking_for_progress_does_not_undo_a_pause_made_meanwhile(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """有人问进展、平台叫它复查审批，同一时刻有人点了暂停：以暂停为准。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.status = "waiting"
    row.waiting_on = {"kind": service.APPROVAL, "human_text": "等审批", "approval": {}}
    await db_session.commit()
    row_id = row.id
    async with make_session_factory(db_engine)() as other:
        mine = await other.get(WorkTask, row_id, with_for_update=True)
        mine.waiting_on = PAUSED
        await other.flush()

        async def ask() -> None:
            await wakeups.check_now(db_session, row_id, utcnow())
            await db_session.commit()

        asking = asyncio.create_task(ask())
        await asyncio.sleep(0.5)
        await other.commit()
        await asking
    await db_session.refresh(row)
    assert row.waiting_on == PAUSED


@pytest.mark.parametrize("change", ["edited", "recalled"])
async def test_a_pause_while_reading_the_source_message_is_kept(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, change: str
):
    """去飞书核对依据的消息时人点了暂停：改过、撤回了都不能把他的暂停盖掉。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await _recalled(db_session, row, lead, "alive")
    row_id = row.id

    async def probe(*args: Any) -> sources.Probe:
        async with make_session_factory(db_engine)() as other:
            mine = await other.get(WorkTask, row_id, with_for_update=True)
            mine.status, mine.waiting_on = "waiting", PAUSED
            await other.commit()
        gone = change == "recalled"
        return sources.Probe(deleted=gone, updated=not gone, text="" if gone else "导出删掉两列")

    monkeypatch.setattr(sources, "probe", probe)
    assert await sources.tick(db_session, utcnow(), None, BASE) == 1
    await db_session.commit()
    await db_session.refresh(row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)
    assert await _turns(db_session, row) == []


@pytest.mark.parametrize("first", ["alive", "recalled", "edited"])
async def test_reading_the_source_messages_does_not_hold_the_task(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, first: str
):
    """逐条去飞书核对时不攥着整件事的锁：读第二条的时候，人点的暂停照样写得进去。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    await _recalled(db_session, row, lead, "alive")
    db_session.add(
        WorkTaskMessage(
            work_task_id=row.id,
            bot_id=lead.id,
            chat_id="oc-1",
            message_id="om_second",
            content="再加一列",
            alive_at=utcnow(),
            state="alive",
        )
    )
    await db_session.commit()
    row_id = row.id
    read: list[str] = []
    # 几条是一起读的：各自试锁时排队，免得两个试锁互相撞上，被当成核对占着锁。
    trying = asyncio.Lock()

    async def probe(bot: Any, cipher: Any, message_id: str, clients: Any) -> sources.Probe:
        async with trying, make_session_factory(db_engine)() as other:
            free = select(WorkTask.id).where(WorkTask.id == row_id).with_for_update(nowait=True)
            assert await other.scalar(free) == row_id
        read.append(message_id)
        if message_id != "om_second" and first == "recalled":
            return sources.Probe(True, False, "")
        if message_id != "om_second" and first == "edited":
            return sources.Probe(False, True, "导出删掉两列")
        return sources.Probe(False, False, "")

    monkeypatch.setattr(sources, "probe", probe)
    assert await sources.tick(db_session, utcnow(), None, BASE) == int(first != "alive")
    assert len(read) == 2
    if first == "alive":
        # 没撤回、没改过的不用锁整件事。
        async with make_session_factory(db_engine)() as other:
            free = select(WorkTask.id).where(WorkTask.id == row_id).with_for_update(nowait=True)
            assert await other.scalar(free) == row_id


async def test_reassigning_does_not_let_the_platform_ship_a_paused_goal(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """点过同意、暂停着的事改派给别人：会把暂停清掉、接着合并发布，先不让改。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await case.approve(MERGE_CARD, "ship_ok")
    staff = await db_session.scalar(
        select(Bot).where(Bot.id != case.lead.id, Bot.group_role != "dispatcher")
    )
    case.row.status, case.row.waiting_on = "waiting", PAUSED
    await db_session.commit()
    for target in (service.Assignee("bot", staff.id), service.Assignee("human", case.bob.id)):
        with pytest.raises(service.WorkTaskError, match="继续推进"):
            await service.assign(db_session, case.row, case.alice, target)
    assert progress.is_paused(case.row)
    await case.tick(20)
    assert case.github.writes == []


# ---- D、E 回话写实 -----------------------------------------------------------------------------


async def _stop(db_session, row, user, mode: str) -> str:
    line = await dispatch.stop(
        db_session, row, requester_id=user.id, mode=mode, reason="叫停", base_url=BASE
    )
    await db_session.commit()
    return line


@pytest.mark.parametrize("working", [True, False])
async def test_pausing_says_what_really_stops(
    db_session, monkeypatch: pytest.MonkeyPatch, working: bool
):
    """只停了牵头的那一轮：写明不再派活、不合并、不发布；手上有活的员工会做完这一轮。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    first = await _give_work(db_session, row, lead, turn, staff[0])
    second = await _give_work(db_session, row, lead, turn, staff[1], "改接口")
    await db_session.commit()
    for child in (first, second) if not working else (second,):
        await _finish_runs(db_session, child)
    if working:
        # 说完一句、后台任务还在跑的也算在做。
        db_session.add(
            BackgroundRun(
                bot_id=staff[1].id,
                session_key=f"work:{second.code}",
                relay_session_id=staff[1].id,
                origin_task_id=turn.id,
                owner_platform_user_id="ou_alice",
                platform="feishu",
                chat_id="c",
                chat_type="group",
                deadline=utcnow() + timedelta(hours=1),
            )
        )
        await db_session.commit()
    line = await _stop(db_session, row, alice, "pause")
    assert "不再派新活、不合并、不发布" in line and "员工停下了" not in line
    assert ("正在做的 2 件" in line) is working and ("手上这一轮" in line) is working
    card = json.dumps((await progress.render(db_session, row, BASE)).card, ensure_ascii=False)
    assert "不再派新活、不合并、不发布" in card and ("正在做的 2 件" in card) is working
    # 子任务的那一轮没被停掉。
    if working:
        (left,) = await _turns(db_session, first)
        assert left.cancel_requested_at is None

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    card = json.dumps((await progress.render(db_session, row, BASE)).card, ensure_ascii=False)
    assert "不再派新活" not in card


async def _pause_line(case: Case, by: str) -> str:
    """暂停之后告诉人的那句：群里的回话，或进展卡上写的。"""
    if by == "words":
        return await _stop(case.db, case.row, case.alice, "pause")
    out = await _click(case.db, case.lead, CIPHER, case.row, "alice", "pause")
    assert out == "work_task_paused"
    return json.dumps((await progress.render(case.db, case.row, BASE)).card, ensure_ascii=False)


@pytest.mark.parametrize("by", ["words", "card"])
async def test_pausing_says_the_release_is_already_running(
    db_session, monkeypatch: pytest.MonkeyPatch, by: str
):
    """发布已经触发了才暂停：不能只说不发布，写明这一次停不下来。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await case.approve(MERGE_CARD, "ship_ok")
    case.github.pushes = [_push()]
    await case.tick()
    assert case.github.sent("/dispatches")
    line = await _pause_line(case, by)
    assert f"发到 sand 的发布已经触发，停不下来，会自己跑完（{RUN_URL}/42）" in line


@pytest.mark.parametrize("late", [False, True])
async def test_pausing_in_the_middle_of_a_merge_says_it_may_not_stop(
    db_session, monkeypatch: pytest.MonkeyPatch, late: bool
):
    """平台这会儿正在调合并：说清可能停不下来。认领早就过期的（进程没了）不算正在做。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    at = utcnow() - (ship.STALE * 2 if late else timedelta(seconds=3))
    question.waiting_on = {**question.waiting_on, "claimed_at": at.isoformat()}
    await db_session.commit()
    line = await _pause_line(case, "words")
    assert "不合并、不发布" in line
    assert ("平台正在合并，这一步可能停不下来" in line) is not late


async def test_pausing_before_anything_ran_promises_no_merge(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    await case.approve(MERGE_CARD, "ship_ok")
    line = await _pause_line(case, "words")
    assert "不再派新活、不合并、不发布。" in line and "停不下来" not in line


async def test_pausing_by_words_says_the_open_card_is_void(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """在群里说暂停会作废没答的批准卡（卡片上点「暂停」不会）：回话和经过里都写明。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等确认：删旧表"}
    row.ask = {
        "id": "a1",
        "kind": "approve",
        "to_user_id": str(alice.id),
        "action": "删旧表",
        "options": service.APPROVE_OPTIONS,
    }
    await db_session.commit()
    line = await _stop(db_session, row, alice, "pause")
    assert row.ask is None and "没答的那张卡作废了，继续后还要问的会重新发" in line
    said = await db_session.scalar(
        select(WorkTaskEvent.human_text)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.human_text.contains("暂停"))
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    assert "没答的那张卡作废了" in said


async def test_pausing_by_words_without_a_card_says_nothing_about_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert "作废" not in await _stop(db_session, row, alice, "pause")


async def test_work_in_a_persons_hands_is_not_paused(db_session, monkeypatch: pytest.MonkeyPatch):
    """事情在人手上、下面也没有员工在做：没有可停的，照实说。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await service.assign(db_session, row, alice, service.Assignee("human", bob.id))
    await db_session.commit()
    line = await _stop(db_session, row, alice, "pause")
    assert "在人手上" in line and "已暂停" not in line
    assert not progress.is_paused(row)


async def _in_his_hands(case: Case) -> WorkTask:
    """点过同意、平台正在做的合并留着继续，整件事转给了 bob。返回那张合并卡。"""
    question = await case.approve(MERGE_CARD, "ship_ok")
    to = service.Assignee("human", case.bob.id)
    await handover.hand_over(
        case.db, case.row, case.alice, to, mode="whole", children="keep", base_url=BASE
    )
    await case.db.commit()
    return question


@pytest.mark.parametrize("where", ["card", "page"])
async def test_pausing_what_a_person_holds_stops_the_shipping_below(
    db_session, monkeypatch: pytest.MonkeyPatch, where: str
):
    """整件事在人手上，平台还在合并、发布：叫暂停就真的停下，继续之后接着做，他手上的卡原样还在。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await _in_his_hands(case)
    row = case.row
    if where == "page":
        row.status = "todo"
    before = (row.status, row.waiting_on, dict(row.ask))
    line = await _stop(db_session, row, case.alice, "pause")
    assert "已暂停" in line and "不合并、不发布" in line and progress.is_paused(row)
    case.github.pushes = [_push()]
    await case.tick()
    assert not case.github.pr["merged"] and ship.progress.shipping(question)
    # 他在自己的卡上写别的，不会顺带解除暂停。
    await service.answer(
        db_session, row, case.bob, ask_id=row.ask["id"], option="decline", text="不归我管"
    )
    await db_session.commit()
    assert progress.is_paused(row) and "继续推进" in row.ask["noted"]
    assert view.task_out(row, {}, case.alice)["can_resume"] is True
    if where == "card":
        shown = await progress.render(db_session, row, BASE)
        assert "继续推进" in str(shown.card)
        out = await _click(db_session, case.lead, CIPHER, row, "alice", "resume")
        assert out == "work_task_resumed"
    else:
        await execute.drive_start(db_session, row, case.alice)
        await db_session.commit()
    assert (row.status, row.waiting_on) == before[:2] and row.ask["kind"] == before[2]["kind"]
    assert row.assignee_user_id == case.bob.id and await _turns(db_session, row) == []
    await case.tick(20)
    assert case.github.pr["merged"]


async def test_he_can_still_finish_what_is_paused(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    await _in_his_hands(case)
    row = case.row
    # 进展卡上没有给他手上的事画「暂停」；旧卡上点了也不认。
    out = await _click(db_session, case.lead, CIPHER, row, "alice", "pause")
    assert out == "not_allowed" and not progress.is_paused(row)
    await _stop(db_session, row, case.alice, "pause")
    await service.answer(db_session, row, case.bob, ask_id=row.ask["id"], option="done")
    await db_session.commit()
    assert row.status in ("done", "review")


async def test_terminating_says_what_already_shipped(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.pushes = [_push()]
    await case.tick()
    assert case.github.sent("/dispatches")
    line = await _stop(db_session, case.row, case.alice, "cancel")
    assert "已终止" in line and question.code in line
    assert "合并" in line and "发布已经触发，取消不了" in line
    assert question.status == "cancelled"


async def test_terminating_before_anything_shipped(db_session, monkeypatch: pytest.MonkeyPatch):
    case = await _case(db_session, monkeypatch, [SAND])
    await case.approve(MERGE_CARD, "ship_ok")
    line = await _stop(db_session, case.row, case.alice, "cancel")
    assert "没做的不做了：合并、发布到 sand" in line
    await case.tick(20)
    assert case.github.writes == []


# ---- F 整条链路 -------------------------------------------------------------------------------


async def _bump(case: Case, how: str) -> None:
    """暂停着的时候来一件以前会把暂停清掉的事。"""
    db, row = case.db, case.row
    if how == "overdue":
        row.due_at = utcnow() - timedelta(minutes=1)
        await db.commit()
        assert await patrol.tick(db, utcnow()) == 0
    else:
        mine, _ = await _said(db, row, case.lead, case.alice, f"{row.code} 进展如何")
        assert "还暂停着" in str(await _answered(db, row, case.lead, mine, "还没合并"))
    await db.commit()


@pytest.mark.parametrize("stop", ["card", "words"])
async def test_an_approved_release_waits_out_the_pause(
    db_session, monkeypatch: pytest.MonkeyPatch, stop: str
):
    """点了「同意，合并并上线」→ 暂停 → 过截止、@ 员工各来一次：平台一步不动；
    点继续后从原处接着做，合并、发布各只发生一次。"""
    case = await _case(db_session, monkeypatch, [SAND])
    db, row, github = db_session, case.row, case.github
    question = await case.approve(MERGE_CARD, "ship_ok")
    if stop == "card":
        assert await _click(db, case.lead, CIPHER, row, "alice", "pause") == "work_task_paused"
    else:
        await _stop(db, row, case.alice, "pause")
    await _finish_runs(db, row)
    github.pushes = [_push()]
    for how in ("overdue", "mention"):
        await _bump(case, how)
        for _ in range(3):
            await case.tick(20)
        assert progress.is_paused(row), how
        assert github.writes == [], how
    assert question.status == "waiting" and "任务暂停了" in question.waiting_on["human_text"]

    assert await _click(db, case.lead, CIPHER, row, "alice", "resume") == "work_task_resumed"
    for _ in range(4):
        await case.tick(20)
        if 42 in github.runs:
            github.finish(42)
    assert question.status == "done" and row.delivery["stage"] == "released"
    assert len(github.sent("/merge")) == 1 and len(github.sent("/dispatches")) == 1


async def test_a_pause_between_merge_and_release_holds_the_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """已经合并、在等构建时暂停：同样两件事都不让它发布，继续后只发一次，不再合并。"""
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    db, row, github = db_session, case.row, case.github
    question = await case.approve(MERGE_CARD, "ship_ok")
    github.pushes = [_push(status="in_progress", conclusion=None)]
    await case.tick()
    assert github.pr["merged"]
    assert await _click(db, case.lead, CIPHER, row, "alice", "pause") == "work_task_paused"
    await _finish_runs(db, row)
    github.pushes = [_push()]
    for how in ("overdue", "mention"):
        await _bump(case, how)
        await case.tick(20)
        await case.tick(20)
        assert progress.is_paused(row) and github.sent("/dispatches") == [], how
    assert await _click(db, case.lead, CIPHER, row, "alice", "resume") == "work_task_resumed"
    for _ in range(4):
        await case.tick(20)
        if 42 in github.runs:
            github.finish(42)
    assert question.status == "done"
    assert len(github.sent("/merge")) == 1 and len(github.sent("/dispatches")) == 1
