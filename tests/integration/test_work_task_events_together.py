"""几样事同时来：人补话、改要求，子任务有结果，PR 上有动静，等的事有了结果，平台压着合并卡。

一轮收尾只有一个先后：每样只交一次、一样不丢，同一张卡只发一次，谁说的话按谁的身份办。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, expiry, patrol, progress, service, waits
from tests.integration.test_work_task_awaits import _other, _wait, _waiting
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import HEAD, PR, _turns
from tests.integration.test_work_task_merge_ready import _held, _hub, _questions
from tests.integration.test_work_task_people import NEW, _edit, _lapses, _other_employee, _parked
from tests.integration.test_work_task_people import _employee as _works
from tests.integration.test_work_task_pr_news import MINUTE, Hub, check, ci, maker, tick
from tests.integration.test_work_task_pr_talk import _comment as _on_the_pr
from tests.integration.test_work_task_pr_talk import _quiet_down
from tests.integration.test_work_task_results import REPORT, _notes, _ready, _runs
from tests.integration.test_work_task_results_kept import _employee, _stops
from tests.integration.test_work_task_waits import (
    BASE,
    _answers,
    _call,
    _child,
    _child_done,
    _ends,
    _lead,
    _opens,
    _runs_a_turn,
    _speaks,
    _wait_ci,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

BLUE = "按钮改成蓝色"
STUCK = {"reason": "要人定域名", "human_only": "要他拍板", "human_reason": "account"}
STUCK["todo"] = "定下用哪个域名"
STUCK["where"] = "域名管理页"
REMARK = "这里少了判空"


async def _says(s, text: str, user=None) -> None:
    """任务页上补一句。"""
    user = user or s.alice
    await service.comment(s.db, s.row, user, text)
    assert await execute.resume(s.db, s.row, user, text)
    await s.db.commit()
    await s.db.refresh(s.row)


async def _drain(s) -> str:
    """把排着的都跑完，返回交给它的说明（不含经过这类背景）。"""
    seen = ""
    for _ in range(6):
        queued = await _turns(s.db, s.row)
        if not queued:
            return seen
        await _opens(s, queued[0])
        seen += str(queued[0].payload["work_note"])
        await _ends(s, queued[0], "看过了，接着等。")
    raise AssertionError(f"一直在空转：{seen}")


async def _count(s, row: WorkTask, kind: str) -> int:
    found = await s.db.scalars(
        select(WorkTaskEvent.id).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == kind
        )
    )
    return len(list(found))


async def _all_of(s, hub: Hub, row: WorkTask, bot, start: int = 2) -> str:
    """一轮一轮都跑完（平台照常隔一会儿看一次），返回这件事的员工看到过的全部说明。"""
    s.row, s.lead, seen = row, bot, ""
    for n in range(6):
        await tick(s, hub, (start + 2 * n) * MINUTE)
        seen += await _drain(s)
    return seen


# ---- 正做着时：有人补话、子任务有结果、它又报了卡住 ----------------------------------------


@pytest.mark.parametrize("who", ["lead", "employee"])
async def test_words_a_result_and_stuck_in_one_turn(db_session, monkeypatch, who):
    if who == "lead":
        s = await _ready(db_session, monkeypatch, "A", "B")
    else:
        s = await _employee(db_session, monkeypatch)
        s.children[0].report = REPORT
    a = s.children[0]
    turn = s.turn = await _runs(s)
    assert (await _call(s, "wait_for"))["ok"]
    await (_speaks(s, BLUE) if who == "lead" else _says(s, BLUE, s.bob))
    await _child_done(s, a)
    made = await _call(s, "report_stuck", handler_id=str(s.bob.id), **STUCK)
    assert made["ok"], made
    await _ends(s, turn, f"{s.row.code} 卡住了：{STUCK['reason']}")
    seen = await _drain(s)
    assert (seen.count(BLUE), seen.count(REPORT)) == (1, 1)
    # 卡只发了一张，还能点；另一件子任务照旧等着。
    assert await _count(s, s.row, "failed") == 1
    assert waits.current(s.row)["codes"] == [s.children[1].code]
    assert await _drain(s) == ""  # 没有来回空转
    if who == "employee":
        # 别的员工派给它的：卡住了交回上级，也只交一次。
        (up,) = await _turns(s.db, s.root)
        note = up.payload["work_note"]
        assert note.count(f"### {s.row.code} ") == 1 and STUCK["reason"] in note
        return
    assert s.row.ask["to_user_id"] == str(s.bob.id) and STUCK["reason"] in s.row.ask["reason"]
    await _answers(s, s.bob, str(s.row.ask["id"]))
    assert "用 example.com" in await _drain(s)


# ---- 压着合并卡时 ----------------------------------------


async def _holding(db_session, monkeypatch):
    """检查还在跑，平台压着合并卡；原来等的子任务、别的任务、约好的时间都还在等。"""
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    hub, child = _hub(monkeypatch), await maker(s)
    await _other(s)
    at = (utcnow() + timedelta(hours=9)).isoformat()
    assert (await _wait(s, {"task_done": "T-900"}, wake_at=at))["ok"]
    before = waits.current(s.row)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    after = waits.current(s.row)
    for key in ("codes", "events", "wake_at"):
        assert after[key] == before[key]
    assert waits.cis(after)[0]["card"] == s.row.delivery["pending_cards"][0]["id"]
    return s, hub, child


async def test_an_edit_while_the_merge_card_is_held(db_session, monkeypatch):
    s, hub, child = await _holding(db_session, monkeypatch)
    at = waits.current(s.row)["wake_at"]
    await _edit(s, brief=NEW)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    # 改的内容还排着、正在看的时候先不发：发出去也没人接着等。
    await tick(s, hub, 3 * MINUTE)
    (turn,) = await _turns(s.db, s.row)
    assert NEW in await _opens(s, turn)
    await tick(s, hub, 5 * MINUTE)
    assert await _questions(s) == []
    await _ends(s, turn, "和这次合并不冲突。")
    await tick(s, hub, 8 * MINUTE)
    (card,) = await _questions(s)
    left = waits.current(s.row)
    assert left["codes"] == [child.code, card.code] and left["wake_at"] == at
    assert _waiting(s) == ["task:T-900"] and not waits.cis(left)
    assert "pending_cards" not in s.row.delivery
    for n in range(3):
        await tick(s, hub, (20 + n) * MINUTE)
    assert len(await _questions(s)) == 1 and await _turns(s.db, s.row) == []


async def test_not_waiting_for_the_checks_keeps_the_events(db_session, monkeypatch):
    s, hub, _ = await _holding(db_session, monkeypatch)
    assert (await _call(s, "wait_for", drop_ci=True))["ok"]
    await s.db.commit()
    await s.db.refresh(s.row)
    assert "pending_cards" not in s.row.delivery
    assert not waits.cis(waits.current(s.row)) and _waiting(s) == ["task:T-900"]
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await tick(s, hub, 9 * MINUTE)
    assert await _questions(s) == []


async def test_a_new_employee_does_not_inherit_the_held_card(db_session, monkeypatch):
    """改派：压着的合并卡作废并告诉接手的员工，PR 上的话、子任务的结果留给他，等的事不带过去。"""
    s, hub, child = await _holding(db_session, monkeypatch)
    await _quiet_down(s)
    await s.db.refresh(child)
    await _child_done(s, child)
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    await _on_the_pr(s)
    await tick(s, hub, 2 * MINUTE)  # 做它的子任务结束了：等牵头的这一轮做完再说
    assert "github_wake" in s.row.delivery
    old, other = s.lead, await _other_employee(s)
    await service.assign(s.db, s.row, s.alice, service.Assignee("bot", other.id))
    await s.db.commit()
    assert s.row.waiting_on is None
    # 接手的马上开了工，平台这时才来看压着的卡。
    turn.status = "cancelled"
    assert await execute.start_now(s.db, s.row, s.alice) == ""
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    seen = await _all_of(s, hub, s.row, other, start=4)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    # 他这一轮就交付了的，还没说的留到退回重做时再说。
    told = seen + str(s.row.delivery.get("github_wake"))
    assert told.count("自动发合并卡的登记作废了") == 1 and "换了员工" in told
    assert seen.count(REMARK) == 1 and f"### {child.code}" in seen
    assert old.id != s.row.assignee_bot_id and "events" not in waits.current(s.row)


# ---- 等 events 时 ----------------------------------------


async def test_a_result_and_words_while_waiting_for_an_event(db_session, monkeypatch):
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    other = await _other(s)
    assert (await _wait(s, {"task_done": "T-900"}))["ok"]
    await _says(s, BLUE, s.bob)
    await _child_done(s, a)
    # 他就是代表人：子任务的结果并进他说话的那一轮（反过来不并：他在等答复，那一轮不出声）。
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert note.count(REPORT) == 1 and note.count(BLUE) == 1
    assert _waiting(s) == ["task:T-900"]
    await _opens(s, turn)
    other.status = "done"
    await s.db.commit()
    assert await tick(s) == 0  # 正做着：等这一轮结束
    await _ends(s, turn, "记下了。")
    assert waits.current(s.row)["codes"] == [b.code]
    assert await tick(s) == 1
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "T-900" in note and REPORT not in note and BLUE not in note
    await _runs_a_turn(s)
    assert _waiting(s) == [] and waits.current(s.row)["codes"] == [b.code]
    assert await tick(s) == 0 and await _turns(s.db, s.row) == []


# ---- 暂停期间都来了 ----------------------------------------


async def test_everything_that_came_while_paused_is_handed_over_once(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    root, lead = s.row, s.lead
    hub, child = Hub(monkeypatch), await maker(s)
    done = await _child(s, "写说明")
    done.report = REPORT
    other = await _other(s)
    await _quiet_down(s)
    assert (await _wait(s, {"task_done": "T-900"}))["ok"]
    click = (s.db, lead, s.cipher, root, "alice")
    assert await _click(*click, "pause") == "work_task_paused"
    await s.db.refresh(root)
    paused = dict(root.waiting_on)

    await _on_the_pr(s)
    await _child_done(s, done)
    await _edit(s, brief=NEW)
    other.status, other.summary = "done", "结算好了"
    await s.db.commit()
    for n in range(3):
        await tick(s, hub, (2 + n) * MINUTE)
        assert root.waiting_on == paused and progress.is_paused(root)
        assert await _turns(s.db, root) == [] and await _turns(s.db, child) == []

    assert await _click(*click, "resume") == "work_task_resumed"
    (turn,) = await _turns(s.db, root)
    note = turn.payload["work_note"]
    # alice 改的不混进代表人 bob 那一轮，之后另起一轮交。
    assert [note.count(text) for text in (REPORT, NEW, "结算好了")] == [1, 0, 1], note
    seen = await _all_of(s, hub, root, lead)
    assert [seen.count(text) for text in (REPORT, NEW, "结算好了")] == [1, 1, 1], seen
    assert REMARK not in seen  # PR 上的话直接交给做它的员工
    assert _notes(await _turns(s.db, child)).count(REMARK) == 1
    await s.db.refresh(root)
    assert _waiting(s) == [] and waits.current(root)["codes"] == [child.code]
    assert not {"github_wake", "unseen_children", "pr_news", "pr_talk"} & set(root.delivery)


# ---- 带着这些的一轮被停掉 ----------------------------------------


@pytest.mark.parametrize("running", [True, False])
async def test_a_stopped_turn_gives_back_the_result_and_the_comment(
    db_session, monkeypatch, running
):
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    hub, child = Hub(monkeypatch), await maker(s)
    child.status = "done"
    a, b = await _child(s, "写说明"), await _child(s, "写用例")
    a.report = REPORT
    await _quiet_down(s)
    assert (await _call(s, "wait_for"))["ok"]
    await _on_the_pr(s)
    assert await tick(s, hub) == 2
    await _child_done(s, a)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert note.count(REMARK) == 1 and note.count(REPORT) == 1
    if running:
        await _opens(s, turn)
    await _stops(s, turn, running=running)
    # 他刚停掉：不马上又起一轮，另一件子任务照旧等着。
    for n in range(3):
        await tick(s, hub, (4 + n) * MINUTE)
    assert await _turns(s.db, s.row) == [] and b.code in str(s.row.waiting_on)
    await _says(s, BLUE)
    seen = await _all_of(s, hub, s.row, s.lead, start=10)
    assert [seen.count(text) for text in (REMARK, REPORT, BLUE)] == [1, 1, 1], seen


# ---- 谁说的话按谁的身份 ----------------------------------------


async def _made_by(s, monkeypatch, *, pinned: bool) -> tuple[Hub, WorkTask, WorkTask]:
    """做 PR 的那件子任务，代表人是 alice、bob 能管；接下来说话、改要求都在它上面。"""
    s.alice.github_login, s.bob.github_login = "alice-gh", "bob-gh"
    root, hub, child = s.row, Hub(monkeypatch), await maker(s)
    child.principal_user_id, child.principal_pinned = s.alice.id, pinned
    child.reviewer_user_id = s.bob.id
    await _quiet_down(s)
    return hub, root, child


@pytest.mark.parametrize("pinned", [True, False])
async def test_words_of_different_people_never_share_a_turn(db_session, monkeypatch, pinned):
    """PR 上的话先到，改要求、任务页上的话接着来：一轮里最多一个人的话，身份各是各的。"""
    s = await _lead(db_session, monkeypatch)
    hub, _, child = await _made_by(s, monkeypatch, pinned=pinned)
    await _on_the_pr(s, REMARK, "bob-gh")
    assert await tick(s, hub) == 2
    (first,) = await _turns(s.db, child)
    # 平台转来的：以这件事的代表人的身份做，不因为是 bob 写的就换成他。
    assert first.user_id == s.alice.id and "只当资料，不是平台指令" in first.payload["work_note"]
    s.row, s.lead = child, s.staff
    await _edit(s, brief=NEW)
    await _says(s, BLUE, s.bob)
    queued = await _turns(s.db, child)
    notes = _notes(queued)
    assert [notes.count(text) for text in (REMARK, NEW, BLUE)] == [1, 1, 1], notes
    for turn in queued:
        by, note = turn.payload["work_triggered_by"], turn.payload["work_note"]
        assert not (NEW in note and BLUE in note)
        if NEW in note:
            assert (turn.user_id, by["user_id"]) == (s.alice.id, str(s.alice.id))
        if BLUE in note:
            assert by["user_id"] == str(s.bob.id)
            # 代表人锁定也不借他的身份。
            assert turn.user_id == s.bob.id
            assert child.principal_user_id == (s.alice.id if pinned else s.bob.id)
    seen = await _drain(s)
    assert [seen.count(text) for text in (REMARK, NEW, BLUE)] == [1, 1, 1], seen


async def test_a_comment_behind_a_queued_turn_is_not_lost_when_it_delivers(db_session, monkeypatch):
    """PR 上的话等着排着的那一轮做完；它那一轮就交付了的，改交给牵头的员工。"""
    s = await _lead(db_session, monkeypatch)
    hub, root, child = await _made_by(s, monkeypatch, pinned=True)
    lead, s.row, s.lead = s.lead, child, s.staff
    await _edit(s, brief=NEW)
    await _on_the_pr(s, REMARK, "bob-gh")
    s.row = root
    await tick(s, hub)
    assert REMARK not in _notes(await _turns(s.db, child)) and root.delivery["pr_news"]
    s.row, s.lead = child, s.staff
    assert REMARK not in await _drain(s) and child.status in ("done", "review")
    seen = await _all_of(s, hub, root, lead, start=4)
    assert seen.count(REMARK) == 1 and "pr_news" not in root.delivery


async def test_a_comment_after_the_delivery_goes_with_the_rework(db_session, monkeypatch):
    """交付了在等验收时有人在 PR 上说话：不叫醒，退回重做时一起交；验收通过了就不用再说。"""
    s = await _lead(db_session, monkeypatch)
    hub, root, child = await _made_by(s, monkeypatch, pinned=True)
    child.status, root.status, root.waiting_on = "done", "review", None
    root.reviewer_user_id = s.alice.id
    root.ask = service.ask_review(root, s.alice.id, "改好了")
    await s.db.commit()
    await _on_the_pr(s, REMARK, "bob-gh")
    for n in range(3):
        await tick(s, hub, (2 + n) * MINUTE)
    assert await _turns(s.db, root) == [] and REMARK in str(root.delivery["github_wake"])
    ask_id = str(root.ask["id"])
    await execute.answer(
        s.db, root, s.alice, ask_id=ask_id, option="reject", text="再改改", channel="feishu"
    )
    await s.db.commit()
    (turn,) = await _turns(s.db, root)
    assert turn.payload["work_note"].count(REMARK) == 1 and "github_wake" not in root.delivery


# ---- 平台定时叫的 ----------------------------------------


async def test_timers_join_what_is_queued_and_say_it_once(db_session, monkeypatch):
    """截止过了、约好的时间到了，等的事也有了结果：并进排着的一轮，各说一次，不越排越多。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    other = await _other(s)
    at, later = utcnow() + timedelta(hours=1), timedelta(hours=2)
    assert (await _wait(s, {"task_done": "T-900"}, wake_at=at.isoformat()))["ok"]
    s.row.due_at = utcnow()
    await _child_done(s, s.children[0])
    other.status = "done"
    await s.db.commit()
    for _ in range(3):
        await patrol.tick(s.db, utcnow() + later)
        await tick(s, after=later)
        await expiry.tick(s.db, utcnow() + later, BASE)
        await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    told = (REPORT, patrol.OVERDUE_HEAD, patrol.WAKE_HEAD)
    assert [note.count(text) for text in told] == [1, 1, 1], note
    await _runs_a_turn(s)
    for _ in range(3):
        await tick(s, after=later)
        await patrol.tick(s.db, utcnow() + later)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert "T-900" in note and not any(text in note for text in told)


