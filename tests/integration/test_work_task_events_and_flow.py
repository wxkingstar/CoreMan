"""等的事、子任务结果、人的话攒着交回，和暂停、整件转给人、合并卡、群里终止碰在一起时，两边答应过的都在。

另有升级前写下的数据：没写 `wake_on` 的等待、`delivery` 里存着的子任务结果，新代码照原来的约定办。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.chat import dispatch
from coreman.core.db.models import OutboxItem, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    flow,
    github_hooks,
    handover,
    patrol,
    people,
    results,
    service,
    ship,
    waits,
)
from tests.integration.test_work_task_awaits import _other, _wait, _waiting
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import HEAD, _turns
from tests.integration.test_work_task_merge_ready import (
    _approved_in_events,
    _ask,
    _bob_on_github,
    _held,
    _hub,
    _questions,
    _review,
)
from tests.integration.test_work_task_people import NEW, _edit, _lapses, _parked
from tests.integration.test_work_task_pr_news import MINUTE, Hub, check, ci, maker, tick
from tests.integration.test_work_task_pr_talk import _comment as _on_the_pr
from tests.integration.test_work_task_pr_talk import _quiet_down
from tests.integration.test_work_task_results import REPORT, _ready, _runs
from tests.integration.test_work_task_waits import (
    BASE,
    _call,
    _child,
    _child_done,
    _ends,
    _lead,
    _opens,
    _runs_a_turn,
    _speaks,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

REMARK = "这里少了判空"
BLUE = "按钮改成蓝色"
LATER = "文案等我确认"
MONEY = "改了结算价的取整，影响所有卖家"


async def _note(s, row: WorkTask | None = None) -> str:
    """排着的只有一轮，返回交给它的说明。"""
    (turn,) = await _turns(s.db, row or s.row)
    return str(turn.payload["work_note"])


async def _settled(s) -> None:
    await s.db.commit()
    await s.db.refresh(s.row)


# ---- 子任务的结果只有一处存、一处交 ----------------------------------------


@pytest.mark.parametrize("ends", ["delivers", "says"])
async def test_a_result_stored_by_the_version_before_is_handed_over_once(
    db_session, monkeypatch, ends
):
    """升级前存下的 `unseen_children`、`hand_now`：没看过就交付的先不算，收尾时交一次。"""
    s = await _ready(db_session, monkeypatch, *(["A"] if ends == "delivers" else ["A", "B"]))
    a, *rest = s.children
    codes = [child.code for child in s.children]
    turn = s.turn = await _runs(s)
    await _opens(s, turn)
    a.status, a.summary = "done", "改好了"
    s.row.goal_kind, s.row.review_required = "operation", False
    s.row.delivery = {**(s.row.delivery or {}), "unseen_children": [a.code], "hand_now": True}
    s.row.waiting_on = {"kind": "task", "codes": codes}
    await _settled(s)
    if ends == "delivers":
        out = await _call(s, "submit_result", result="好了", output="o", digest="d", report="r")
        assert out["error"] == "unseen_results" and REPORT in str(out), out
        return
    await _ends(s, turn, "看一下。")
    assert (await _note(s)).count(REPORT) == 1
    assert not {results.UNSEEN, results.HAND_NOW} & set(s.row.delivery)
    await _runs_a_turn(s)
    assert await _turns(s.db, s.row) == []
    assert waits.current(s.row)["codes"] == [child.code for child in rest]


# ---- 等子任务 ----------------------------------------


async def test_what_the_version_before_waits_for_is_still_waited_for_in_full(
    db_session, monkeypatch
):
    """升级前存下的等待没写 `wake_on`，约好的是等齐：中间插进来别的一轮也不变成有一件就交。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    s.row.status = "waiting"
    s.row.waiting_on = {"kind": "task", "codes": [a.code, b.code], "human_text": "等子任务"}
    await _settled(s)
    await _child_done(s, a)
    assert await _turns(s.db, s.row) == []
    await _speaks(s, BLUE)
    told = await _runs_a_turn(s, "记下了。")
    assert BLUE in told
    left = waits.current(s.row)
    assert b.code in left["codes"] and "wake_on" not in left
    await tick(s)
    await _child_done(s, b)
    seen = told + await _note(s)
    assert seen.count(f"### {b.code} ") == 1 and seen.count(f"### {a.code} ") == 1


