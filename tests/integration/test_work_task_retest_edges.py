"""合并并上线和上线前复测连在一起的几种情形：同意只算到他最近点的那一步，没复测的不能绕过去，卡上和
交回的话照实写。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, Task, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import cards, flow, handover, retest, service, ship
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_delivery import PR, REPORT
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_retest import (
    NEXT,
    OFF,
    STEP,
    _close,
    _direct,
    _retests,
    _shipping,
    _staff,
    _submit,
    _work,
)
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import Case, _case, _push
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    WEB_ITEM,
    WEB_REPO,
    _platform_reads,
    _question,
    _repos,
    _tool,
    _writes,
)
from tests.integration.test_work_task_ship_scope import (
    LIVE,
    _on_main,
    _online,
    _other,
)

NEW = "b" * 40
MONEY = {"touches_money": True, "money_note": "改了售价"}
WEB_ONLY = {**MERGE_CARD, **WEB_ITEM}
WEB_LIVE = {"release_repo": WEB_REPO, "release_env": "sand"}


async def _live(case: Case) -> list[str]:
    """员工这一轮会被告知「他同意过、你直接做」的发布。"""
    lines = await ship.cleared(case.db, case.row, case.bob)
    return [line for line in lines if "发布到" in line]


async def _start(case: Case, *, build: bool = True) -> WorkTask:
    """有人能复测的，点了「合并并上线」。"""
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    done = {} if build else {"status": "in_progress", "conclusion": None}
    case.github.pushes = [_push(**done)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    return question


# ---- 最近一次只同意了合并的，更早的上线同意作废 ----


@pytest.mark.parametrize("money", [False, True])
async def test_merging_only_takes_the_earlier_go_live_back(
    db_session, monkeypatch: pytest.MonkeyPatch, money: bool
):
    """「合并并上线」没合成，改了代码再问时卡上写的是这次先只合并：之后问上线要发卡，不能拿第一次的
    同意去发。"""
    case, web = await _repos(db_session, monkeypatch, [OFF, NEXT], [STEP])
    web.pr["mergeable_state"] = "dirty"
    first = await _question(case, await _tool(case, WEB_ONLY))
    await _click(db_session, first, case.bob, "ship_ok")
    await case.tick()
    assert first.status == "done" and "有冲突" in first.summary

    web.pr.update(head={"sha": NEW}, mergeable_state="clean")
    item = {**WEB_ITEM, "report_commit": NEW, **(MONEY if money else {})}
    second = await _question(case, await _tool(case, {**BOTH, "more": [item]}))
    shown = str(cards.ask_elements(second, second.ask))
    assert "web 先只合并，等 r 发正式时一起发" in shown
    [held] = [one["held"] for one in second.ask["merge"]["more"]]
    # 两样都要告诉调度员：等谁一起发、上线前要先验过。
    assert (held["why"], held.get("also")) == ("with", "money" if money else None)
    await _click(db_session, second, case.bob, second.ask["options"][0]["key"])
    for _ in range(3):
        await case.tick(20)
    assert web.pr["merged"]
    for run_id in list(case.github.runs):
        case.github.finish(run_id)
    await case.tick(20)
    assert second.status == "done"
    note = await case.note()
    assert "先只合并了" in note and ("web 涉及钱、价格或预约报价" in note) is money
    assert not any("o/web" in line for line in await _live(case))

    out = await _tool(case, WEB_LIVE)
    assert "skipped" not in out, out
    asked = await _question(case, out)
    assert asked.ask["options"][0]["key"] == "release_ok"
    await case.tick(20)
    assert _writes(case.github, "/dispatches") in (["o/r"], [])


@pytest.mark.parametrize("why", ["schema", "with", "money"])
def test_answers_on_a_merge_only_card_say_the_release_was_not_agreed(why: str):
    held = {"repo_url": WEB_REPO, "repo": "web", "env": "sand", "last": True, "why": why}
    card = {"pr_url": "https://github.com/o/web/pull/7", "held": {**held, "after": ["r"]}}
    got = ship.answered({"chosen": "merge_ok", "merge": card})
    assert [(did, agreed) for did, _, agreed in got] == [("merge", True), ("release", False)]


# ---- 没复测的，不能叫员工替他直接上线 ----


@pytest.mark.parametrize("stopped", ["build", "github"])
async def test_staff_are_not_told_to_go_live_before_the_retest(
    db_session, monkeypatch: pytest.MonkeyPatch, stopped: str
):
    """停在构建那一步、还没复测：不写「他同意过发布、你直接做」；整段说明叫他交回。"""
    case = await _case(db_session, monkeypatch, [STEP])
    question = await _start(case, build=False)
    case.github.down = stopped == "github"
    for _ in range(ship.ERRORS_MAX + 5):
        await case.tick(600)
        if question.status == "done":
            break
    assert question.status == "done" and "没有发布" in question.summary
    assert await _retests(case, question) == [] and case.github.sent("/dispatches") == []
    assert await _live(case) == []


@pytest.mark.parametrize("step", [STEP, OFF])
async def test_staff_are_not_told_to_go_live_after_it_was_called_off(
    db_session, monkeypatch: pytest.MonkeyPatch, step: dict[str, Any]
):
    """正在复测、等构建时调度员按他说的「先不上」取消了：没做的不做了，也不叫员工替他去发。"""
    case = await _case(db_session, monkeypatch, [step])
    question = await _start(case, build=step is STEP)
    assert question.status == "waiting"
    args = {"code": question.code, "reason": "先不上"}
    out = await _use(db_session, case.row, case.lead, case.turn, "cancel_task", args)
    assert "没做的不做了" in str(out), out
    assert question.status == "cancelled"
    assert await ship.cleared(db_session, case.row, case.bob) == []


async def test_after_a_passed_retest_staff_may_finish_the_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """复测过了、发布没触发成功的：照旧列给员工。"""
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    case.github.workflows = set()
    await case.tick(10)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    [line] = await _live(case)
    assert "https://github.com/o/r 发布到 sand" in line


# ---- 重新发的卡照实写 ----


async def test_new_card_says_it_failed_for_other_kinds_of_work(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """不是开发类的事不记合并提交：复测没过，重新发的卡上照样写明。"""
    case = await _case(db_session, monkeypatch, [STEP])
    case.row.goal_kind = "operation"
    await db_session.commit()
    question = await _start(case)
    [child] = await _retests(case, question)
    assert (await _submit(case, child, False, "金额列是空的"))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert question.status == "done" and "卡上会写明复测没通过" in await case.note()
    _, again = await _again(case, {**SAND_CARD, "report_url": REPORT})
    shown = str(cards.ask_elements(again, again.ask))
    assert "复测没通过" in shown and "金额列是空的" in shown


@pytest.mark.parametrize("failed", [False, True])
async def test_a_report_made_afterwards_replaces_no_answer_but_not_a_failure(
    db_session, monkeypatch: pytest.MonkeyPatch, failed: bool
):
    """没等到结论、之后另外测过带着报告来问的，不再写没等到；没通过的带了报告也照旧写明。"""
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    if failed:
        assert (await _submit(case, child, False, "金额列是空的"))["ok"]
        await _close(case, child)
    await case.tick(10 if failed else retest.LIMIT.total_seconds() + 60)
    assert question.status == "done"
    _, again = await _again(case, {**SAND_CARD, "report_url": REPORT})
    shown = str(cards.ask_elements(again, again.ask))
    assert ("复测没通过" in shown) is failed and "没有等到测试环境的复测结论" not in shown


# ---- 同一个仓库的两件事都在等复测 ----


async def _both_waiting(db_session, monkeypatch) -> tuple[Case, WorkTask, WorkTask]:
    """这件的复测通过了，一起上线的 #5（另一件任务的）还在等复测。"""
    case = await _case(db_session, monkeypatch, [STEP])
    _platform_reads(monkeypatch, case)
    _online(case)
    _on_main(case)
    question = await _start(case)
    release = {**LIVE["release"], "owner": "o", "repo": "r", "verify": True}
    root = await _other(case, card={"release": release})
    asked = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    asked.status = "waiting"
    asked.waiting_on = {
        "kind": "ship",
        "action": "merge",
        "state": "queued",
        "user_id": str(case.bob.id),
        "human_text": "正在复测",
        "steps": [{"do": "release", "card": release}],
        "memo": {},
        "next_at": (case.at + timedelta(days=1)).isoformat(),
    }
    await db_session.commit()
    _on_main(case, 5, 7)
    [child] = await _retests(case, question)
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(10)
    return case, question, asked


