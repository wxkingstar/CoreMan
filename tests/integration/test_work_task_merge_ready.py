"""发合并卡之前先看检查和冲突：没过的先叫员工修，都过了平台自动发；已经在 GitHub 上批准的不再问。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import agent_tools, github_hooks, merge_ready, merge_review, waits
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
    _lead,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)


def _hub(monkeypatch: pytest.MonkeyPatch, *numbers: int, **more: str) -> Hub:
    hub = Hub(monkeypatch, *numbers, **more)

    @asynccontextmanager
    async def connect():
        yield hub.http

    monkeypatch.setattr(merge_ready, "connect", connect)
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
    assert s.row.waiting_on["codes"] == [card.code] and not waits.cis(s.row.waiting_on)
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
    second = {"pr_url": PR8, "report_url": "https://files.example.com/8", "report_commit": NEW_HEAD}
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
    from coreman.core.work_tasks import execute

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


def _review(login: str = "bob-gh", state: str = "APPROVED", commit: str = HEAD) -> dict[str, Any]:
    return {"id": 1, "user": {"login": login, "type": "User"}, "state": state, "commit_id": commit}


async def _bob_on_github(s) -> None:
    s.bob.github_login = "bob-gh"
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


async def test_an_earlier_approval_is_known_from_events_without_a_token(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.cfg = github_hooks.Config()
    await _bob_on_github(s)
    pr = {"number": 7, "head": {"sha": HEAD}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})
    review = {"state": "approved", "commit_id": HEAD, "user": {"login": "bob-gh"}}
    await _event(
        s.db,
        "pull_request_review",
        {"action": "submitted", "review": review, "pull_request": {"number": 7, "html_url": PR}},
    )
    out = await _ask(s)
    assert out["skipped"] == "approved", out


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