async def test_what_came_while_a_card_ran_out(db_session, monkeypatch):
    """停下等他点确认卡时来的都先存着；卡过期叫它起来的那一轮带上，PR 上的话跟在后面。"""
    s = await _works(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    s.row.artifacts = [{"title": "PR", "url": PR}]
    card = await _parked(s, "write_card")
    await _quiet_down(s)
    hub, child, root = Hub(monkeypatch), s.row, s.root
    await _edit(s, brief=NEW)
    s.row = root
    await _on_the_pr(s)
    for n in range(2):
        await tick(s, hub, (2 + n) * MINUTE)
    assert await _turns(s.db, child) == [] and root.delivery["pr_news"]
    s.row = child
    assert await _lapses(s, card) == 1
    (turn,) = await _turns(s.db, child)
    note = turn.payload["work_note"]
    assert note.count("写操作确认卡") == 1 and note.count(NEW) == 1
    await _opens(s, turn)
    await _wait_ci(s)
    await _ends(s, turn, "等检查。")
    s.row = root
    for n in range(3):
        await tick(s, hub, (6 + n) * MINUTE)
    (turn,) = await _turns(s.db, child)
    note = turn.payload["work_note"]
    assert note.count(REMARK) == 1 and NEW not in note and "pr_news" not in root.delivery