async def test_waits_for_the_other_retest_instead_of_asking_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, question, asked = await _both_waiting(db_session, monkeypatch)
    assert question.status == "waiting" and case.github.sent("/dispatches") == []
    said = question.waiting_on["human_text"]
    assert "T-X5" in said and "复测" in said and "r#5" in said
    passed = {"passed": True, "commits": {"o/r": "x"}}
    db_session.add(
        WorkTaskEvent(
            work_task_id=asked.id,
            kind="ship",
            actor_type="system",
            agent_detail={"ok": True, "retest": passed},
        )
    )
    await db_session.commit()
    await case.tick(60)
    assert len(case.github.sent("/dispatches")) == 1


async def test_waiting_for_the_other_retest_has_an_end(db_session, monkeypatch: pytest.MonkeyPatch):
    """等不到就停下：交回的话写明等的是哪件的复测，新卡在那个 PR 后面写明还没复测通过。"""
    case, question, _ = await _both_waiting(db_session, monkeypatch)
    await case.tick(retest.LIMIT.total_seconds() - 60)
    assert question.status == "waiting"
    await case.tick(120)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    note = await case.note()
    assert "等 T-X5 的改动在测试环境复测通过了再问" in note and "验收、同意上线后再问" not in note
    _, again = await _again(case, SAND_CARD)
    lines = str(cards.ask_elements(again, again.ask)).split("\\n")
    [other] = [line for line in lines if "改 5" in line]
    [mine] = [line for line in lines if "改 7" in line]
    assert "还没在测试环境复测通过" in other and "复测" not in mine
    # 他看着点了同意：照发。
    await _click(db_session, again, case.bob, "release_ok")
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1


