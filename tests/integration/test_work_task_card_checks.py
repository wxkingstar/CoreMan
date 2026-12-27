"""合并卡、发布卡发出去之前的核对：刚推上去、GitHub 不通、平台自己出错、登记作废时各怎么办。"""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    github_hooks,
    live_check,
    merge_ready,
    merge_review,
    waits,
)
from tests.integration.test_work_task_github_hooks import HEAD, NEW_HEAD, PR, _event
from tests.integration.test_work_task_holds import WAIT, _hold, _open
from tests.integration.test_work_task_live_check import RELEASE, _merged_already, _stages
from tests.integration.test_work_task_live_check import _ask as _ask_release
from tests.integration.test_work_task_live_check import _questions as _asked
from tests.integration.test_work_task_merge_ready import (
    _ask,
    _held,
    _hub,
    _questions,
)
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_pr_news import (
    MINUTE,
    Hub,
    check,
    ci,
    maker,
    notes,
    rests,
    tick,
)
from tests.integration.test_work_task_ship import (
    COPY_CHANGE,
    LIGHT_CARD,
    MERGE_CARD,
    _fake_github,
)
from tests.integration.test_work_task_ship_github import SAND, _case
from tests.integration.test_work_task_ship_repos import _platform_reads
from tests.integration.test_work_task_waits import (
    PR8,
    _call,
    _lead,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)

SECOND_PR = {
    "pr_url": PR8,
    "report_url": "https://files.example.com/8",
    "report_commit": NEW_HEAD,
    "touches_money": False,
}


async def _pushed(s, head: str = HEAD) -> None:
    pr = {"number": 7, "head": {"sha": head}, "state": "open", "html_url": PR}
    await _event(s.db, "pull_request", {"action": "synchronize", "pull_request": pr})
    await s.db.commit()


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """没换成假 GitHub 的请求当场失败，不真的发出去。"""

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"连到了外网：{request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


async def _later(s, hub: Hub, monkeypatch: pytest.MonkeyPatch, after: timedelta) -> int:
    """过了 `after` 平台看一轮；替它发卡时再核对一次，用的也是那时的时间。"""
    now = utcnow() + after
    with monkeypatch.context() as patch:
        patch.setattr(merge_ready, "task_now", lambda: now)
        return await tick(s, hub, after)


# ---- 刚推上去就问合并 --------------------------------------------------------------------------


async def test_asking_right_after_a_push_waits_for_checks_to_start(db_session, monkeypatch):
    """GitHub 还没把检查建出来：不当成没有检查；过了几分钟还是一项都没有，才照常发。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    await _pushed(s)
    out = await _held(s)
    assert "PR #7 的检查还在跑" in out["next"]
    assert await _later(s, hub, monkeypatch, 2.5 * MINUTE) == 0 and await _questions(s) == []
    assert await _later(s, hub, monkeypatch, 5 * MINUTE) == 1
    (card,) = await _questions(s)
    assert card.ask["merge"]["pr_url"] == PR


@pytest.mark.parametrize("action", ["ready_for_review", "reopened"])
async def test_a_pr_that_just_became_ready_waits_for_checks_to_start(
    db_session, monkeypatch, action
):
    """早就开着的 PR 刚转成正式评审、重新打开：检查这时才开始建，从这一刻算起，不从当初开出来算。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    pr = {"number": 7, "head": {"sha": HEAD}, "state": "open", "html_url": PR}
    opened = await _event(s.db, "pull_request", {"action": "opened", "pull_request": pr})
    opened.received_at = utcnow() - 60 * MINUTE
    await _event(s.db, "pull_request", {"action": action, "pull_request": pr})
    await s.db.commit()
    await _held(s)
    assert await _later(s, hub, monkeypatch, 5 * MINUTE) == 1
    assert len(await _questions(s)) == 1


async def test_checks_that_pass_at_once_may_not_be_all_of_them(db_session, monkeypatch):
    """刚推上去，先建出来的一项已经过了：再等一会儿看还有没有别的，不用等上几分钟。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("lint", "success", 5)]
    await _pushed(s)
    await _held(s)
    assert await _later(s, hub, monkeypatch, 2 * MINUTE) == 1
    assert len(await _questions(s)) == 1 and await notes(s, child) == []


async def test_checks_nobody_can_read_do_not_hold_the_card(db_session, monkeypatch):
    """令牌看不到检查，也看不到运行：照常发卡，写明检查没有核对。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch)
    hub.denied = ("/check-runs", "/actions/runs")
    out = await _ask(s)
    assert out.get("code") and "skipped" not in out, out
    assert "PR #7：平台没核对到检查，" in out["checks"]


