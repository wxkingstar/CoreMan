"""平台合并、发布时一直等不到结果的：等着的不往下做、不重复做，等够了交回，该找的人找得到。"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, merge_review, ship
from tests.fakes.github import MERGED
from tests.integration.test_work_task_delivery import PR, REPORT
from tests.integration.test_work_task_retest import STEP, _close, _retests, _staff, _submit, _work
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import (
    SAND,
    Case,
    _case,
    _config,
    _gateway_case,
    _push,
    _stages,
)
from tests.integration.test_work_task_ship_scope import LIVE, _on_main, _other, _shipping

OPEN = merge_review.PullRequest("t", "a" * 40, "open", False, base="main")
LOST = "The self-hosted runner lost communication with the server."


# ---- 发布服务接下合并，PR 还没合上 ----


def _pull(monkeypatch: pytest.MonkeyPatch) -> dict[str, merge_review.PullRequest]:
    """PR 现在什么样由用例定：发布服务说接下了也不会自己变成已合并。"""
    now = {"pr": OPEN}

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        return now["pr"]

    monkeypatch.setattr(merge_review, "read", read)
    return now


def _called(case: Case) -> list[str]:
    return [call["name"] for call in case.gateway.calls]


async def test_release_waits_until_the_queued_merge_lands(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并在排队：等 PR 真的合上再发布，不发一个不含这次改动的版本，也不重复提交合并。"""
    case = await _gateway_case(db_session, monkeypatch)
    now = _pull(monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert "合并请求已提交，等 GitHub 合并" in question.waiting_on["human_text"]
    for _ in range(3):
        await case.tick(60)
        assert question.status == "waiting" and _called(case) == ["pr_merge"]
    assert "merged" not in _stages(case.row)

    now["pr"] = replace(OPEN, state="closed", merged=True, merge_commit=MERGED)
    await case.tick(60)
    assert _called(case) == ["pr_merge", "deploy"]
    assert case.row.delivery["merges"]["o/r"]["sha"] == MERGED


@pytest.mark.parametrize(
    ("after", "said"),
    [("still open", "合并请求提交了好一会儿，PR 还没合并"), ("closed", "PR 已经关掉了，没有合并")],
    ids=["still-open", "closed"],
)
async def test_queued_merge_that_never_lands_is_handed_back(
    db_session, monkeypatch: pytest.MonkeyPatch, after: str, said: str
):
    case = await _gateway_case(db_session, monkeypatch)
    now = _pull(monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    await case.tick(9 * 60)
    assert question.status == "waiting"
    if after == "closed":
        now["pr"] = replace(OPEN, state="closed")
    await case.tick(60)
    assert question.status == "done" and said in question.summary and said in await case.note()
    assert _called(case) == ["pr_merge"] and "merged" not in _stages(case.row)


async def test_closed_pr_is_not_sent_to_the_gateway(db_session, monkeypatch: pytest.MonkeyPatch):
    """点同意之后 PR 被关掉了：不去调合并，直接说没有合并。"""
    case = await _gateway_case(db_session, monkeypatch)
    now = _pull(monkeypatch)
    question = await case.approve(MERGE_CARD, "ship_ok")
    now["pr"] = replace(OPEN, state="closed")
    await case.tick()
    assert question.status == "done" and "PR 已经关掉了，没有合并" in question.summary
    assert case.gateway.calls == []


# ---- 发布一直没成，重发到头 ----


async def _released(db_session, monkeypatch: pytest.MonkeyPatch) -> tuple[Case, WorkTask]:
    """合并、构建都好了，第一次发布（42）已经触发。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _config(monkeypatch, ship.Config(retry_on=("waiting for approval",)))
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    return case, question


async def test_release_nobody_confirms_is_handed_back_after_a_day(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一直没人确认：一天内隔一会儿发一次，满一天还不成就交回，不再触发正式发布。"""
    case, question = await _released(db_session, monkeypatch)
    for run, wait in ((42, 10), (43, 12 * 3600)):
        case.github.fail(run, "Gate", "waiting for approval by the owner")
        await case.tick(wait)
        assert "分钟后再发一次" in question.waiting_on["human_text"]
        await case.tick(600)
        assert len(case.github.runs) == run - 40
    case.github.fail(44, "Gate", "waiting for approval by the owner")
    await case.tick(12 * 3600)
    assert question.status == "done"
    note = await case.note()
    assert "waiting for approval by the owner" in note and "一天内重发了 2 次都没成" in note
    await case.tick(3600)
    assert len(case.github.sent("/dispatches")) == 3
    assert "released" not in _stages(case.row)


async def test_machine_that_keeps_dropping_is_retried_three_times(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """构建机连着掉线：1、5、15 分钟后各重发一次，再掉就交回，不一直发。"""
    case, question = await _released(db_session, monkeypatch)
    for run, minutes in ((42, 1), (43, 5), (44, 15)):
        case.github.fail(run, "Deploy", LOST)
        await case.tick(10)
        assert f"构建机掉线，sand 的发布 {minutes} 分钟后重发" in question.waiting_on["human_text"]
        await case.tick(minutes * 60)
        assert len(case.github.runs) == run - 40
    case.github.fail(45, "Deploy", LOST)
    await case.tick(10)
    assert question.status == "done" and "sand 发布没成功" in question.summary
    assert "lost communication" in await case.note()
    await case.tick(3600)
    assert len(case.github.sent("/dispatches")) == 4


# ---- 别的任务同意的是别的 ----


WEB_LIVE = {"release": {"repo_url": "https://github.com/o/web", "env": "sand", "last": True}}


@pytest.mark.parametrize(
    "agreed",
    [
        {"chosen": "ship_ok", "merge": {"pr_url": "https://github.com/o/web/pull/3", **WEB_LIVE}},
        {"chosen": "release_ok", **WEB_LIVE},
        {"chosen": "ship_ok", "merge": {"pr_url": "https://github.com/o/r/pull/9", **LIVE}},
    ],
    ids=["other-repo-merged-and-shipped", "other-repo-shipped", "other-pr-of-this-repo"],
)
async def test_approval_for_something_else_does_not_cover_this_pr(
    db_session, monkeypatch: pytest.MonkeyPatch, agreed: dict[str, Any]
):
    """那件任务里 #5 只同意了合并，同意上线的是别的仓库、别的 PR：不算到 #5 头上，停下不发。"""
    case = await _shipping(db_session, monkeypatch)
    other = await _other(case, card=LIVE, option="merge_ok")
    asked = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == other.id))
    db_session.add(
        WorkTaskEvent(
            work_task_id=asked.id,
            kind="answer",
            actor_type="human",
            actor_id=str(case.bob.id),
            agent_detail=agreed,
        )
    )
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "r#5（T-X5 只同意了合并，没同意上线）" in await case.note()


async def test_merge_agreed_for_another_pr_is_not_counted_as_this_one(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """那件任务里同意合并的是同一个仓库的别的 PR：结果不能写成 #5 已经同意了合并。"""
    case = await _shipping(db_session, monkeypatch)
    card = {"pr_url": "https://github.com/o/r/pull/9", **LIVE}
    other = await _other(case)
    asked = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == other.id))
    db_session.add(
        WorkTaskEvent(
            work_task_id=asked.id,
            kind="answer",
            actor_type="human",
            actor_id=str(case.bob.id),
            agent_detail={"chosen": "merge_ok", "merge": card},
        )
    )
    await db_session.commit()
    question = await case.approve(MERGE_CARD, "ship_ok")
    _on_main(case, 5, 7)
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert "r#5（T-X5 还没有放行人同意它上线）" in await case.note()