async def test_stops_at_once_when_the_other_retest_is_over(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """那一件已经停下、没通过：不用再等。"""
    case, question, asked = await _both_waiting(db_session, monkeypatch)
    asked.status, asked.waiting_on = "done", None
    await db_session.commit()
    await case.tick(60)
    assert question.status == "done" and "T-X5 合并了，还没在测试环境复测通过" in await case.note()


async def test_failed_retest_of_something_already_live_says_so(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """等复测的时候已经随别的发布上线了：不能说没有发布，也不叫人再发一次。"""
    case, question = await _shipping(db_session, monkeypatch)
    case.github.finish(case.github.start("promote.yml", actor="someone")["id"])
    [child] = await _retests(case, question)
    assert (await _submit(case, child, False, "金额列是空的"))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert question.status == "done"
    note = await case.note()
    assert "没有发布到" not in question.summary + note
    assert "已经随别的发布上了 sand（正式环境）" in note
    assert "退回旧版" in note and "先上的" not in note
    [told] = await _direct(case, case.bob.id)
    assert "没有发布到" not in str(told.payload) and "可以直接上" not in str(told.payload)


# ---- 整件事已经由人负责 ----


async def test_nobody_leads_it_any_more_stops_at_once(db_session, monkeypatch: pytest.MonkeyPatch):
    """整件事转交给人以后要复测、又派不出人：没有 AI 员工能安排，马上停下告诉放行人和负责的人。"""
    case = await _case(db_session, monkeypatch, [STEP])
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    alice = await db_session.get(User, case.alice.id)
    before_ask, before = case.row.ask, case.row.status
    target = service.Assignee("human", alice.id)
    kept = {"mode": "whole", "children": "keep", "base_url": BASE}
    await handover.hand_over(db_session, case.row, alice, target, **kept)
    await flow.settle(
        db_session,
        case.row,
        before_ask=before_ask,
        before_status=before,
        actor_id=alice.id,
        base_url=BASE,
    )
    await db_session.commit()
    case.github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "现在由alice负责" in question.summary
    [told] = await _direct(case, case.bob.id)
    assert "请alice" in str(told.payload) and "交给 AI 接着做" in str(told.payload)
    holder = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{case.row.id}:child:%"))
    )
    assert holder is not None and "交给 AI 接着做" in str(holder.payload)


# ---- 交回调度员的话 ----


async def test_only_merging_because_of_another_pr_is_not_reused_alone(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """因为同一张卡上有涉及钱的才都只合并：拿掉它单独问，按钮又是连上线一起，不能说不用再点。"""
    case, web = await _repos(db_session, monkeypatch, [STEP])
    web.pr["mergeable_state"] = "dirty"
    question = await _question(case, await _tool(case, {**BOTH, "more": [{**WEB_ITEM, **MONEY}]}))
    await _click(db_session, question, case.bob, "merge_ok")
    await case.tick()
    assert question.status == "done" and not case.github.pr["merged"]
    said = await db_session.scalar(
        select(WorkTaskEvent.agent_detail["next"].astext).where(
            WorkTaskEvent.work_task_id == question.id, WorkTaskEvent.agent_detail.has_key("next")
        )
    )
    assert "同样沿用这次的同意" not in said and "会连上线一起重新请他点" in said


async def test_the_lead_hears_why_the_retest_stopped(db_session, monkeypatch: pytest.MonkeyPatch):
    case, question = await _shipping(db_session, monkeypatch)
    [child] = await _retests(case, question)
    child.status = "waiting"
    child.waiting_on = {"kind": "human", "human_text": "卡住了：测试环境登录服务挂了，\n打不开"}
    await db_session.commit()
    await case.tick(20)
    woken = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{case.row.code}").order_by(Task.id.desc())
    )
    note = woken.payload["work_note"]
    assert woken.payload["work_trigger"] == "retest" and child.code in note
    assert "测试环境登录服务挂了， 打不开" in note and "先派人修好环境，再派复测" in note


# ---- 升级、退回旧版时步骤是另一个版本排的 ----


async def test_steps_planned_by_the_old_version_are_still_retested(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """卡上写着先复测再上线，步骤是升级前的进程排的（没有复测这一步）：补上，只复测一次。"""
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    steps = [step for step in question.waiting_on["steps"] if step["do"] != "verify"]
    assert [step["do"] for step in steps] == ["merge", "build", "release"]
    question.waiting_on = {**question.waiting_on, "steps": steps}
    await db_session.commit()
    await case.tick()
    [child] = await _retests(case, question)
    assert PR in child.brief and case.github.sent("/dispatches") == []
    assert (await _submit(case, child, True))["ok"]
    await _close(case, child)
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1 and len(await _retests(case, question)) == 1


def _release(name: str, **more: Any) -> dict[str, Any]:
    card = {"repo_url": f"https://github.com/o/{name}", "repo": name, "env": "sand", "last": True}
    return {"do": "release", "name": name, "card": {**card, **more}}


def test_added_retest_waits_for_every_build_and_never_repeats():
    build = {"do": "build", "name": "web", "card": _release("web")["card"]}
    steps = [_release("r", verify=True), build, _release("web", verify=True)]
    raw = {"kind": "ship", "steps": steps, "memo": {"checked": True}, "prs": [PR]}
    got = ship._state(raw)
    assert [step["do"] for step in got["steps"]] == ["build", "verify", "release", "release"]
    assert got["memo"] == {} and got["steps"][1]["prs"] == [PR]
    assert ship._state(got)["steps"] == got["steps"]

    def order(**state: Any) -> list[str]:
        return [step["do"] for step in ship._state({**raw, **state})["steps"]]

    planned = [step["do"] for step in steps]
    # 复测过了的、卡上没写要复测的不补；已经触发了的那一次也拦不住了，只管后面的。
    assert order(retested=True) == planned
    assert order(steps=[_release("r")]) == ["release"]
    assert order(memo={"run": 42}) == ["release", "build", "verify", "release"]


async def test_an_older_version_cannot_take_the_retest_for_a_release(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """旧版本把不认识的步骤都当发布做：复测这一步的 `card` 是空的，它没有东西可发；这个版本遇到不
    认识的步骤停下交回。"""
    case, question = await _shipping(db_session, monkeypatch)
    step, *more = question.waiting_on["steps"]
    assert step["do"] == "verify" and step["card"] == {} and step["cards"][0]["env"] == "sand"
    question.waiting_on = {
        **question.waiting_on,
        "steps": [{**step, "do": "later", "card": step["cards"][0]}, *more],
    }
    await db_session.commit()
    await case.tick(20)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "不认识" in question.summary