# ---- 平台替它发卡时自己出错 --------------------------------------------------------------------


async def _breaks(s, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, SimpleNamespace]:
    """登记着自动发卡、检查刚过；发卡时读 PR 那一步出错。"""
    hub = _hub(monkeypatch)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    hub.checks[HEAD] = [check()]
    state, read = SimpleNamespace(broken=True, tries=0), merge_review.read

    async def flaky(url: str, *, http: Any = None) -> Any:
        state.tries += 1
        if state.broken:
            raise RuntimeError("boom")
        return await read(url, http=http)

    monkeypatch.setattr(merge_review, "read", flaky)
    return hub, state


async def test_a_platform_error_while_sending_is_tried_again(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, state = await _breaks(s, monkeypatch)
    assert await tick(s, hub, 5 * MINUTE) == 0
    assert s.row.delivery["pending_cards"] and await notes(s, s.row) == []
    tried = state.tries
    assert tried
    await tick(s, hub, 5.5 * MINUTE)
    assert state.tries == tried  # 还没到再试的时候
    state.broken = False
    assert await tick(s, hub, 7 * MINUTE) == 1
    assert len(await _questions(s)) == 1 and "pending_cards" not in s.row.delivery
    await tick(s, hub, 60 * MINUTE)
    assert len(await _questions(s)) == 1


async def test_a_platform_error_that_stays_is_handed_back(db_session, monkeypatch):
    """一直发不出去：不能悄悄丢掉，也不能一直试，告诉牵头的员工自己再问。"""
    s = await _lead(db_session, monkeypatch)
    hub, state = await _breaks(s, monkeypatch)
    for tried, after in enumerate((5, 7, 10, 16, 27)):
        assert state.tries == tried
        await tick(s, hub, after * MINUTE)
        assert await notes(s, s.row) == [] and s.row.delivery["pending_cards"], after
    await tick(s, hub, 60 * MINUTE)
    (note,) = await notes(s, s.row)
    assert "自动发卡没发成：平台出错了" in note and "ask_human" in note
    assert "boom" not in note
    assert "pending_cards" not in s.row.delivery and await _questions(s) == []
    await _finish_runs(s.db, s.row)
    await tick(s, hub, 120 * MINUTE)
    assert state.tries == 6


class _Flips(dict[str, Any]):
    """同一个提交上的检查，每读一次换下一个样子，最后一个留着。"""

    def get(self, head: str, default: Any = None) -> Any:
        seen = super().get(head) or [default]
        return seen.pop(0) if len(seen) > 1 else seen[0]


async def test_checks_that_change_while_sending_hold_the_card_again(db_session, monkeypatch):
    """看的时候都过了，发出去之前又没过：重新登记、叫员工去修，不当成发卡失败交回。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await _held(s)
    green, red = [check()], [check(), check("e2e", "failure", 6)]
    hub.checks = _Flips({HEAD: [green, red]})
    assert await tick(s, hub, 3 * MINUTE) == 1
    assert "e2e" in (await notes(s, child))[0]
    assert await _questions(s) == [] and await notes(s, s.row) == []
    (pending,) = s.row.delivery["pending_cards"]
    assert pending["broken"]
    await rests(s, child)
    hub.checks = _Flips({HEAD: [green]})
    await ci(s, "success", run=7)
    assert await tick(s, hub, 5 * MINUTE) == 1
    assert len(await _questions(s)) == 1


# ---- 登记着的自动发卡什么时候不算数 ------------------------------------------------------------


async def _registered(s, monkeypatch: pytest.MonkeyPatch, *numbers: int) -> Any:
    hub = _hub(monkeypatch, *numbers)
    hub.checks[HEAD] = [check("unit", None, 5)]
    return hub


async def test_another_employee_giving_up_its_own_wait_keeps_the_card(db_session, monkeypatch):
    """子任务的员工说自己不等检查了：牵头的员工登记的照旧，变绿后照样发。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = await _registered(s, monkeypatch), await maker(s)
    await _held(s)
    waited = await github_hooks.wait_ci(s.db, child, s.staff.id, PR, [], utcnow(), hub.http)
    assert waited["ok"] and waits.cis(child.waiting_on)
    # 它只在等这个，撤掉之后就没有要等的了。
    left = await _use(s.db, child, s.staff, s.turn, "wait_for", {"drop_ci": True})
    assert left["error"] == "nothing_to_wait" and not waits.cis(waits.current(child))
    await s.db.commit()
    await rests(s, child)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    assert await tick(s, hub, 3 * MINUTE) == 1
    assert len(await _questions(s)) == 1


async def test_a_wait_of_its_own_for_the_same_checks_is_kept(db_session, monkeypatch):
    """它自己已经在等这个 PR 的检查，又来问合并：结果照旧交给它，不当成两样东西等。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    waited = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert waited["ok"] and not waited.get("done")
    await _held(s)
    assert s.row.waiting_on["human_text"] == "等 PR #7 的 CI 结果"
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await tick(s, hub, 3 * MINUTE)
    assert "全部通过" in (await notes(s, s.row))[0] and await _questions(s) == []
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    assert await tick(s, hub, 6 * MINUTE) == 1
    assert len(await _questions(s)) == 1


@pytest.mark.parametrize("status", ["review", "todo"])
async def test_no_card_once_the_task_stopped_being_worked_on(db_session, monkeypatch, status):
    """牵头的那件已经交上去等验收、或退回待办：不再替它发卡，登记清掉；接着做时写明作废了。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch)
    await _held(s)
    s.row.status, s.row.waiting_on = status, None
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await tick(s, hub, 3 * MINUTE)
    assert await _questions(s) == [] and "pending_cards" not in s.row.delivery
    assert s.row.status == status and await notes(s, s.row) == []
    s.row.status = "in_progress"
    await s.db.commit()
    await tick(s, hub, 6 * MINUTE)
    (note,) = await notes(s, s.row)
    assert "作废了" in note and PR in note and "重新用 ask_human 问" in note
    assert await _questions(s) == []