@pytest.mark.parametrize("wake_on", [None, "all"])
async def test_what_already_has_a_result_comes_first(db_session, monkeypatch, wake_on):
    """要等的里面有一件已经有结果：先交这一件。默认的写明 any，其余有一件就交；要等齐的照旧等齐。"""
    s = await _ready(db_session, monkeypatch, "A", "B", "C")
    a, b, c = s.children
    turn = s.turn = await _runs(s)
    await _opens(s, turn)
    await _child_done(s, a)
    assert (await _call(s, "wait_for", **({"wake_on": wake_on} if wake_on else {})))["ok"]
    await _ends(s, turn, "等结果。")
    assert f"### {a.code} " in await _note(s)
    await _runs_a_turn(s, "接着等。")
    left = waits.current(s.row)
    assert left["codes"] == [b.code, c.code] and left["wake_on"] == (wake_on or "any")
    await _child_done(s, b)
    assert len(await _turns(s.db, s.row)) == (0 if wake_on else 1)
    if wake_on:
        await _child_done(s, c)
        note = await _note(s)
        assert f"### {b.code} " in note and f"### {c.code} " in note


# ---- 暂停 ----------------------------------------


@pytest.mark.parametrize("where", ["card", "page"])
async def test_five_kinds_of_news_while_paused_come_with_the_resumed_turn(
    db_session, monkeypatch, where
):
    """子任务有结果、有人在子任务上说话、改了要求、等的事有结果、PR 检查没过又有人评论：暂停一直在，
    点了继续的那一轮按身份带上，一样不少、一样不重。"""
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    root, hub = s.row, Hub(monkeypatch)
    done, going = await _child(s, "写说明"), await _child(s, "写用例")
    done.report, going.reviewer_user_id = REPORT, s.alice.id
    other = await _other(s)
    await _quiet_down(s)
    assert (await _wait(s, {"task_done": "T-900"}))["ok"]
    assert await _click(s.db, s.lead, s.cipher, root, "alice", "pause") == "work_task_paused"
    await s.db.refresh(root)
    paused = dict(root.waiting_on)

    await _child_done(s, done)
    assert await execute.tell_parent(s.db, going, s.bob, BLUE)
    assert await execute.tell_parent(s.db, going, s.alice, LATER)
    await _edit(s, brief=NEW)
    other.status, other.summary = "done", "结算好了"
    await _on_the_pr(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    for n in range(4):
        await tick(s, hub, (2 + 2 * n) * MINUTE)
        assert root.waiting_on == paused and await _turns(s.db, root) == []
    # 自动叫的一律起不来，也不改写暂停。
    with pytest.raises(service.WorkTaskError) as refused:
        await execute.start(s.db, root, bot=s.lead, trigger="github", triggered_by={}, note="x")
    assert refused.value.status == 409 and "继续推进" in refused.value.message
    assert root.waiting_on == paused

    if where == "card":
        out = await _click(s.db, s.lead, s.cipher, root, "alice", "resume")
        assert out == "work_task_resumed"
    else:
        await execute.drive_start(s.db, root, s.alice)
        await s.db.commit()
    (turn,) = await _turns(s.db, root)
    note = turn.payload["work_note"]
    told = (REPORT, BLUE, "结算好了", REMARK, "unit")
    assert all(note.count(text) >= 1 for text in told), note
    assert [note.count(text) for text in told[:4]] == [1] * 4, note
    # 那一轮以 bob（代表人）的身份做：别人说的、改的不混进来，紧跟着另起一轮，写明是谁说的。
    assert LATER not in note and NEW not in note
    await _runs_a_turn(s)
    after = await _note(s)
    assert LATER in after and NEW in after and "alice" in after
    assert not any(text in after for text in told[:4])
    await _runs_a_turn(s)
    for n in range(3):
        await tick(s, hub, (20 + 2 * n) * MINUTE)
    assert await _turns(s.db, root) == [] and _waiting(s) == []
    assert not {"github_wake", results.UNSEEN, results.WORDS, "pr_news"} & set(root.delivery)


# ---- 整件事转给人负责 ----------------------------------------


async def _taken_over(s, children: str = "keep") -> None:
    before = s.row.ask, s.row.status
    await handover.hand_over(
        s.db,
        s.row,
        s.alice,
        service.Assignee("human", s.bob.id),
        mode="whole",
        children=children,
        base_url=BASE,
    )
    await flow.settle(
        s.db,
        s.row,
        before_ask=before[0],
        before_status=before[1],
        actor_id=s.alice.id,
        base_url=BASE,
    )
    await _settled(s)


async def _handed_back(s) -> None:
    """他在卡上点「交给 AI 接着做」。"""
    ask_id = str(s.row.ask["id"])
    await execute.answer(
        s.db, s.row, s.bob, ask_id=ask_id, option=service.TRY_AI, text="", channel="web"
    )
    await _settled(s)


async def _told(s) -> list[str]:
    """私聊告诉负责的人的动静，按先后。"""
    found = await s.db.scalars(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.like(f"work-task:{s.row.id}:news:%"))
        .order_by(OutboxItem.id)
    )
    items = list(found)
    assert {item.target["user_id"] for item in items} <= {"ou_bob"}
    return [str(item.payload["card"]) for item in items]


