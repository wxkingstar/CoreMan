"""发布的先后：登记了要等另一个 PR 先上线的仓库，谁问正式发布都先不发，等到了自动解除。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import ReleaseHold, WorkTask
from coreman.core.work_tasks import awaits, cards, github_hooks, holds
from tests.fakes.github import HEAD, TAG
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import PROD, SAND, Case, _case, _push
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    WEB,
    WEB_ITEM,
    _question,
    _repos,
    _tool,
)

WAIT = {"repo": "o/r", "needs_pr": WEB, "needs_env": "sand", "why": "页面先上会报 400"}
RELEASE = {"release_repo": "https://github.com/o/r", "release_env": "prod"}


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """要等的 PR 上线了没有。"""
    state = {"live": False}

    async def look(session: Any, hold: ReleaseHold) -> bool:
        return state["live"]

    monkeypatch.setattr(holds, "_live", look)
    return state


async def _hold(case: Case, **args: Any) -> dict[str, Any]:
    made = await _use(case.db, case.row, case.lead, case.turn, "hold_release", {**WAIT, **args})
    await case.db.commit()
    return made


async def _open(case: Case) -> list[ReleaseHold]:
    return list(await case.db.scalars(select(ReleaseHold).where(ReleaseHold.cleared_at.is_(None))))


async def test_a_release_waits_until_the_other_one_is_live(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case = await _case(db_session, monkeypatch, [SAND, PROD])
    assert "所有任务都先不能发" in (await _hold(case))["next"]
    assert "已经登记过了" in (await _hold(case))["next"] and len(await _open(case)) == 1
    # 前面的环境照发。
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.pushes = [_push()]
    await case.tick()
    case.github.finish(42)
    await case.tick(10)
    assert question.status == "done"

    refused = await _tool(case, RELEASE)
    assert refused["error"] and "页面先上会报 400" in refused["message"]
    assert "带 lift 解除" in refused["message"] and WEB in str(refused)
    # 退回旧版本的不拦。
    back = {"repo_url": RELEASE["release_repo"], "env": "prod", "last": True, "workflow": "x"}
    assert await holds.on_card(db_session, [{**back, "replaces": TAG}]) == []
    live["live"] = True
    assert (await _tool(case, RELEASE)).get("code")
    await db_session.commit()
    assert await _open(case) == []


async def test_a_one_step_merge_only_merges_for_now(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case = await _case(db_session, monkeypatch, [SAND])
    await _hold(case)
    question = await case.ask(MERGE_CARD)
    assert "release" not in question.ask["merge"]
    assert "先只合并，不上线" in str(cards.ask_elements(question, question.ask))
    await _click(db_session, question, case.bob, question.ask["options"][0]["key"])
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    note = await case.note()
    assert "这次只合并" in note and "页面先上会报 400" in note and "等到了再用" in note


async def test_a_hold_registered_after_the_click_still_stops_it(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.approve(MERGE_CARD, "ship_ok")
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    await case.tick()
    await _hold(case)
    case.github.pushes[0].update(status="completed", conclusion="success")
    await case.tick(20)
    assert question.status == "done" and case.github.sent("/dispatches") == []
    note = await case.note()
    assert "没有发布到 sand（正式环境）" in note and "先等上面写的上线" in note
    assert "沿用这次的同意" in note


async def test_the_awaited_one_may_be_on_the_same_card(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    """排在前面、点了同意一起发正式的：不拦，轮到后一个时前一个已经核对上线了。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    await _hold(case)
    first = {**MERGE_CARD, "pr_url": WEB, "report_commit": HEAD}
    mine = {**WEB_ITEM, "pr_url": MERGE_CARD["pr_url"]}
    question = await _question(case, await _tool(case, {**first, "more": [mine]}))
    assert all("release" in one for one in (question.ask["merge"], *question.ask["merge"]["more"]))
    await _click(db_session, question, case.bob, "ship_ok")
    for _ in range(12):
        for repo in (case.github, web):
            for run_id, run in list(repo.runs.items()):
                if run.get("status") != "completed":
                    repo.finish(run_id)
        await case.tick(30)
    await db_session.refresh(question)
    assert question.status == "done" and "没有发布到" not in await case.note()
    assert len(case.github.sent("/dispatches")) == 2


async def test_the_awaited_one_listed_later_does_not_count(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    await _hold(case)
    question = await _question(case, await _tool(case, BOTH))
    merge = question.ask["merge"]
    assert merge["held"]["why"] == "wait" and "release" in merge["more"][0]


async def test_the_platform_checks_what_is_running(db_session, monkeypatch: pytest.MonkeyPatch):
    """要等的 PR 合并了、它的合并提交在那个环境上，才算上线；读不到的不算。"""
    case, web = await _repos(db_session, monkeypatch, [SAND])
    asked: list[Any] = []
    running: list[Any] = [None]

    async def look(self: Any, event: dict[str, Any], ref: str) -> Any:
        asked.append((event, ref))
        if running[0] == "unreadable":
            raise github_hooks.Unreadable("x")
        return running[0]

    monkeypatch.setattr(awaits.Look, "live", look)
    await _hold(case)
    assert asked == [] and len(await holds.pending(db_session, "o/r")) == 1  # 还没合并
    web.pr.update(merged=True, state="closed", merge_commit_sha=web.merged)
    assert len(await holds.pending(db_session, "o/r")) == 1
    assert asked == [({"repo": "o/web", "env": "sand"}, web.merged)]
    running[0] = "unreadable"
    assert len(await holds.pending(db_session, "o/r")) == 1
    running[0] = ("https://github.com/o/web/actions/runs/1", "v1")
    assert await holds.pending(db_session, "o/r") == []
    hold = await db_session.scalar(select(ReleaseHold))
    assert hold.cleared_at is not None and "已经上线" in hold.cleared_why


async def test_only_the_task_that_registered_it_can_lift_it(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case = await _case(db_session, monkeypatch, [SAND])
    await _hold(case)
    (hold,) = await _open(case)
    other = WorkTask(
        code="T-9001", title="别的事", source="chat", status="in_progress", brief="x", summary=""
    )
    db_session.add(other)
    hold.task_code = other.code
    await db_session.commit()
    refused = await _hold(case, lift="用不着了")
    assert refused["error"] and "T-9001 登记的" in refused["message"]
    other.status = "done"
    await db_session.commit()
    assert (await _hold(case, lift="接口改成兼容旧版了"))["ok"]
    assert await _open(case) == []
    assert (await _hold(case, lift="再解一次"))["error"]


@pytest.mark.parametrize(
    ("args", "why"),
    [
        ({"needs_pr": "https://example.com/1"}, "GitHub 链接"),
        ({"why": ""}, "why 要写"),
        ({"needs_pr": MERGE_CARD["pr_url"]}, "同一个仓库"),
        ({"needs_env": ""}, "needs_env"),
    ],
)
async def test_what_cannot_be_registered(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool], args: Any, why: str
):
    case = await _case(db_session, monkeypatch, [SAND])
    refused = await _hold(case, **args)
    assert refused["error"] and why in refused["message"]


async def test_already_live_is_not_registered(
    db_session, monkeypatch: pytest.MonkeyPatch, live: dict[str, bool]
):
    case = await _case(db_session, monkeypatch, [SAND])
    live["live"] = True
    assert "不用登记" in (await _hold(case))["next"] and await _open(case) == []