async def test_the_lead_is_not_called_while_the_employee_is_fixing(db_session, monkeypatch):
    """红了很久，做它的员工正在跑一轮修：不催牵头的员工；这一轮结束还没修好才说。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = _hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await _held(s)
    await tick(s, hub)
    assert len(await notes(s, child)) == 1  # 排着的这一轮就是去修它
    for after in (60, 100, 115):
        await tick(s, hub, after * MINUTE)
        assert await notes(s, s.row) == [], after
    await rests(s, child)
    await tick(s, hub, 130 * MINUTE)
    (note,) = await notes(s, s.row)
    assert "还没有发卡" in note and "unit" in note


async def test_asking_for_fewer_prs_says_what_is_no_longer_registered(db_session, monkeypatch):
    """登记的是两个 PR，又只问其中一个：另一个不会再自动发，当场告诉它。"""
    s = await _lead(db_session, monkeypatch)
    hub = await _registered(s, monkeypatch, 7, 8)
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    history = [*s.row.delivery["history"], {"stage": "accepted"}]
    s.row.delivery = {**s.row.delivery, "history": history}
    await s.db.commit()
    hub.checks[NEW_HEAD] = [check()]
    await _held(s, more=[SECOND_PR])
    out = await _ask(s, **SECOND_PR)
    assert out.get("code"), out
    assert "之前登记的自动发合并卡（#7）作废了" in out["checks"]
    assert "pending_cards" not in s.row.delivery
    await _finish_runs(s.db, s.row)
    hub.checks[HEAD] = [check("unit", "success", 5)]
    await ci(s, "success", run=5)
    await tick(s, hub, 3 * MINUTE)
    (card,) = await _questions(s)
    assert card.ask["merge"]["pr_url"] == PR8


# ---- 不能放到合并卡上的 ------------------------------------------------------------------------


async def _refused(case, args: dict[str, Any]) -> str:
    asked = {"question": "同意吗？", "context": "看过再定", "to_user_id": str(case.bob.id), **args}
    out = await _use(case.db, case.row, case.lead, case.turn, "ask_human", asked)
    assert out.get("error") == "invalid_arguments", out
    assert await _asked(case.db, case.row) == 0
    return str(out["message"])


async def test_a_closed_pull_request_cannot_be_asked_about(db_session, monkeypatch):
    """关掉了、没合并的 PR：点了同意也合不了，不发卡。"""
    case = await _case(db_session, monkeypatch, [SAND])

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        return merge_review.PullRequest("t", HEAD, "closed", False, base="main")

    monkeypatch.setattr(merge_review, "read", read)
    assert "已经合并或关闭了" in await _refused(case, MERGE_CARD)


async def test_a_light_card_needs_a_readable_diff_and_a_real_link(db_session, monkeypatch):
    case = await _case(db_session, monkeypatch, [SAND])
    image = {"filename": "web/logo.png", "status": "modified", "additions": 0, "deletions": 0}
    await _fake_github(monkeypatch, {"files?per_page=4": [*COPY_CHANGE, image]})
    said = await _refused(case, LIGHT_CARD)
    assert "看不到 diff" in said and "完整流程" in said
    await _fake_github(monkeypatch, {"files?per_page=4": COPY_CHANGE})
    said = await _refused(case, {**LIGHT_CARD, "preview_url": "r-1.dev.example.com"})
    assert "preview_url 要以 https:// 开头" in said
    question = await case.ask({**LIGHT_CARD, "preview_url": "https://r-1.dev.example.com"})
    assert question.ask["merge"]["preview_url"] == "https://r-1.dev.example.com"


# ---- 发发布卡、登记先后 ------------------------------------------------------------------------


async def test_a_release_card_goes_out_though_github_does_not_answer(db_session, monkeypatch):
    """核对线上时 GitHub 限流、出错：说不清在不在线上，照常请人点，不记已上线。"""
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    asked: list[str] = []

    def down(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(503)

    make = partial(httpx.AsyncClient, transport=httpx.MockTransport(down))
    monkeypatch.setattr(live_check, "httpx", SimpleNamespace(AsyncClient=make))
    cfg = github_hooks.Config(token="t", deploy={"*": {"prod": "release*"}})
    monkeypatch.setattr(github_hooks, "config", lambda: cfg)
    out = await _ask_release(db_session, row, lead, turn, bob, RELEASE)
    assert out.get("code"), out
    assert asked == ["/repos/o/r/actions/runs"]
    assert await _asked(db_session, row) == 1 and "released" not in _stages(row)


@pytest.mark.parametrize("kind", ["development", "operation"])
async def test_only_development_work_is_checked_against_what_is_running(
    db_session, monkeypatch, kind
):
    """不是开发改动的事（如运维要重发一遍同一个版本）：不拿它和线上比，照常请人点。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    case.github.finish(case.github.start("promote.yml")["id"], tag="v1.8.0")
    case.row.goal_kind = kind
    await case.db.commit()
    args = {"release_repo": "https://github.com/o/r", "release_env": "sand"}
    asked = {"question": "发吗？", "context": "看过再定", "release_tag": "v1.8.0", **args}
    out = await _use(case.db, case.row, case.lead, case.turn, "ask_human", asked)
    if kind == "development":
        assert out["skipped"] == "deployed" and "现在跑着的就是 v1.8.0" in out["next"], out
    else:
        assert out.get("code"), out
    assert await _asked(case.db, case.row) == int(kind == "operation")