async def _looks(s, hub: Hub | None = None, after: int = 2) -> None:
    cfg = hub.cfg if hub else github_hooks.config()
    http = hub.http if hub else None
    await github_hooks.tick(
        s.db, utcnow() + after * MINUTE, cfg, http, issuance=None, base_url=BASE
    )
    await _settled(s)


async def test_news_reaches_the_person_who_took_it_over(db_session, monkeypatch):
    """检查没过、冲突、有人评论、等的事有了结果：私聊告诉他一次；他交回 AI 时和开工那一轮一起交。"""
    s = await _lead(db_session, monkeypatch)
    s.alice.github_login = "alice-gh"
    hub, other = Hub(monkeypatch), await _other(s)
    await _quiet_down(s)
    assert (await _wait(s, {"task_done": "T-900"}))["ok"]
    await _taken_over(s)
    assert s.row.assignee_bot_id is None and await _told(s) == []

    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    for n in range(3):
        await _looks(s, hub, 2 + 2 * n)
    (red,) = await _told(s)
    assert "检查" in red and "unit" in red
    await _on_the_pr(s)
    await _looks(s, hub, 12)
    assert len(told := await _told(s)) == 2 and REMARK in told[1]
    other.status, other.summary = "done", "结算好了"
    await s.db.commit()
    for n in range(3):
        await _looks(s, hub, 16 + 2 * n)
    assert len(told := await _told(s)) == 3 and "T-900" in told[2]
    assert await _turns(s.db, s.row) == []

    await _handed_back(s)
    note = await _note(s)
    assert "unit" in note and note.count(REMARK) == 1 and "T-900" in note, note
    await _runs_a_turn(s)
    for n in range(2):
        await _looks(s, hub, 30 + 2 * n)
    left = "".join(str(turn.payload["work_note"]) for turn in await _turns(s.db, s.row))
    assert not any(text in left for text in ("unit", REMARK, "T-900")) and len(await _told(s)) == 3


async def test_the_employee_who_made_it_still_fixes_it(db_session, monkeypatch):
    """转给人负责、子任务留着继续的：检查没过照旧叫做这个 PR 的员工去修，也告诉负责的人。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    await _taken_over(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    for n in range(3):
        await _looks(s, hub, 2 + 2 * n)
    assert "unit" in await _note(s, child)
    (told,) = await _told(s)
    assert "unit" in told and "处理" in told and s.staff.name in told


async def test_a_held_card_and_an_expired_one_are_told_to_him(db_session, monkeypatch):
    """压着的合并卡没人接着发了、员工发出去的确认卡过期了：都告诉负责的人，不停在没人知道的地方。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    turn = s.turn = await _runs(s)
    await _opens(s, turn)
    card = await _parked(s, "write_card")
    await _taken_over(s)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await _looks(s, hub, 4)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    (void,) = await _told(s)
    assert "作废" in void
    assert await _lapses(s, card) == 0
    _, lapsed = await _told(s)
    assert "没有在时限内处理" in lapsed
    kept = str(s.row.delivery["github_wake"])
    assert "没有在时限内处理" in kept and "作废" in kept