# ---- 不在群里的事，停下了告诉放行人 ----


@pytest.mark.parametrize("where", ["no-group", "not-in-the-group"])
async def test_approver_outside_the_group_is_told_in_private(
    db_session, monkeypatch: pytest.MonkeyPatch, where: str
):
    """网页、私聊里建的事没有群，或他不在那个群里：复测没过停下了，私聊告诉放行人，只说一次。"""
    case = await _case(db_session, monkeypatch, [STEP])
    case.row.chat_id = None if where == "no-group" else "oc_elsewhere"
    await _work(case, await _staff(case, "e0"), "改退货页面", PR)
    await _work(case, await _staff(case, "e1"), "评审退货页面", REPORT)
    case.github.pushes = [_push()]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    [child] = await _retests(case, question)
    assert (await _submit(case, child, False, "金额列是空的"))["ok"]
    await _close(case, child)
    for _ in range(2):
        await case.tick(10)
        assert question.status == "done" and case.github.sent("/dispatches") == []
        [told] = await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like("%:ship-wait:%"))
        )
        assert told.target == {"user_id": "ou_bob"} and told.bot_id == case.lead.id
        shown = str(told.payload["card"])
        assert question.code in shown and "复测没通过" in shown and "金额列是空的" in shown


# ---- 合并前后的冲突检查 ----


async def test_conflict_check_stops_when_github_never_answers(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """主干有新提交后看在跟的 PR 有没有冲突：GitHub 一直算不出来的，十分钟后不再问。"""
    case = await _case(db_session, monkeypatch, [])
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json={"state": "open", "mergeable": None})

    start = utcnow()
    check = {"since": start.isoformat(), "base": MERGED}
    case.row.delivery = {**case.row.delivery, "mergeable_check": check}
    await db_session.commit()
    cfg = github_hooks.Config(token="t0ken")
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        for minutes, times in ((0, 1), (9, 2), (10, 3), (30, 3)):
            await github_hooks.tick(db_session, start + timedelta(minutes=minutes), cfg, http)
            assert asked == ["/repos/o/r/pulls/7"] * times
    assert "conflict_heads" not in case.row.delivery
