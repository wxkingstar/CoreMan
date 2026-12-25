"""发合并卡之前先看检查和冲突：没过的先叫员工修，都过了平台自动发；已经在 GitHub 上批准的不再问。"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import (
    BackgroundRun,
    OutboxItem,
    RepoGate,
    Task,
    User,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    agent_tools,
    carry,
    execute,
    github_hooks,
    github_person,
    merge_ready,
    merge_review,
    service,
    ship,
    ship_steps,
    waits,
)
from tests.integration.test_work_task_carry import (
    MERGE_CARD,
    NEXT,
    SAND,
    SYNCED,
    _again,
    _case,
    _conflicted,
    _fake_github,
)
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_github_hooks import HEAD, NEW_HEAD, PR, _event, _run, _turns
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_pr_news import (
    BASE_HEAD,
    MINUTE,
    Hub,
    check,
    ci,
    history,
    maker,
    notes,
    rests,
    tick,
)
from tests.integration.test_work_task_waits import (
    PR8,
    _call,
    _child,
    _child_done,
    _ends,
    _lead,
    _opens,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_waits_handed_back import CIPHER

MERGE_URL = "https://github.com/o/r/pull/7"


@pytest.fixture(autouse=True)
def _no_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR 改的文件都读得到，没有表结构改动（读不到的卡上会写明，见 `cards.notices`）。"""

    async def none(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(merge_review, "migrations", none)


def _hub(monkeypatch: pytest.MonkeyPatch, *numbers: int, **more: str) -> Hub:
    hub = Hub(monkeypatch, *numbers, **more)

    @asynccontextmanager
    async def connect():
        yield hub.http

    async def has_token(*_: Any) -> bool:
        return True

    monkeypatch.setattr(merge_ready, "connect", connect)
    monkeypatch.setattr(github_person, "has_token", has_token)
    return hub


def _args(s, **more: Any) -> dict[str, Any]:
    return {
        "question": "同意合并这个 PR 吗？",
        "context": "看 PR 和分支测试环境",
        "to_user_id": str(s.bob.id),
        "pr_url": PR,
        "preview_url": "https://r-1.dev.example.com",
        "report_url": "https://files.example.com/review-7.html",
        "report_commit": HEAD,
        "touches_money": False,
        **more,
    }


async def _ask(s, **more: Any) -> dict[str, Any]:
    out = await _call(s, "ask_human", **_args(s, **more))
    await s.db.commit()
    await s.db.refresh(s.row)
    return out


async def _questions(s) -> list[WorkTask]:
    rows = await s.db.scalars(
        select(WorkTask)
        .where(WorkTask.parent_id == s.row.id, WorkTask.brief.like("[问题]%"))
        .order_by(WorkTask.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _held(s, **more: Any) -> dict[str, Any]:
    out = await _ask(s, **more)
    assert out.get("skipped") == "checks", out
    assert await _questions(s) == []
    await _finish_runs(s.db, s.row)
    await s.db.commit()
    return out


# ---- 发之前先看 --------------------------------------------------------------------------------


async def test_red_checks_go_to_the_employee_and_the_card_follows_by_itself(
    db_session, monkeypatch
):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    out = await _held(s)
    assert child.code in out["next"] and "自动发卡" in out["next"] and "结束这一轮" in out["next"]
    assert s.row.status == "waiting" and s.row.waiting_on["ci"]["pr_url"] == PR
    await tick(s, hub)
    (note,) = await notes(s, child)
    assert "unit" in note and "修好" in note
    assert await _questions(s) == [] and await _turns(s.db, s.row) == []

    # 它推了新提交，还在跑：先不发。
    await rests(s, child)
    hub.prs[7]["head"] = {"sha": NEW_HEAD}
    hub.checks[NEW_HEAD] = [check("unit", None, 8)]
    await _event(s.db, "workflow_run", _run(8, "tests", "in_progress", None, NEW_HEAD))
    await tick(s, hub, 12 * MINUTE)
    assert await _questions(s) == []
    # 都过了：按当时的参数自动发出去，牵头的不用起来一轮。
    hub.checks[NEW_HEAD] = [check("unit", "success", 8)]
    await ci(s, "success", run=8, head=NEW_HEAD)
    assert await tick(s, hub, 14 * MINUTE) == 1
    (card,) = await _questions(s)
    assert card.ask["question"] == "同意合并这个 PR 吗？" and card.ask["merge"]["pr_url"] == PR
    assert card.ask["to_user_id"] == str(s.bob.id)
    assert "pending_cards" not in s.row.delivery
    # 原来在等的子任务照旧等着。
    assert s.row.waiting_on["codes"] == [child.code, card.code]
    assert not waits.cis(s.row.waiting_on)
    assert await _turns(s.db, s.row) == []
    assert any(card.code in line for line in await history(s))
    await tick(s, hub, 30 * MINUTE)
    assert len(await _questions(s)) == 1


async def test_a_conflict_is_fixed_before_anyone_is_asked(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.conflicts()
    out = await _held(s)
    assert "冲突" in out["next"]
    await tick(s, hub)
    assert "冲突" in (await notes(s, child))[0]


async def test_checks_still_running_register_and_send_when_green(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    out = await _held(s)
    assert "还在跑" in out["next"]
    await tick(s, hub)
    assert await _questions(s) == [] and await notes(s, child) == []
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    assert await tick(s, hub, 3 * MINUTE) == 1
    assert len(await _questions(s)) == 1


async def test_running_checks_that_turn_red_go_to_the_employee(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    await tick(s, hub, 3 * MINUTE)
    assert len(await notes(s, child)) == 1 and await _questions(s) == []
    assert s.row.delivery["pending_cards"]


async def test_the_lead_seeing_red_itself_does_not_count_as_telling_the_employee(
    db_session, monkeypatch
):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    got = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert got["done"] and not got["passed"]
    await _held(s)
    await tick(s, hub)
    assert len(await notes(s, child)) == 1


async def test_without_an_employee_the_lead_is_told_to_send_one(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    child.status = "done"
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    out = await _held(s)
    assert "派员工" in out["next"] and "unit" in out["next"]
    await tick(s, hub)
    assert await _turns(s.db, s.row) == []  # 当场说过了，不另外叫


@pytest.mark.parametrize("why", ["none", "green", "release_red", "base_red"])
async def test_the_card_is_sent_as_usual(db_session, monkeypatch, why):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    if why == "green":
        hub.checks[HEAD] = [check()]
    elif why == "release_red":
        hub.checks[HEAD] = [check(), check("release", "failure", 9)]
        hub.runs = [{"id": 1, "name": "tests"}, {"id": 9, "name": "ship"}]
    elif why == "base_red":
        hub.checks = {HEAD: [check("e2e", "failure")], BASE_HEAD: [check("e2e", "failure")]}
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out
    assert ("e2e" in out.get("checks", "")) == (why == "base_red")
    assert "pending_cards" not in s.row.delivery


@pytest.mark.parametrize("why", ["down", "no_token"])
async def test_an_unreadable_github_still_sends_the_card_and_says_so(db_session, monkeypatch, why):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    if why == "down":
        hub.down = True
    else:
        hub.cfg = github_hooks.Config()
    out = await _ask(s)
    assert out.get("code") and "没核对到" in out["checks"], out


@pytest.mark.parametrize(
    "denied,said",
    [
        (("/status",), ["外部 CI 报的提交状态"]),
        (("/check-runs",), ["GitHub Actions 以外的检查"]),
        (("/check-runs", "/status"), ["GitHub Actions 以外的检查", "外部 CI 报的提交状态"]),
        ((), []),
    ],
)
async def test_checks_the_token_may_not_see_are_named(db_session, monkeypatch, denied, said):
    """平台的令牌没有权限看的检查：照常发卡，告诉员工哪些没有核对。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.denied = denied
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out
    assert ("没有权限看" + "、".join(said) in out.get("checks", "")) is bool(said), out


async def test_one_of_several_prs_holds_the_card_and_all_of_them_are_kept(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await maker(s)
    opened = {"stage": "pr_open", "url": PR8}
    assert (await _call(s, "record_stage", **opened))["ok"]
    s.row.delivery = {
        **s.row.delivery,
        "history": [*s.row.delivery["history"], {"stage": "accepted"}],
    }
    await s.db.commit()
    hub.checks = {HEAD: [check("unit", "failure", 5)], NEW_HEAD: [check()]}
    second = {
        "pr_url": PR8,
        "report_url": "https://files.example.com/8",
        "report_commit": NEW_HEAD,
        "touches_money": False,
    }
    out = await _held(s, more=[second])
    assert "#8" in out["next"]
    hub.checks[HEAD] = [check("unit", "success", 6)]
    await ci(s, "success", run=6)
    assert await tick(s, hub, 3 * MINUTE) == 1
    (card,) = await _questions(s)
    urls = [one["pr_url"] for one in merge_review.each(card.ask["merge"])]
    assert urls == [PR, PR8]


async def test_an_approval_carried_over_also_waits_for_the_checks(db_session, monkeypatch):
    """他之前同意过、可以沿用的：检查没过也不直接合并，变绿后接着沿用，不发卡。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _conflicted(case, monkeypatch, "merge_ok")
    await _fake_github(monkeypatch, SYNCED)
    hub = _hub(monkeypatch, repo="o/r")
    hub.prs[7]["head"] = {"sha": NEXT}
    hub.checks[NEXT] = [check("unit", "failure", 5)]
    out, _ = await _again(case, MERGE_CARD)
    assert out["skipped"] == "checks", out
    await case.tick()
    assert not case.github.pr.get("merged")
    await _finish_runs(case.db, case.row)
    hub.checks[NEXT] = [check("unit", "success", 6)]
    done = _run(6, "tests", "completed", "success", NEXT)
    done["repository"] = {"full_name": "o/r"}
    await _event(case.db, "workflow_run", done)
    s = SimpleNamespace(db=case.db, row=case.row)
    assert await tick(s, hub, 3 * MINUTE) == 1
    last = (await _questions(s))[-1]
    assert last.waiting_on["kind"] == "ship" and last.assignee_user_id == case.bob.id
    assert last.code in case.row.waiting_on["codes"]
    await case.tick()
    assert case.github.pr["merged"]


async def test_the_employee_hears_it_even_if_it_had_seen_all_passed(db_session, monkeypatch):
    """它等到过这个提交「全部通过」，之后变红：说了「平台已叫它去修」就要真的叫到。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
    assert got["passed"]
    hub.checks[HEAD].append(check("e2e", "failure", 6))
    out = await _held(s)
    assert child.code in out["next"]
    await tick(s, hub)
    assert "e2e" in (await notes(s, child))[0]


async def test_the_employee_hears_it_even_if_a_reviewer_is_waiting_for_it(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    reviewer = await _child(s, "评审")
    reviewer.assignee_bot_id = s.lead.id
    await rests(s, reviewer)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await github_hooks.wait_ci(s.db, reviewer, s.lead.id, PR, [], utcnow(), hub.http)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await _held(s)
    await tick(s, hub)
    assert len(await notes(s, child)) == 1
    assert len(await history(s)) == 1


async def test_a_failed_commit_status_is_told_once_though_the_checks_passed(
    db_session, monkeypatch
):
    """外部 CI 报的提交状态没过，`wait_for_ci` 看不到、说全部通过：不能因此隔一会儿又叫它一次。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check()]
    hub.statuses = [{"context": "scan", "state": "failure", "created_at": utcnow().isoformat()}]
    await _held(s)
    await tick(s, hub)
    assert "scan" in (await notes(s, child))[0]
    later = utcnow() + 4 * MINUTE
    got = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], later, hub.http)
    assert got["passed"]
    await rests(s, child)
    for after in (15, 30, 45):
        await tick(s, hub, after * MINUTE)
    assert await notes(s, child) == []


@pytest.mark.parametrize("same_workflow", [True, False])
async def test_a_check_run_again_and_green_does_not_hold_the_card(
    db_session, monkeypatch, same_workflow
):
    """草稿时那次没过、转成正式又触发一次过了：没有新提交也照常发卡；别家同名的不算。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", "failure", 5), check("unit", "success", 9)]
    hub.runs = [
        {"id": 5, "name": "tests", "workflow_id": 1, "event": "pull_request"},
        {"id": 9, "name": "x", "workflow_id": 1 if same_workflow else 2, "event": "pull_request"},
    ]
    out = await _ask(s)
    assert bool(out.get("code")) is same_workflow, out


async def test_a_check_that_never_starts_is_not_waited_for_forever(db_session, monkeypatch):
    """排着队、没写什么时候开始的检查：从第一次看到这个提交起算，太久就照常发卡并写明。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    queued = {**check("scan", None, 5), "status": "queued", "started_at": None}
    hub.checks[HEAD] = [check(), {**queued, "html_url": "https://scan.example.com/5"}]
    await _held(s)
    clock = {"now": utcnow() + 80 * MINUTE}
    monkeypatch.setattr(merge_ready, "task_now", lambda: clock["now"])
    assert await tick(s, hub, 80 * MINUTE) == 0
    clock["now"] = utcnow() + 95 * MINUTE
    assert await tick(s, hub, 95 * MINUTE) == 1
    (card,) = await _questions(s)
    assert card.ask["merge"]["pr_url"] == PR


@pytest.mark.parametrize("held", [True, False])
async def test_a_child_that_ends_meanwhile_is_handed_back(db_session, monkeypatch, held):
    """合并卡压着时别的子任务做完了：照样交回牵头的员工（没压着的作对照）。"""
    s = await _lead(db_session, monkeypatch)
    hub, _ = _hub(monkeypatch), await maker(s)
    other = await _child(s, "写文档")
    await _finish_runs(s.db, s.row)
    await _finish_runs(s.db, other)
    s.row.status, s.row.waiting_on = "waiting", {"kind": "human", "human_text": "等人补一句"}
    assert await execute.resume(s.db, s.row, s.bob, "可以问合并了")
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    await _opens(s, turn)
    if held:
        hub.checks[HEAD] = [check("unit", None, 5)]
        assert (await _ask(s))["skipped"] == "checks"
    await _ends(s, turn, "先等检查。")
    await _child_done(s, other)
    await tick(s, hub, 5 * MINUTE)
    assert any(other.code in note for note in await notes(s, s.row))
    if held:  # 交回一轮之后，登记还在
        assert s.row.delivery["pending_cards"] and waits.cis(waits.current(s.row))


async def test_the_employee_handing_back_unfixed_leads_somewhere(db_session, monkeypatch):
    """没过的和改动无关，员工写明依据交回：牵头的叫得起来，再问时告诉它交给人定。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("coverage", "failure", 5)]
    out = await _held(s)
    assert "技术负责人" not in out["next"]  # 先让员工看
    await tick(s, hub)
    await rests(s, child)
    await _child_done(s, child)
    assert any(child.code in note for note in await notes(s, s.row))
    out = await _ask(s)
    assert out["skipped"] == "checks" and "问技术负责人（不带 pr_url）" in out["next"], out


async def test_a_red_pr_nobody_works_on_comes_back_to_the_lead_once(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    child.status = "done"
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await _held(s)
    for after in (12, 60, 85):
        await tick(s, hub, after * MINUTE)
    assert await notes(s, s.row) == []
    await tick(s, hub, 100 * MINUTE)
    (note,) = await notes(s, s.row)
    assert "还没有发卡" in note and "unit" in note and "技术负责人" in note
    await _finish_runs(s.db, s.row)
    s.row.waiting_on = s.row.waiting_on["kept"]
    await s.db.commit()
    await tick(s, hub, 300 * MINUTE)
    assert await notes(s, s.row) == [] and s.row.delivery["pending_cards"]


# ---- 登记作废 ----------------------------------------------------------------------------------


async def _registered(s, monkeypatch) -> Hub:
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    return hub


async def test_asking_again_replaces_the_one_registered_before(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.checks[HEAD] = [check()]
    out = await _ask(s, question="再问一次，合并吗？")
    assert out.get("code"), out
    assert "pending_cards" not in s.row.delivery and not waits.cis(waits.current(s.row))
    await _finish_runs(s.db, s.row)
    await tick(s, hub, 30 * MINUTE)
    assert len(await _questions(s)) == 1


async def test_a_pause_voids_it_and_resuming_says_so(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "pause")
    await s.db.refresh(s.row)
    waiting = dict(s.row.waiting_on)
    hub.checks[HEAD] = [check()]
    await ci(s, "success", run=5)
    for after in (3, 10):
        await tick(s, hub, after * MINUTE)
    assert s.row.waiting_on == waiting and s.row.waiting_on["kind"] == "paused"
    assert await _questions(s) == [] and await _turns(s.db, s.row) == []
    assert "pending_cards" not in s.row.delivery
    await _click(s.db, s.lead, s.cipher, s.row, "alice", "resume")
    await s.db.refresh(s.row)
    assert "作废" in (await notes(s, s.row))[0]
    await tick(s, hub, 12 * MINUTE)
    assert not waits.cis(waits.current(s.row))  # 不会一直等一张不会发的卡
    assert await _questions(s) == []


@pytest.mark.parametrize("how", ["merged", "closed", "cancelled", "dropped"])
async def test_it_is_void_once_the_pr_or_the_task_is_over(db_session, monkeypatch, how):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.checks[HEAD] = [check()]
    if how in ("merged", "closed"):
        hub.prs[7].update(state="closed", merged=how == "merged")
    elif how == "cancelled":
        s.row.status, s.row.waiting_on = "cancelled", None
        await s.db.commit()
    else:
        await _call(s, "wait_for", drop_ci=True)
        await s.db.commit()
    await tick(s, hub, 5 * MINUTE)
    assert "pending_cards" not in s.row.delivery and await _questions(s) == []


async def test_no_card_while_the_lead_is_in_a_turn(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None, 5)]
    assert (await _ask(s))["skipped"] == "checks"
    assert await execute.resume(s.db, s.row, s.bob, "标题也改一下")
    await s.db.commit()
    hub.checks[HEAD] = [check()]
    await tick(s, hub, 5 * MINUTE)
    assert await _questions(s) == []
    await _finish_runs(s.db, s.row)
    s.row.waiting_on = s.row.waiting_on["kept"]
    await s.db.commit()
    assert await tick(s, hub, 6 * MINUTE) == 1
    assert len(await _questions(s)) == 1


async def test_a_card_that_cannot_be_sent_is_handed_back_with_the_reason(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    s.row.delivery = {
        **s.row.delivery,
        "history": [h for h in s.row.delivery["history"] if h["stage"] != "accepted"],
    }
    await s.db.commit()
    hub.checks[HEAD] = [check()]
    await tick(s, hub, 5 * MINUTE)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    (note,) = await notes(s, s.row)
    assert "没发成" in note and "验收" in note


async def test_an_unreadable_github_does_not_send_the_registered_card(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.down = True
    await tick(s, hub, 5 * MINUTE)
    assert await _questions(s) == [] and s.row.delivery["pending_cards"]
    hub.down = False
    hub.checks[HEAD] = [check()]
    assert await tick(s, hub, 8 * MINUTE) == 1


# ---- 早到的批准 --------------------------------------------------------------------------------


def _review(
    login: str = "bob-gh",
    state: str = "APPROVED",
    commit: str = HEAD,
    at: datetime | None = None,
    kind: str = "User",
) -> dict[str, Any]:
    return {
        "id": 1,
        "user": {"login": login, "type": kind},
        "state": state,
        "commit_id": commit,
        "submitted_at": (at or utcnow() - 5 * MINUTE).isoformat(),
    }


async def _bob_on_github(s) -> None:
    """他是这个仓库登记的放行人。"""
    s.bob.github_login = "bob-gh"
    s.db.add(RepoGate(repo="acme/shop", kind="internal", approvers=[s.bob.id]))
    # 问的是技术负责人，他也是这件事的代表人。
    s.row.owners = {**(s.row.owners or {}), "tech": {"id": str(s.bob.id), "name": "bob"}}
    await s.db.commit()


async def test_an_approval_already_given_on_github_counts(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review("someone", "COMMENTED"), _review()]
    out = await _ask(s)
    assert out["skipped"] == "approved" and out["code"], out
    (card,) = await _questions(s)
    assert card.assignee_user_id == s.bob.id
    events = agent_tools.WorkTaskEvent
    answered = await s.db.scalar(
        select(events).where(events.work_task_id == card.id, events.kind == "answer")
    )
    assert answered.agent_detail["chosen"] == merge_review.APPROVE["key"]
    assert answered.agent_detail["channel"] == "github"


@pytest.mark.parametrize(
    "reviews",
    [
        [_review(commit=NEW_HEAD)],
        [_review(), _review("alice-gh", "CHANGES_REQUESTED")],
        [_review(), _review(state="DISMISSED")],
        [_review("alice-gh")],
        [_review("nobody")],
        [_review(state="COMMENTED")],
    ],
    ids=["old_commit", "changes_wanted", "dismissed", "not_allowed", "unknown", "comment"],
)
async def test_other_reviews_still_get_a_card(db_session, monkeypatch, reviews):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    s.alice.github_login = "alice-gh"
    await s.db.commit()
    hub.reviews = reviews
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def test_an_early_approval_does_not_answer_what_could_not_be_checked(db_session, monkeypatch):
    """读不到 PR 改了哪些文件，卡上写着「没能核对有没有表结构改动」：批准的人不知道，发卡请他点。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]

    async def unread(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(merge_review, "migrations", unread)
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


def _head_is(monkeypatch, hub: Hub, head: str) -> None:
    """平台现在读到的 PR 提交；之后的改动看起来只是同步了主干。"""
    hub.prs[7]["head"] = {"sha": head}
    base = {"ref": "main", "repo": {"default_branch": "main"}}

    async def read(*_: Any, **__: Any) -> merge_review.PullRequest | None:
        return merge_review.pull_request({**hub.prs[7], "html_url": PR, "title": "x", "base": base})

    async def delta(*_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(ok=True, note="只同步了主干", resolved=[], compare_url="u")

    monkeypatch.setattr(merge_review, "read", read)
    monkeypatch.setattr(merge_review, "delta", delta)


@pytest.mark.parametrize("pushed", [False, True])
async def test_an_early_approval_is_only_good_for_the_commit_he_approved(
    db_session, monkeypatch, pushed
):
    """按早到的批准办过、没合成，再问一次：还是那个提交的不用他再点；又推了新提交的，哪怕只同步了
    主干也发卡，他没在卡上点过。平台合并时才发现有新提交的也停下。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    _head_is(monkeypatch, hub, HEAD)
    assert (await _ask(s))["skipped"] == "approved"
    (first,) = await _questions(s)
    agreed = first.waiting_on["steps"][0]["card"]
    assert await merge_review.check_head(agreed) is None
    first.status, first.waiting_on, first.summary = "done", None, "合并没成功：网络断了"
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    if pushed:
        _head_is(monkeypatch, hub, NEXT)
        assert "他批准之后有新提交" in str(await merge_review.check_head(agreed))
    out = await _ask(s)
    assert bool(out.get("skipped")) is not pushed, out
    *_, last = await _questions(s)
    assert (last.ask is not None and "exact" not in last.ask["merge"]) is pushed


async def _failed_once(s, hub: Hub, monkeypatch) -> WorkTask:
    """按早到的批准办过一次、没合成。"""
    await _bob_on_github(s)
    hub.reviews = [_review()]
    _head_is(monkeypatch, hub, HEAD)
    assert (await _ask(s))["skipped"] == "approved"
    return await _not_merged(s)


async def _not_merged(s) -> WorkTask:
    *_, question = await _questions(s)
    question.status, question.waiting_on, question.summary = "done", None, "合并没成功：检查没过"
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    return question


@pytest.mark.parametrize("then", ["DISMISSED", "CHANGES_REQUESTED", "COMMENTED", "off", "retarget"])
async def test_an_early_approval_taken_back_is_not_used_again(db_session, monkeypatch, then):
    """他只在 GitHub 上批准过，第一次没合成。之后他撤回批准、要求修改、又留了话，或那件被取消、改了
    目标分支：同一个提交再问也发卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    first = await _failed_once(s, hub, monkeypatch)
    if then == "off":
        first.status = "cancelled"
        await s.db.commit()
    elif then == "retarget":
        found = await merge_review.read(PR)

        async def read(*_: Any, **__: Any) -> merge_review.PullRequest:
            return replace(found, base="release")

        monkeypatch.setattr(merge_review, "read", read)
    else:
        hub.reviews.append(_review(state=then, at=utcnow()))
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def test_an_early_approval_is_not_tried_forever(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _failed_once(s, hub, monkeypatch)
    for _ in range(carry.CARRY_MAX):
        assert (await _ask(s))["skipped"] == "approved"
        await _not_merged(s)
    assert "skipped" not in await _ask(s)


async def test_an_early_approval_is_not_passed_on_to_the_employees(db_session, monkeypatch):
    """没合成的要重新问、由平台核对批准还算不算：不写成「他在合并卡上同意过」让员工自己去合。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _failed_once(s, hub, monkeypatch)
    assert await ship.cleared(s.db, s.row, s.bob) == []
    assert await merge_review.approval(s.db, s.row, str(s.bob.id), PR) is None


@pytest.mark.parametrize(
    ("login", "state"),
    [
        ("bob-gh", "APPROVED"),
        ("bob-gh", "DISMISSED"),
        ("bob-gh", "CHANGES_REQUESTED"),
        ("carol-gh", "CHANGES_REQUESTED"),
    ],
)
async def test_the_platform_looks_again_before_it_merges(db_session, monkeypatch, login, state):
    """平台等着合并（例如整件事暂停过）时他在 GitHub 上收回了，或别的评审人要求修改：不合并。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    _head_is(monkeypatch, hub, HEAD)
    assert (await _ask(s))["skipped"] == "approved"
    (question,) = await _questions(s)
    hub.reviews.append(_review(login, state, at=utcnow()))

    @asynccontextmanager
    async def factory():
        yield s.db

    async def merged(*_: Any) -> ship_steps.Done:
        return ship_steps.Done("合并了")

    async def look(*_: Any) -> ship_steps.Done:
        return ship_steps.Done()

    monkeypatch.setattr(ship, "_mcp_merge", merged)
    monkeypatch.setattr(ship_steps, "look", look)
    waiting = question.waiting_on
    job = SimpleNamespace(
        factory=factory,
        card=waiting["steps"][0]["card"],
        memo={},
        waiting=waiting,
        at=utcnow(),
        user_id=s.bob.id,
        who="bob",
        gh=SimpleNamespace(armed=False),
        cfg=SimpleNamespace(tool=lambda _: "merge"),
    )
    out = await ship._merge(job)
    assert isinstance(out, ship_steps.Done) is (state == "APPROVED")
    if state != "APPROVED":
        said = "bob在 GitHub 上" if login == "bob-gh" else "carol-gh 在 GitHub 上要求修改"
        assert said in out.line
        assert "发卡请他重新点" in ship._after_failure(waiting, waiting["steps"][0], out.detail)


@pytest.mark.parametrize("what", ["money", "tables", "unchecked"])
@pytest.mark.parametrize("sent_first", [False, True])
async def test_money_and_schema_changes_are_only_approved_on_the_card(
    db_session, monkeypatch, what, sent_first
):
    """涉及钱、有表结构改动（或没能核对）只写在卡上：在 GitHub 上批准的，发卡之前之后都不算。
    之后才批准的以为批过了，私聊告诉他要点卡，只说一次。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    files = {"tables": ["migrations/0001_x.py"], "unchecked": None}.get(what, [])

    async def changed(*_: Any, **__: Any) -> list[str] | None:
        return files

    monkeypatch.setattr(merge_review, "migrations", changed)
    more = {"touches_money": True, "money_note": "改了预约报价"} if what == "money" else {}
    if not sent_first:
        hub.reviews = [_review()]
        await _approval_event(s)
    out = await _ask(s, **more)
    assert out.get("code") and "skipped" not in out, out
    if sent_first:
        await _approval_event(s)
        await _approval_event(s)
    await tick(s, hub)
    (card,) = await _questions(s)
    assert card.ask is not None and card.status != "done"
    told = await s.db.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{card.id}:click:%"))
    )
    assert ["要在卡上点，没算数" in str(item.payload["card"]) for item in told] == (
        [True] if sent_first else []
    )


async def test_waiting_for_another_card_does_not_reread_github_every_time(db_session, monkeypatch):
    """同一个 PR 正由平台合并：过一会儿再看，不因为读过的事件每次巡检都去读一遍 GitHub。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    hub.checks[HEAD] = [check()]
    await ci(s, "success", run=5)

    async def busy(*_: Any, **__: Any) -> str:
        return "平台正在合并"

    monkeypatch.setattr(merge_ready.ship, "busy", busy)
    await tick(s, hub, 5 * MINUTE)
    asked = len(hub.asked)
    for seconds in range(5, 30, 5):
        await tick(s, hub, 5 * MINUTE + timedelta(seconds=seconds))
    assert len(hub.asked) == asked and s.row.delivery["pending_cards"]


async def _approval_event(s) -> None:
    review = {
        "state": "approved",
        "commit_id": HEAD,
        "user": {"login": "bob-gh"},
        "submitted_at": utcnow().isoformat(),
    }
    await _event(
        s.db,
        "pull_request_review",
        {"action": "submitted", "review": review, "pull_request": {"number": 7, "html_url": PR}},
    )


async def _approved_in_events(s) -> None:
    pr = {"number": 7, "head": {"sha": HEAD}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})
    review = {"state": "approved", "commit_id": HEAD, "user": {"login": "bob-gh"}}
    await _event(
        s.db,
        "pull_request_review",
        {"action": "submitted", "review": review, "pull_request": {"number": 7, "html_url": PR}},
    )


async def test_an_earlier_approval_is_known_from_events_without_a_token(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.cfg = github_hooks.Config()
    await _bob_on_github(s)
    await _approved_in_events(s)
    out = await _ask(s)
    assert out["skipped"] == "approved", out


@pytest.mark.parametrize("why", ["acting", "untimed", "robot", "cannot_merge", "unregistered"])
async def test_an_approval_that_may_not_be_his_or_cannot_be_used_gets_a_card(
    db_session, monkeypatch, why
):
    """批准那一刻有员工正以他的身份在跑（多半是评审员用他的令牌点的），或没法核对的：请他自己点。
    仓库没登记放行人的，谁批准的都不算。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review(kind="Bot" if why == "robot" else "User")]
    if why == "acting":
        now = utcnow()
        (turn, *_) = await s.db.scalars(select(Task))
        turn.user_id, turn.status = s.bob.id, "succeeded"
        turn.started_at, turn.finished_at = now - 9 * MINUTE, now - MINUTE
        await s.db.commit()
    elif why == "untimed":
        hub.reviews[0].pop("submitted_at")
    elif why == "unregistered":
        await s.db.delete(await s.db.get(RepoGate, "acme/shop"))
        await s.db.commit()
    elif why == "cannot_merge":

        async def no(*_: Any) -> bool:
            return False

        monkeypatch.setattr(github_person, "has_token", no)
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def _asks_two_and_he_says(s, option: str, text: str = "") -> WorkTask:
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    s.row.delivery = {
        **s.row.delivery,
        "history": [*s.row.delivery["history"], {"stage": "accepted"}],
    }
    await s.db.commit()
    second = {
        "pr_url": PR8,
        "report_url": "https://files.example.com/8",
        "report_commit": NEW_HEAD,
        "touches_money": False,
    }
    out = await _ask(s, more=[second])
    assert out.get("code") and "skipped" not in out, out
    (card,) = await _questions(s)
    await service.answer(s.db, card, s.bob, ask_id=card.ask["id"], option=option, text=text)
    await s.db.commit()
    return card


@pytest.mark.parametrize("approved", ["before", "after"])
async def test_his_later_word_on_the_card_outweighs_an_older_approval(
    db_session, monkeypatch, approved
):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await _bob_on_github(s)
    if approved == "before":
        hub.reviews = [_review()]
    await _asks_two_and_he_says(s, "other", "7 先不合，等周一")
    if approved == "after":
        hub.reviews = [_review(at=utcnow() + timedelta(seconds=5))]
    out = await _ask(s)
    assert (out.get("skipped") == "approved") is (approved == "after"), out


async def test_an_approval_is_not_reused_after_he_refused_it_later(db_session, monkeypatch):
    """点过同意、后来在发布服务那边拒绝了：不拿 GitHub 上的批准绕过去。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await _bob_on_github(s)
    card = await _asks_two_and_he_says(s, merge_review.APPROVE["key"])
    card.status, card.waiting_on = "done", None
    service.add_event(
        s.db,
        card,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text="他拒绝了",
        detail={"confirm": "refused"},
    )
    await s.db.commit()
    hub.reviews = [_review(at=utcnow() + timedelta(seconds=5))]
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def test_the_card_sent_later_also_honours_an_approval(db_session, monkeypatch):
    """登记等检查的这段时间里他在 GitHub 上批准了：变绿后不再发卡，直接按同意办。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    hub.checks[HEAD] = [check()]
    await tick(s, hub, 5 * MINUTE)
    (card,) = await _questions(s)
    assert card.assignee_user_id == s.bob.id and card.status != "todo"


async def _said(s, body: str, login: str = "bob-gh", at: datetime | None = None) -> None:
    comment = {
        "id": 31,
        "body": body,
        "user": {"login": login, "type": "User"},
        "created_at": (at or utcnow()).isoformat(),
        "html_url": f"{PR}#issuecomment-31",
    }
    issue = {"number": 7, "html_url": PR, "pull_request": {"html_url": PR}}
    await _event(s.db, "issue_comment", {"action": "created", "issue": issue, "comment": comment})


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("token", [True, False])
async def test_his_later_words_on_the_pr_outweigh_the_approval(
    db_session, monkeypatch, token, told
):
    """他批准之后又说「先别合」：不管这句话交给员工了没有，都不能照批准直接合并，发卡请他点。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await maker(s)
    await _bob_on_github(s)
    if token:
        hub.reviews = [_review()]
    else:
        hub.cfg = github_hooks.Config()
        await _approved_in_events(s)
    await _said(s, "先别合，等财务确认了再说", at=utcnow() + timedelta(seconds=5))
    hub.comments[7] = [
        {"user": {"login": "bob-gh"}, "created_at": utcnow().isoformat(), "body": "先别合"}
    ]
    await tick(s, hub, 2 * MINUTE if told else timedelta(0))
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


@pytest.mark.parametrize("token", [True, False])
async def test_a_merge_command_after_the_approval_is_not_another_opinion(
    db_session, monkeypatch, token
):
    """他批准之后又评论了合并口令：两次说的都是同意，不再发卡问他。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await maker(s)
    await _bob_on_github(s)
    if token:
        hub.reviews = [_review()]
    else:
        hub.cfg = github_hooks.Config()
        await _approved_in_events(s)
    await _said(s, " /Merge\n", at=utcnow() + timedelta(seconds=5))
    hub.comments[7] = [
        {"user": {"login": "bob-gh"}, "created_at": utcnow().isoformat(), "body": "/merge"}
    ]
    out = await _ask(s)
    assert out.get("skipped") == "approved", out


@pytest.mark.parametrize("why", ["review", "others_unread", "unreadable"])
async def test_what_was_said_after_the_approval_is_looked_at(db_session, monkeypatch, why):
    """批准之后他又写了评审意见、别人的话还没人看过、评论读不到：都不当他点过。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await maker(s)
    await _bob_on_github(s)
    s.alice.github_login = "alice-gh"
    await s.db.commit()
    hub.reviews = [_review()]
    if why == "review":
        hub.reviews.append(_review(state="COMMENTED", at=utcnow()))
    elif why == "others_unread":
        await _said(s, "先别合", "alice-gh")
        await tick(s, hub, timedelta(0))
    else:
        hub.comments = {}
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


@pytest.mark.parametrize("before", ["CHANGES_REQUESTED", "COMMENTED"])
async def test_an_approval_after_his_own_review_counts(db_session, monkeypatch, before):
    """他先要求修改（或只写了意见），改完又批准：以他最后的表态为准，不再问他。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review(state=before, commit=NEW_HEAD, at=utcnow() - 60 * MINUTE), _review()]
    hub.comments[7] = [
        {"user": {"login": "someone"}, "created_at": utcnow().isoformat(), "body": "好了吗"}
    ]
    out = await _ask(s)
    assert out.get("skipped") == "approved", out


@pytest.mark.parametrize("last", ["COMMENTED", "APPROVED"])
async def test_someone_else_still_wanting_changes_gets_a_card(db_session, monkeypatch, last):
    """别人要求修改、还没松口的，后来只写了意见也一样：照常发卡；他自己又批准了就不拦。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [
        _review("someone", "CHANGES_REQUESTED", at=utcnow() - 60 * MINUTE),
        _review("someone", last, at=utcnow() - 30 * MINUTE),
        _review(),
    ]
    out = await _ask(s)
    assert (out.get("skipped") == "approved") is (last == "APPROVED"), out


async def test_one_of_two_prs_being_merged_does_not_drop_the_other(db_session, monkeypatch):
    """两个 PR 一起等着发卡，其中一个他在先前的卡上点了同意、平台正在合并：登记留着，另一个的检查
    过了照样发卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await maker(s)
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    accepted = [*s.row.delivery["history"], {"stage": "accepted"}]
    s.row.delivery = {**s.row.delivery, "history": accepted}
    await s.db.commit()
    assert (await _ask(s)).get("code")
    (first,) = await _questions(s)
    hub.checks[NEW_HEAD] = [check("unit", None, 5)]
    second = {
        "pr_url": PR8,
        "report_url": "https://files.example.com/8",
        "report_commit": NEW_HEAD,
        "touches_money": False,
    }
    assert (await _ask(s, more=[second]))["skipped"] == "checks"
    await _finish_runs(s.db, s.row)
    steps = [{"do": "merge", "card": {"pr_url": PR}}]
    first.ask, first.status = None, "waiting"
    first.waiting_on = {"kind": "ship", "state": "queued", "prs": [PR], "steps": steps}
    await s.db.commit()
    hub.checks[NEW_HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5, number=8, head=NEW_HEAD)
    await tick(s, hub, 3 * MINUTE)
    assert s.row.delivery["pending_cards"] and len(await _questions(s)) == 1
    # 合完了：剩下的那个照当时的参数发卡。
    first.status, first.waiting_on, first.summary = "done", None, "合并了"
    hub.prs[7].update(state="closed", merged=True)
    await s.db.commit()
    await tick(s, hub, 6 * MINUTE)
    assert "pending_cards" not in s.row.delivery
    assert len(await _questions(s)) == 2, await notes(s, s.row)


# ---- 批准之后又变了的 ---------------------------------------------------------------------------


async def _a_turn(s, user: User, trigger: str, status: str) -> Task:
    """这件事里的一轮，以 `user` 的身份做。"""
    turn = Task(kind="chat", bot_id=s.lead.id, user_id=user.id, status=status, payload={})
    turn.session_key, turn.started_at = f"work:{s.row.code}", utcnow() - MINUTE
    s.db.add(turn)
    await s.db.flush()
    run = WorkTaskRun(work_task_id=s.row.id, bot_id=s.lead.id, chat_task_id=turn.id)
    run.session_key, run.trigger = turn.session_key, trigger
    s.db.add(run)
    return turn


async def _he_speaks(s, where: str, user: User) -> None:
    """他在这件事里说「先别合」：任务页上写的，任务群里说、由平台转进来的，直接找员工说的。"""
    said = "先别合这个 PR，等财务确认"
    if where == "page":
        await service.comment(s.db, s.row, user, said)
    elif where == "group":
        name = service.name_of(user)
        service.add_event(
            s.db,
            s.row,
            kind="comment",
            actor_type="bot",
            actor_id=str(s.lead.id),
            human_text="补充",
            detail={"note": f"{name}：{said}"},
        )
    else:
        await _a_turn(s, user, "followup", "succeeded")
    await s.db.commit()


@pytest.mark.parametrize("where", ["page", "group", "chat"])
@pytest.mark.parametrize("who", ["bob", "alice"])
async def test_his_later_words_in_the_task_outweigh_the_approval(
    db_session, monkeypatch, where, who
):
    """他在 GitHub 上批准之后，又在这件事里说了话：不照批准合并，发卡请他点。别人说的不影响。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    await _he_speaks(s, where, getattr(s, who))
    out = await _ask(s)
    assert (out.get("skipped") == "approved") is (who == "alice"), out


async def _waits_with_an_earlier_yes(db_session, monkeypatch, option: str = "merge_ok"):
    """可以沿用他之前的同意、在等检查的那张：还没问，检查在跑。"""
    case = await _case(db_session, monkeypatch, [SAND])
    case.bob.github_login = "bob-gh"
    await db_session.commit()
    await _conflicted(case, monkeypatch, option)
    await _fake_github(monkeypatch, SYNCED)
    hub = _hub(monkeypatch, repo="o/r")
    hub.prs[7]["head"] = {"sha": NEXT}
    hub.checks[NEXT] = [check("unit", None, 5)]
    hub.comments[7] = []
    s = SimpleNamespace(db=case.db, row=case.row, bob=case.bob, lead=case.lead, cipher=CIPHER)
    return case, s, hub


async def _held_there(case) -> None:
    out, _ = await _again(case, MERGE_CARD)
    assert out["skipped"] == "checks", out
    await _finish_runs(case.db, case.row)


async def _turns_green(case, s, hub: Hub) -> WorkTask:
    hub.checks[NEXT] = [check("unit", "success", 6)]
    done = _run(6, "tests", "completed", "success", NEXT)
    done["repository"] = {"full_name": "o/r"}
    await _event(case.db, "workflow_run", done)
    await tick(s, hub, 5 * MINUTE)
    await case.tick()
    return (await _questions(s))[-1]


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("option", ["merge_ok", "ship_ok"])
async def test_words_said_while_waiting_for_the_checks_ask_for_a_new_click(
    db_session, monkeypatch, option, before
):
    """等检查的时候有人在这件事里说「先别合」（或在提它的那一轮跑着时说的，它还没看到）：变绿后发卡
    请他点，不自己接着合。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch, option)
    if before:
        await _a_turn(s, case.bob, "dispatch", "running")
        await case.db.commit()
    else:
        await _held_there(case)
    await service.comment(case.db, case.row, case.bob, "先别合这个 PR，等财务确认")
    await case.db.commit()
    if before:
        await _held_there(case)
    last = await _turns_green(case, s, hub)
    assert last.status == "todo" and last.ask["merge"]
    assert not case.github.pr.get("merged")


SPOKEN = {
    # 怎么说的、谁说的、说了什么
    "comment": ("comment", {}, "先别合，等财务确认"),
    "colleague": ("comment", {"login": "someone", "association": "MEMBER"}, "先别合"),
    "opinion": ("commented", {}, "先别合"),
    "changes": ("changes_requested", {}, "先别合"),
    "outsider": ("comment", {"login": "passer-by", "association": "NONE"}, "先别合"),
    "robot": ("comment", {"login": "ci[bot]", "type": "Bot"}, "覆盖率 90%"),
    "command": ("comment", {}, "/merge"),
}


@pytest.mark.parametrize("option", ["merge_ok", "ship_ok"])
@pytest.mark.parametrize(
    "what,seen",
    [
        ("comment", "both"),
        ("comment", "event"),
        ("comment", "read"),
        ("comment", "handed"),
        ("colleague", "both"),
        ("opinion", "event"),
        ("opinion", "read"),
        ("changes", "both"),
        ("changes", "handed"),
        ("outsider", "both"),
        ("robot", "both"),
        ("command", "both"),
        ("nobody", ""),
        ("unreadable", ""),
    ],
)
async def test_words_on_the_pr_while_waiting_for_the_checks(
    db_session, monkeypatch, option, what, seen
):
    """等检查的时候有人在 PR 上说话、要求修改：交没交给员工，变绿后都发卡请他点。机器人、外人说的
    和合并口令不算，照样沿用。"""
    case, s, hub = await _waits_with_an_earlier_yes(db_session, monkeypatch, option)
    await _held_there(case)
    if what == "unreadable":
        hub.comments = {}
    elif what != "nobody":
        kind, who, body = SPOKEN[what]
        user = {"login": who.get("login", "bob-gh"), "type": who.get("type", "User")}
        said = {"id": 31, "body": body, "user": user, "html_url": MERGE_URL}
        said["author_association"] = who.get("association", "MEMBER")
        at, pr = utcnow().isoformat(), {"number": 7, "html_url": MERGE_URL}
        repo = {"repository": {"full_name": "o/r"}}
        if kind == "comment":
            said |= {"created_at": at}
            more = {"action": "created", "comment": said}
            more["issue"] = {**pr, "pull_request": {"html_url": MERGE_URL}}
            event = "issue_comment"
            hub.comments[7] = [] if seen == "event" else [said]
        else:
            said |= {"submitted_at": at, "state": kind, "commit_id": NEXT}
            more = {"action": "submitted", "review": said, "pull_request": pr}
            event = "pull_request_review"
            hub.reviews = [] if seen == "event" else [{**said, "state": kind.upper()}]
        if seen != "read":
            await _event(case.db, event, {**more, **repo})
    if seen == "handed":
        await tick(s, hub, 2 * MINUTE)
        (turn,) = await _turns(case.db, case.row)
        assert "先别合" in turn.payload["work_note"]
        await _opens(s, turn, speaker=case.bob)
        turn.status = "running"
        await case.db.commit()
        await _ends(s, turn, "好的，先不合。")
        turn.status = "succeeded"
        await case.db.commit()
        await _finish_runs(case.db, case.row)
    last = await _turns_green(case, s, hub)
    if what in ("outsider", "robot", "command", "nobody"):
        assert case.github.pr.get("merged"), last.ask
        return
    assert last.status == "todo" and last.ask["merge"]
    assert not case.github.pr.get("merged")


async def test_a_turn_is_told_a_card_goes_out_by_itself(db_session, monkeypatch):
    """登记着变绿后自动发卡时叫它起来的一轮：说明里写着这件事，和怎么撤回。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    assert await execute.resume(s.db, s.row, s.bob, "先别合")
    await s.db.commit()
    (turn,) = await _turns(s.db, s.row)
    told = await _opens(s, turn, speaker=s.bob)
    assert "自动发合并卡" in told and "drop_ci=true" in told
    assert hub.http is not None


async def test_an_approval_does_not_bring_back_a_cancelled_merge(db_session, monkeypatch):
    """他在卡上点了同意，又在 GitHub 上批准，随后那件合并被取消：再问要发卡，取消前的批准不顶用。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    _head_is(monkeypatch, hub, HEAD)
    assert "skipped" not in await _ask(s)
    (card,) = await _questions(s)
    await service.answer(s.db, card, s.bob, ask_id=card.ask["id"], option="merge_ok", text="")
    await s.db.commit()
    hub.reviews = [_review(at=utcnow() + timedelta(seconds=5))]
    await service.cancel(s.db, card, s.bob, "先不合了")
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def test_approving_the_code_is_not_accepting_the_work(db_session, monkeypatch):
    """放行人就是需求负责人、还没有人验收过：他在 GitHub 上批准的只是代码，发卡请他看过效果再点。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    s.row.owners = {**s.row.owners, "requirement": {"id": str(s.bob.id), "name": "bob"}}
    history = [h for h in s.row.delivery["history"] if h["stage"] != "accepted"]
    s.row.delivery = {**s.row.delivery, "history": history}
    await s.db.commit()
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out


async def test_the_record_says_he_approved_on_github(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review()]
    assert (await _ask(s))["skipped"] == "approved"
    events = agent_tools.WorkTaskEvent
    lines = await s.db.scalars(select(events.human_text).where(events.kind == "stage"))
    said = "\n".join(lines)
    assert f"在 GitHub 上批准了 PR（提交 {HEAD[:7]}）" in said and "在卡上点了同意" not in said


@pytest.mark.parametrize("token", [True, False])
@pytest.mark.parametrize("when", ["before", "after"])
async def test_an_approval_is_for_the_branch_it_was_given_for(db_session, monkeypatch, token, when):
    """他批准之后、第一次问之前，这个 PR 改了目标分支：批准的是合进原来那个，发卡。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    pr = {"number": 7, "html_url": PR, "head": {"sha": HEAD}, "base": {"ref": "main"}}
    moved = {"action": "edited", "changes": {"base": {"ref": {"from": "feature"}}}}
    if token:
        at = utcnow() - (60 * MINUTE if when == "before" else MINUTE)
        hub.reviews = [_review()]
        hub.events = [
            {"event": "labeled", "created_at": utcnow().isoformat()},
            {"event": "base_ref_changed", "created_at": at.isoformat()},
        ]
    else:
        hub.cfg = github_hooks.Config()
        if when == "before":
            await _event(s.db, "pull_request", {**moved, "pull_request": pr})
        await _approved_in_events(s)
        if when == "after":
            await _event(s.db, "pull_request", {**moved, "pull_request": pr})
    out = await _ask(s)
    assert (out.get("skipped") == "approved") is (when == "before"), out


@pytest.mark.parametrize("behind", [False, True])
async def test_an_approval_made_while_an_employee_is_at_work_gets_a_card(
    db_session, monkeypatch, behind
):
    """员工可能配着他的令牌、以别人的身份在跑：那一刻这件事里有一轮在跑，就分不清是不是他本人点的。
    `behind`：那一轮说完了，后台任务还在跑，也一样。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _bob_on_github(s)
    hub.reviews = [_review(at=utcnow())]
    turn = await _a_turn(s, s.alice, "subtask", "succeeded" if behind else "running")
    if behind:
        turn.finished_at = utcnow() - MINUTE / 2
        s.db.add(
            BackgroundRun(
                bot_id=s.lead.id,
                session_key=turn.session_key,
                relay_session_id=uuid.uuid4(),
                origin_task_id=turn.id,
                owner_platform_user_id="ou_alice",
                owner_user_id=s.alice.id,
                platform="feishu",
                chat_id="",
                chat_type="single",
                deadline=utcnow() + timedelta(hours=1),
                created_at=utcnow() - MINUTE / 2,
            )
        )
    await s.db.commit()
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out
