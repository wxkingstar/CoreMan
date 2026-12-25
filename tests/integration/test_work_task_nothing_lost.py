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
from coreman.core.work_tasks import (
    execute,
    flow,
    github_hooks,
    pr_state,
    recover,
    service,
    sources,
    stop,
    unsettled,
)
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_events_together import BLUE, REMARK, _drain, _holding, _says
from tests.integration.test_work_task_github_hooks import HEAD, _handed_to_staff, _turns
from tests.integration.test_work_task_merge_ready import _questions
from tests.integration.test_work_task_no_gaps import (
    _breaks,
    _group_message,
    _lead_on_a_live_node,
    _redone,
)
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_people import NEW, _edit, _lapses, _other_employee, _parked
from tests.integration.test_work_task_people import _employee as _works
from tests.integration.test_work_task_pr_news import MINUTE, Hub, check, ci, maker, tick
from tests.integration.test_work_task_pr_talk import _comment as _on_the_pr
from tests.integration.test_work_task_pr_talk import _quiet_down
from tests.integration.test_work_task_results import REPORT, WORDS, _notes, _ready, _runs
from tests.integration.test_work_task_results_kept import _employee, _stops
from tests.integration.test_work_task_waits import (
    BASE,
    _call,
    _child,
    _child_done,
    _ends,
    _lead,
    _opens,
    _speaks,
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


def _news(s) -> None:
    """PR 有冲突，员工手上正忙：先存着，下一轮一起交。"""
    github_hooks._queue(s.row, utcnow(), NEW, what="conflict", pr="acme/shop#7", head=HEAD)


async def _kept(s) -> int:
    """那条动静现在有几份：存在任务上的、写在排着的说明里的。"""
    await s.db.refresh(s.row)
    return str(s.row.delivery).count(NEW) + _notes(await _turns(s.db, s.row)).count(NEW)


@pytest.mark.parametrize("at_once", [False, True])
@pytest.mark.parametrize("children", [False, True])
async def test_pausing_a_direct_turn_keeps_what_it_took(db_session, monkeypatch, children, at_once):
    """代表人直接找它的一轮带走了动静，这时点暂停：他那句话不留，动静留到继续那一轮，只交一次。"""
    s = await _lead(db_session, monkeypatch)
    if children:
        await _child(s, "写用例")
        assert (await _call(s, "wait_for"))["ok"]
        await _finish_runs(s.db, s.row)
    _news(s)
    turn = await _direct(s)
    assert NEW in await _opens(s, turn)
    assert await _kept(s) == 0
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    if not at_once:
        await _stops_at_last(s, turn, running=True)
        assert await _kept(s) == 1
    assert await _click(*click, "resume") == "work_task_resumed"
    if at_once:  # 马上又继续，旧的一轮随后才停下
        await _stops_at_last(s, turn, running=True)
    note = _notes([t for t in await _turns(s.db, s.row) if t.id != turn.id])
    assert note.count(NEW) == 1 and await _kept(s) == 1


async def test_recalling_a_message_while_something_is_kept(db_session, monkeypatch):
    """暂停着、任务上放着停下的一轮还回来的动静，这时依据的消息撤回：照常处理，动静还在。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    mark = await _group_message(s, "把旧接口删掉")
    for each in await _turns(s.db, s.row):
        await _opens(s, each)
        await _ends(s, each)
    _news(s)
    turn = await _direct(s)
    await _opens(s, turn)
    assert await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause") == "work_task_paused"
    await _stops_at_last(s, turn, running=True)
    await sources.recalled(s.db, s.row, mark, utcnow(), BASE)
    await s.db.commit()
    assert await _kept(s) == 1


async def _beside(db_session, monkeypatch, where: str) -> tuple[Any, Task]:
    """它停着等人点批准卡、等子任务，有人在群里说了一句：插进来的一轮带走了存着的动静。"""
    s = await _ready(db_session, monkeypatch, "A")
    s.turn = await _runs(s)
    if where == "approval":
        service.ask_approve(s.row, s.bob.id, "删数据")
    else:
        assert (await _call(s, "wait_for"))["ok"]
    s.turn.status = "succeeded"
    await _finish_runs(s.db, s.row)
    github_hooks._queue(s.row, utcnow(), NEW, quiet=True)
    await s.db.commit()
    await _speaks(s, BLUE)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in turn.payload["work_note"] and await _kept(s) == 1
    return s, turn


@pytest.mark.parametrize("how", ["bad", "gave_up", "not_opened"])
@pytest.mark.parametrize("where", ["approval", "children"])
async def test_a_failed_turn_beside_a_wait_gives_back_what_it_took(
    db_session, monkeypatch, where, how
):
    """插进来的一轮没做成又不再重来（员工自己报错、重来的次数用完、开不了轮）：任务照旧等着，动静
    放回来，不当场又开一轮；下一轮再带。"""
    s, turn = await _beside(db_session, monkeypatch, where)
    before = s.row.waiting_on
    if how == "not_opened":
        await work._close(s.db, s.row, "执行员工的运行时不可用", turn.id, BASE)
        turn.status = "failed"
        await s.db.commit()
    else:
        if how == "gave_up":

            async def used_up(*args, **kwargs):
                return False

            monkeypatch.setattr(recover.wakeups, "redo", used_up)
        await _opens(s, turn)
        await _breaks(s, turn, code="bad" if how == "bad" else "run_interrupted")
    assert await _turns(s.db, s.row) == []
    assert s.row.waiting_on == before and await _kept(s) == 1
    await _speaks(s, "接着做")
    assert _notes(await _turns(s.db, s.row)).count(NEW) == 1


async def test_someone_elses_words_do_not_restart_a_failing_turn(db_session, monkeypatch):
    """带着别人的话的一轮，任务在等子任务时报错：话放回来，不马上又为它开一轮，不然会一遍遍地断。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a = s.children[0]
    s.row.principal_user_id, s.row.requester_user_id = s.alice.id, s.alice.id
    s.row.owners, a.principal_user_id = {}, s.bob.id
    assert (await _call(s, "wait_for"))["ok"]
    await _finish_runs(s.db, s.row)
    assert await execute.tell_parent(s.db, a, s.bob, WORDS)
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _breaks(s, turn, code="bad")
    assert await _turns(s.db, s.row) == [] and WORDS in str(s.row.delivery)
    await _child_done(s, a)  # 有别的事叫它了：那一轮之后把他的话另交一轮
    assert (await _drain(s)).count(WORDS) == 1


@pytest.mark.parametrize("same", [True, False])
async def test_a_failed_turn_with_another_behind_it_loses_nothing(db_session, monkeypatch, same):
    """带着动静的一轮跑着时后面又排了一轮，然后它自己报错：动静交给后面那一轮；那一轮是以别人的
    身份做的，就放回任务上。"""
    s = await _lead(db_session, monkeypatch)
    _news(s)
    turn = await _runs(s)
    assert NEW in turn.payload["work_note"]
    await _says(s, BLUE)
    if not same:
        (behind,) = [each for each in await _turns(s.db, s.row) if each.id != turn.id]
        behind.payload = {**behind.payload, "platform_user_id": "ou_other"}
        await s.db.commit()
    await _breaks(s, turn, code="bad")
    assert await _kept(s) == 1
    assert (_notes(await _turns(s.db, s.row)).count(NEW) == 1) == same


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("how", ["asked", "spoken", "redone"])
@pytest.mark.parametrize("what", ["news", "words"])
async def test_a_second_try_that_is_stopped_still_gives_it_back(
    db_session, monkeypatch, what, how, running
):
    """带着动静、别人的话的一轮断了，他叫它接着做（或平台自动重来）；这一轮又被停掉：还在。"""
    s = await _lead_on_a_live_node(db_session, monkeypatch)
    text = NEW if what == "news" else WORDS
    if what == "news":
        _news(s)
        turn = await _runs(s)
    else:
        child = await _child(s, "写用例")
        s.row.principal_user_id, s.row.requester_user_id = s.alice.id, s.alice.id
        s.row.owners, child.principal_user_id = {}, s.bob.id
        s.row.status, s.row.waiting_on = "in_progress", None
        await _quiet_down(s)
        assert await execute.tell_parent(s.db, child, s.bob, WORDS)
        await s.db.commit()
        (turn,) = await _turns(s.db, s.row)
        await _opens(s, turn)
    assert text in turn.payload["work_note"]
    if how != "redone":  # 在任务页说的，或在群里说的
        await _breaks(s, turn, code="bad")
        await (_says if how == "asked" else _speaks)(s, "接着做")
        queued = await _turns(s.db, s.row)
        (turn,) = [each for each in queued if text in each.payload["work_note"]]
        for other in queued:  # 不是同一个身份的，各排各的
            if other.id != turn.id:
                await tasks.finish(s.db, other.id, status="succeeded")
    else:
        await _breaks(s, turn)
        turn = await _redone(s)
    assert turn.payload["work_note"].count(text) == 1
    if running:
        await _opens(s, turn)
    await _stops(s, turn, running=running)
    assert text in str(s.row.delivery)
    await _says(s, BLUE)
    assert (await _drain(s)).count(text) == 1


async def test_stopping_the_turn_after_a_delivery_does_not_finish_over_news(
    db_session, monkeypatch
):
    """它交付了，后面还排着一轮（他补的话，带着 PR 有冲突的动静）；那一轮被停掉：冲突没人看过，
    不能照先前的交付算完成。"""
    s = await _works(db_session, monkeypatch)
    _news(s)
    await _says(s, BLUE)
    (behind,) = [turn for turn in await _turns(s.db, s.row) if turn.id != s.turn.id]
    assert NEW in behind.payload["work_note"]
    await _ends(s, s.turn, f"{s.row.code} 完成：做好了")
    assert unsettled.held(s.row)
    await _opens(s, behind)
    await _stops(s, behind, running=True)
    assert s.row.status == "waiting" and s.row.waiting_on["kind"] == "human"
    assert await _kept(s) == 1
    await _says(s, "接着做")
    (turn,) = await _turns(s.db, s.row)
    assert turn.payload["work_note"].count(NEW) == 1
    await _opens(s, turn)
    await _ends(s, turn, "看过了，不用改。")
    assert (s.row.status, s.row.summary) == ("done", "做好了")


# ---- 改派了、还没开工 ----------------------------------------


async def test_reassigning_while_the_old_turn_is_still_stopping(db_session, monkeypatch):
    """有人点了停止、那一轮还没真的停下，就改派了：它带走的动静交给接手的员工。"""
    s = await _lead(db_session, monkeypatch)
    _news(s)
    turn = await _runs(s)
    assert NEW in turn.payload["work_note"]
    assert await tasks.request_cancel(s.db, turn.id, "user_stop")
    await s.db.commit()
    other = await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    await s.db.commit()
    assert await _kept(s) == 1
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    await s.db.commit()
    (after,) = [each for each in await _turns(s.db, s.row) if each.bot_id == other.id]
    assert after.payload["work_note"].count(NEW) == 1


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


async def test_the_old_turn_fails_after_resuming(db_session, monkeypatch):
    """点了暂停马上又继续，旧的一轮没等停下自己先报了错：说明已经交给继续那一轮，不再并一次。"""
    s, old = await _carrying(db_session, monkeypatch, running=True)
    click = (s.db, s.lead, s.cipher, s.row, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    assert await _click(*click, "resume") == "work_task_resumed"
    await s.db.refresh(old)
    await _breaks(s, old, code="bad")
    (turn,) = [each for each in await _turns(s.db, s.row) if each.id != old.id]
    assert turn.payload["work_note"].count(REPORT) == 1
    assert "unseen_children" not in s.row.delivery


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