async def test_taking_over_stops_the_turn_once_and_waits_for_the_merge(db_session, monkeypatch):
    """转交时停掉在跑的一轮，它带着的子任务结果留着，交回 AI 时再带一次；选了停掉下面的、平台正在
    替人合并其中一件时不能转。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    await _child_done(s, s.children[0])
    (turn,) = await _turns(s.db, s.row)
    assert REPORT in turn.payload["work_note"]
    merging = s.children[1]
    before = merging.status, merging.waiting_on
    merging.status = "waiting"
    merging.waiting_on = {
        "kind": "ship",
        "steps": [{"do": "merge", "card": {}}],
        "memo": {},
        "claimed_at": utcnow().isoformat(),
    }
    await s.db.commit()
    with pytest.raises(service.WorkTaskError) as refused:
        await _taken_over(s, "stop")
    assert refused.value.status == 409 and turn.cancel_requested_at is None
    await s.db.rollback()
    await s.db.refresh(merging)
    merging.status, merging.waiting_on = before
    await s.db.commit()
    for each in (s.row, s.alice, s.bob, s.lead, turn, *s.children):
        await s.db.refresh(each)
    await _taken_over(s)
    await s.db.refresh(turn)
    assert turn.cancel_requested_at is not None
    turn.status = "cancelled"
    await s.db.commit()
    await _handed_back(s)
    assert (await _note(s)).count(REPORT) == 1


# ---- 合并卡 ----------------------------------------


@pytest.mark.parametrize("source", ["api", "events"])
async def test_a_pull_request_about_money_is_always_asked_on_a_card(
    db_session, monkeypatch, source
):
    """放行人先在 GitHub 上批准了涉及钱的 PR：卡照发，写明改了什么钱。不涉及的当他同意了。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    if source == "api":
        hub.reviews = [_review()]
    else:
        hub.cfg = github_hooks.Config()
        await _approved_in_events(s)
    out = await _ask(s, touches_money=True, money_note=MONEY)
    assert out.get("code") and "skipped" not in out, out
    (card,) = await _questions(s)
    assert card.status != "done" and card.ask["merge"]["money"] == MONEY


@pytest.mark.parametrize("money", [True, False])
async def test_a_held_card_goes_out_with_everything_it_must_carry(db_session, monkeypatch, money):
    """压着的合并卡变绿后自动发：走同一个入口，必填的都带着；涉及钱的不拿更早的批准顶。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    more: dict[str, Any] = {"touches_money": money}
    if money:
        more["money_note"] = MONEY
    await _held(s, **more)
    (kept,) = s.row.delivery["pending_cards"]
    assert kept["args"]["touches_money"] is money
    hub.checks[HEAD] = [check("unit", "success", 5)]
    if money:
        hub.reviews = [_review()]
    await ci(s, "success", run=5)
    await tick(s, hub, 3 * MINUTE)
    (card,) = await _questions(s)
    assert card.status != "done" and "pending_cards" not in s.row.delivery
    assert card.ask["gate"]["approvers"] == [str(s.bob.id)]
    merge = card.ask["merge"]
    assert merge["preview_url"] and merge["report_url"]
    assert merge.get("money", "") == (MONEY if money else "")


async def test_a_card_registered_without_the_money_answer_comes_back(db_session, monkeypatch):
    """登记时还没有「涉不涉及钱」这一项的：不替员工答，交回它补上再问。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    (kept,) = s.row.delivery["pending_cards"]
    args = {k: v for k, v in kept["args"].items() if k != "touches_money"}
    s.row.delivery = {**s.row.delivery, "pending_cards": [{**kept, "args": args}]}
    await _settled(s)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await tick(s, hub, 3 * MINUTE)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    note = await _note(s)
    assert "没发成" in note and "touches_money" in note


