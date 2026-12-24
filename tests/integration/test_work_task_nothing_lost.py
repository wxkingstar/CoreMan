"""没人看过的不能当看过：报错、停掉、改派、等人点卡的时候，存着的都留到真正有人看的那一轮。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import OutboxItem, Task, User, UserReached, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, flow, github_hooks, pr_state, recover, service, stop
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_events_together import BLUE, REMARK, _holding, _says
from tests.integration.test_work_task_github_hooks import HEAD, _handed_to_staff, _turns
from tests.integration.test_work_task_merge_ready import _questions
from tests.integration.test_work_task_people import NEW, _edit, _lapses, _other_employee, _parked
from tests.integration.test_work_task_people import _employee as _works
from tests.integration.test_work_task_pr_news import MINUTE, Hub, check, ci, maker, tick
from tests.integration.test_work_task_pr_talk import _comment as _on_the_pr
from tests.integration.test_work_task_pr_talk import _quiet_down
from tests.integration.test_work_task_results import REPORT, _notes, _ready, _runs
from tests.integration.test_work_task_results_kept import _employee, _stops
from tests.integration.test_work_task_waits import (
    BASE,
    _call,
    _child_done,
    _ends,
    _lead,
    _opens,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

# ---- 没人看过的不能当看过 ----------------------------------------


async def _catching_up(db_session, monkeypatch):
    """它没看到乙的结果就写了「完成」：平台先不算，另起一轮把乙的结果交给它。返回那一轮。"""
    s = await _employee(db_session, monkeypatch)
    a, b = s.children
    s.db.add(UserReached(bot_id=s.lead.id, user_id=s.alice.id, platform_chat_id="oc_dm"))
    await _child_done(s, a)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    b.report = REPORT
    await _child_done(s, b)
    await _ends(s, turn, f"{s.row.code} 完成：甲做好了")
    (back,) = await _turns(s.db, s.row)
    assert REPORT in back.payload["work_note"]
    await _opens(s, back)
    return s, back


@pytest.mark.parametrize("code", ["bad", "claude_error"])
async def test_a_result_nobody_read_is_not_delivered_over(db_session, monkeypatch, code):
    """补看结果的那一轮报错没做成：不能照先前的交付收尾，停下等人；人叫它接着做时再看一次。"""
    s, back = await _catching_up(db_session, monkeypatch)
    await _ends(s, back, "模型报错", log_status="error", error_code=code)
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "human"
    told = await s.db.scalars(select(OutboxItem.payload["markdown"].astext))
    assert not any("你后来补的话" in (text or "") for text in told)  # 没人补过话
    # 他叫它接着做：没看过的结果还在，看过不用改就照先前的交付算。
    await _says(s, "接着做")
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_note"].count(REPORT) == 1
    await _opens(s, turn)
    await _ends(s, turn, "看过了，不用改。")
    assert (s.row.status, s.row.summary) == ("done", "甲做好了")


async def _direct(s) -> Task:
    """代表人直接找它说话的一轮，不经过平台交接。"""
    turn = Task(
        bot_id=s.row.assignee_bot_id,
        kind="chat",
        user_id=s.row.principal_user_id,
        session_key=f"work:{s.row.code}",
        payload={"platform_user_id": "ou_alice"},
    )
    s.db.add(turn)
    await s.db.commit()
    return turn


@pytest.mark.parametrize("how", ["direct", "clicked"])
async def test_what_a_turn_took_along_comes_back_when_it_is_stopped(db_session, monkeypatch, how):
    """他直接找员工说话、点完确认卡续接的一轮，也带走了存着的动静：被停掉时一样放回来。"""
    s = await _works(db_session, monkeypatch)
    if how == "clicked":
        state = await _parked(s, "write_card")
        await _edit(s, brief=NEW)
        await confirm.resume(s.db, s.turn, state, "第 1 项成功")
        await s.db.commit()
        (turn,) = await _turns(s.db, s.row)
    else:
        await _ends(s, s.turn, "接着做。")
        github_hooks._queue(s.row, utcnow(), NEW, what="conflict", pr="acme/shop#7", head=HEAD)
        s.row.status, s.row.waiting_on = "in_progress", None
        turn = await _direct(s)
    assert NEW in await _opens(s, turn)
    assert "github_wake" not in (s.row.delivery or {})
    await _stops(s, turn, running=True)
    assert NEW in str(s.row.delivery["github_wake"])
    await _says(s, BLUE)
    (after,) = await _turns(s.db, s.row)
    assert after.payload["work_note"].count(NEW) == 1


# ---- 改派了、还没开工 ----------------------------------------


@pytest.mark.parametrize("what", ["edit", "comment", "card"])
async def test_what_was_kept_waits_for_the_new_employee_to_start(db_session, monkeypatch, what):
    """改派后没有马上开工：攒着的改动、PR 上的话、作废的合并卡都留到他开工，不被定时的一轮清掉。"""
    if what == "card":
        s, hub, _ = await _holding(db_session, monkeypatch)
        expected = "自动发合并卡的登记作废了"
    else:
        s = await _lead(db_session, monkeypatch)
        s.alice.github_login = "alice-gh"
        hub, child = Hub(monkeypatch), await maker(s)
        child.status = "done"
        await _quiet_down(s)
        assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
        await s.db.refresh(s.row)
        expected = NEW if what == "edit" else REMARK
        if what == "edit":
            await _edit(s, brief=NEW)
        else:
            await _on_the_pr(s)
            await tick(s, hub, 2 * MINUTE)
        assert expected in str(s.row.delivery)
    other = await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    await s.db.commit()
    for n in range(3):
        await tick(s, hub, (4 + n) * MINUTE)
    assert await _turns(s.db, s.row) == []
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_note"].count(expected) == 1
    assert "github_wake" not in s.row.delivery


# ---- 停着等他点卡、填表单时 ----------------------------------------


@pytest.mark.parametrize("how", ["write_card", "form"])
@pytest.mark.parametrize("news", ["comment", "red"])
@pytest.mark.parametrize("who", ["lead", "alone"])
async def test_news_from_github_does_not_end_the_wait_for_a_click(
    db_session, monkeypatch, who, news, how
):
    """牵头的、独自做这件事的员工停着等人点确认卡、填表单：PR 上有动静先存着，不冲掉这个等待，
    也不会把随口一句当成交付；卡过期或他办完的那一轮一起交。"""
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    if who == "alone":
        await _handed_to_staff(s.db, s.row, s.lead, [s.staff])
        s.row.goal_kind, s.lead = "development", s.staff
    else:
        (await maker(s)).status = "done"
    await _quiet_down(s)
    s.turn = await _runs(s)
    card = await _parked(s, how)
    before = dict(s.row.waiting_on)
    await _quiet_down(s)
    hub = Hub(monkeypatch)
    if news == "comment":
        await _on_the_pr(s)
    else:
        hub.checks[HEAD] = [check("unit", "failure", 5)]
        await ci(s)
    for n in range(3):
        await tick(s, hub, (2 + n) * MINUTE)
    assert await _turns(s.db, s.row) == [] and s.row.waiting_on == before
    assert await _lapses(s, card) == 1
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "过期" in note and (REMARK if news == "comment" else "没过") in note


async def test_no_card_when_someone_speaks_while_github_is_being_read(db_session, monkeypatch):
    """读 GitHub 那一会儿有人补了话：这一轮还没看过，先不发卡，不然它再问一次就是两张。"""
    s, hub, _ = await _holding(db_session, monkeypatch)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    read = pr_state.read

    async def slow(session, *args, **kwargs):
        monkeypatch.setattr(pr_state, "read", read)
        state = await read(session, *args, **kwargs)
        await _says(s, BLUE)
        return state

    monkeypatch.setattr(pr_state, "read", slow)
    await tick(s, hub, 3 * MINUTE)
    (turn,) = await _turns(s.db, s.row)
    assert await _questions(s) == []
    await _opens(s, turn)
    await _ends(s, turn, "记下了。")
    await tick(s, hub, 6 * MINUTE)
    assert len(await _questions(s)) == 1


# ---- 停掉的一轮，说明只交出去一次 ----------------------------------------


async def _carrying(db_session, monkeypatch, *, running: bool) -> tuple[Any, Task]:
    """牵头的有一轮带着子任务的结果。"""
    s = await _ready(db_session, monkeypatch, "A")
    await _quiet_down(s)
    assert (await _call(s, "wait_for"))["ok"]
    await _child_done(s, s.children[0])
    (turn,) = await _turns(s.db, s.row)
    if running:
        await _opens(s, turn)
    return s, turn


async def _stops_at_last(s, turn: Task, *, running: bool) -> None:
    """早就叫停了，这时才真的停下。"""
    await s.db.refresh(turn)
    assert turn.cancel_requested_at is not None
    if running:
        await _ends(s, turn, "已停止", log_status="stopped")
        return
    await tasks.finish(s.db, turn.id, status="cancelled", error_code="user_stop")
    await recover.lost(s.db, turn, error_code=None, reason="已停止", now=utcnow(), base_url=BASE)
    await s.db.commit()
    await s.db.refresh(s.row)


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("again", [False, True])
async def test_resuming_before_the_old_turn_has_stopped(db_session, monkeypatch, running, again):
    """点了暂停马上又继续，旧的一轮随后才停下：它的说明已经交给继续那一轮，不再交一次。"""
    s, old = await _carrying(db_session, monkeypatch, running=running)
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    assert await _click(*click, "resume") == "work_task_resumed"
    if again:  # 又暂停、又继续
        assert await _click(*click, "pause") == "work_task_paused"
        assert await _click(*click, "resume") == "work_task_resumed"
    await _stops_at_last(s, old, running=running)
    turn = (await _turns(s.db, s.row))[-1]
    assert turn.payload["work_note"].count(REPORT) == 1
    assert "unseen_children" not in s.row.delivery
    await _opens(s, turn)
    await _ends(s, turn, "看过了，先放着。")
    left = [turn for turn in await _turns(s.db, s.row) if turn.cancel_requested_at is None]
    assert REPORT not in _notes(left)


async def test_reopened_before_the_old_turn_has_stopped(db_session, monkeypatch):
    """取消后马上重开给同一位员工，也只交一次。"""
    s, old = await _carrying(db_session, monkeypatch, running=True)
    await service.cancel(s.db, s.row, s.alice, "不做了")
    await service.reopen(s.db, s.row, s.alice)
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    await s.db.commit()
    await _stops_at_last(s, old, running=True)
    assert _notes(await _turns(s.db, s.row)).count(REPORT) == 1
    assert "unseen_children" not in s.row.delivery


async def test_a_resumed_turn_that_is_stopped_gives_the_result_back_once(db_session, monkeypatch):
    s, old = await _carrying(db_session, monkeypatch, running=True)
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    await _stops_at_last(s, old, running=True)
    assert await _click(*click, "resume") == "work_task_resumed"
    (turn,) = await _turns(s.db, s.row)
    await _stops(s, turn, running=False)
    await _says(s, BLUE)
    assert _notes(await _turns(s.db, s.row)).count(REPORT) == 1


# ---- 两边同时收尾 ----------------------------------------


async def test_cancelling_the_whole_thing_while_a_subtask_ends(db_session, db_engine, monkeypatch):
    """取消顶层的事，同时它的子任务正在收尾：先锁那几轮、再锁任务，两边不会互相等。"""
    s = await _works(db_session, monkeypatch)
    root, child, turn = s.root, s.row, s.turn
    factory = make_session_factory(db_engine)
    held = asyncio.Event()

    async def ends() -> None:
        async with factory() as db:
            await db.get(Task, turn.id, with_for_update=True)
            held.set()
            await asyncio.sleep(0.3)  # 这一会儿取消那边已经动手
            await work.settle_turn(
                db,
                code=child.code,
                bot_id=child.assignee_bot_id,
                chat_task_id=turn.id,
                body=f"{child.code} 完成：好了",
                log_status="success",
                error_message=None,
                base_url=BASE,
            )
            await db.commit()

    async def cancels() -> None:
        await held.wait()
        async with factory() as db:
            await stop.lock_turns(db, root.code)
            row = await db.get(WorkTask, root.id, with_for_update=True)
            user = await db.get(User, s.alice.id)
            before = row.ask, row.status
            await service.cancel(db, row, user, "不做了")
            await flow.settle(
                db,
                row,
                before_ask=before[0],
                before_status=before[1],
                actor_id=user.id,
                base_url=BASE,
            )
            await db.commit()

    await asyncio.wait_for(asyncio.gather(ends(), cancels()), 20)
    await s.db.refresh(root)
    await s.db.refresh(child)
    assert (root.status, child.status) == ("cancelled", "done")