@pytest.mark.parametrize(
    "repo", ["商城前端", "*", "shop", ""], ids=["a name", "every repo", "no owner", "empty"]
)
async def test_a_hold_on_a_repo_nobody_can_recognise_is_refused(db_session, monkeypatch, repo):
    """仓库写错了还说登记好了的话，真正的仓库照样发出去：当场拒绝，写明要怎么写。"""
    case = await _case(db_session, monkeypatch, [SAND])
    refused = await _hold(case, repo=repo)
    assert refused.get("error"), refused
    assert "repo 要是 GitHub 仓库链接或 <组织>/<仓库>" in refused["message"]
    assert await _open(case) == []
    assert (await _hold(case))["ok"]
    assert [hold.repo for hold in await _open(case)] == [WAIT["repo"]]


async def test_a_change_too_big_to_look_through_is_said_so_on_the_card(db_session, monkeypatch):
    """上千个文件的 PR，迁移排在最后没读到：卡上写没能核对，不说没有表结构改动。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    case.github.files[7] = [f"app/{n}.py" for n in range(1000)] + ["db/migrations/0008_x.sql"]
    question = await case.ask(MERGE_CARD)
    assert question.ask["merge"]["migrations_unknown"] is True
    assert "没能核对有没有表结构改动" in str(cards.ask_elements(question, question.ask))