@pytest.mark.parametrize("why", ["closed", "unready"])
async def test_an_earlier_approval_goes_through_the_same_checks_as_a_click(
    db_session, monkeypatch, why
):
    """批准之后卡发过又收掉的（他打字说先不合），或验收、有人说的问题还没了结的：更早的批准不沿用。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    if why == "unready":

        async def unready(*_: Any) -> str:
            return "有人验收时说有问题、还没有复验通过"

        monkeypatch.setattr(ship, "unready", unready)
        hub.reviews = [_review()]
        out = await _ask(s)
        assert out.get("code") and "skipped" not in out, out
        return
    out = await _ask(s)
    (card,) = await _questions(s)
    assert out["code"] == card.code
    assert (await _call(s, "cancel_task", code=card.code, reason="他说先不合"))["ok"]
    await _settled(s)
    hub.reviews = [_review(at=utcnow() - timedelta(hours=1))]
    again = await _ask(s, question="再问一次，合并吗？")
    assert again.get("code") and "skipped" not in again, again


# ---- 巡检、GitHub 动静一起走 ----------------------------------------


async def test_a_paused_task_is_left_alone_even_when_a_turn_waited_too_long(
    db_session, monkeypatch
):
    """排了很久的一轮，到了约好的时间照样叫；暂停着的不管排多久、过没过截止都不叫。"""
    s = await _ready(db_session, monkeypatch, "A")
    await _speaks(s, BLUE)
    (turn,) = await _turns(s.db, s.row)
    turn.run_after = utcnow() - timedelta(hours=5)
    s.row.due_at = utcnow() - timedelta(hours=1)
    await _settled(s)
    assert await patrol.judge(s.db, s.row, utcnow()) is not None
    s.row.status, s.row.waiting_on = "waiting", {"kind": "paused", "human_text": "先停一停"}
    await _settled(s)
    assert await patrol.judge(s.db, s.row, utcnow()) is None


# ---- 群里终止 ----------------------------------------


@pytest.mark.parametrize("running", [True, False])
async def test_what_a_terminated_turn_carried_is_back_when_it_is_reopened(
    db_session, monkeypatch, running
):
    """群里说「不做了」：停掉的那一轮带着的子任务结果、GitHub 动静放回任务上，重开那一轮带上。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    s.alice.github_login = "alice-gh"
    hub, child = Hub(monkeypatch), s.children[0]
    await _quiet_down(s)
    await _on_the_pr(s)
    await tick(s, hub)
    await _child_done(s, child)
    (turn,) = await _turns(s.db, s.row)
    note = turn.payload["work_note"]
    assert REPORT in note and REMARK in note
    if running:
        await _opens(s, turn)
    plan = dispatch.Plan(action="stop", task_code=s.row.code, mode="cancel", reason="不做了")
    _, line = await dispatch.record(
        s.db,
        plan=plan,
        dispatcher=s.lead,
        chat_id=s.row.chat_id,
        event_id=None,
        requester_id=s.alice.id,
        requester_name="alice",
        requester_pid="ou_alice",
        staff=[],
        decision_id=None,
        chat_task_id=turn.id,
        live=True,
        base_url=BASE,
    )
    await _settled(s)
    assert "已终止" in line and s.row.status == "cancelled"
    if running:
        await _ends(s, turn, "已停止", log_status="stopped")
    else:
        turn.status = "cancelled"
        await s.db.commit()
    assert results.stored(s.row) == [child.code] and REMARK in str(s.row.delivery["github_wake"])

    await service.reopen(s.db, s.row, s.alice, "还是要做")
    assert await people.reopened(s.db, s.row, s.alice, "还是要做") == ""
    await _settled(s)
    note = await _note(s)
    assert note.count(REPORT) == 1 and note.count(REMARK) == 1, note
