"""PR 上的动静存着还没交的时候情况又变了、GitHub 接口慢半拍或一直不通、留言太多：怎么说、说不说。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from coreman.core.db.models import WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, github_hooks, pr_talk
from tests.integration.test_work_task_github_hooks import HEAD, NEW_HEAD, PR, _event, _run
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_pr_news import (
    MINUTE,
    Hub,
    check,
    ci,
    main_moves,
    maker,
    notes,
    rests,
    tick,
)
from tests.integration.test_work_task_pr_talk import (
    _case,
    _comment,
    _quiet_down,
    _review,
    _turn_as,
)
from tests.integration.test_work_task_waits import (
    PR8,
    _call,
    _child,
    _lead,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """没换成假 GitHub 的请求当场失败，不真的发出去。"""

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"连到了外网：{request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


async def _busy_maker(s) -> WorkTask:
    """做这个 PR 的员工，这一轮还在跑：要告诉它的先存着。"""
    child = await _child(s)
    child.artifacts = [{"title": "PR", "url": PR}]
    await s.db.commit()
    return child


async def _pull(s, action: str, head: str = HEAD, **more: Any) -> None:
    pr = {"number": 7, "head": {"sha": head}, "state": "open", "html_url": PR, **more}
    await _event(s.db, "pull_request", {"action": action, "pull_request": pr})
    await s.db.commit()


# ---- 存着的话过时了 ----------------------------------------------------------------------------


@pytest.mark.parametrize("merged", [True, False])
async def test_nobody_is_sent_to_fix_a_pr_that_is_over(db_session, monkeypatch, merged):
    """检查没过，员工这一轮还在跑；跑完之前 PR 已经合并、关掉了：不再叫它去修。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await _busy_maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    assert await tick(s, hub) == 1 and s.row.delivery["pr_news"]
    hub.prs[7].update(state="closed", merged=merged)
    await _pull(s, "closed", state="closed", merged=merged, merge_commit_sha="c" * 40)
    await rests(s, child)
    await tick(s, hub, 5 * MINUTE)
    assert await notes(s, child) == [] and "pr_news" not in s.row.delivery


async def test_whoever_waits_for_the_checks_gets_the_result_instead(db_session, monkeypatch):
    """存着的「没过」还没交，牵头的员工又开始等重跑的结果：交给它，不另外叫做 PR 的员工。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await _busy_maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    assert await tick(s, hub) == 1 and s.row.delivery["pr_news"]
    hub.checks[HEAD] = [check("unit", None, 6)]
    await _event(s.db, "workflow_run", _run(6, "tests", "in_progress", None))
    got = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert got["ok"] and not got.get("done")
    await rests(s, child)
    await tick(s, hub, 5 * MINUTE)
    assert await notes(s, child) == [] and "pr_news" not in s.row.delivery
    hub.checks[HEAD] = [check("unit", "failure", 6)]
    await ci(s, run=6)
    await tick(s, hub, 7 * MINUTE)
    assert "unit" in (await notes(s, s.row))[0] and await notes(s, child) == []


async def test_a_conflict_on_an_earlier_pr_is_still_told_after_a_push(db_session, monkeypatch):
    """冲突还没说，这个 PR 又推了提交，任务上登记的已经是后一个 PR：平台不会再去看前一个有没有
    解决，照样告诉员工。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch, 7, 8), await _busy_maker(s)
    hub.conflicts()
    await main_moves(s)
    await tick(s, hub, 0 * MINUTE)
    assert s.row.delivery["pr_news"][0]["what"] == "conflict"
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    assert s.row.delivery["pr_url"] == PR8
    await _finish_runs(s.db, s.row)
    hub.prs[7]["head"] = {"sha": NEW_HEAD}
    await _pull(s, "synchronize", NEW_HEAD)
    await rests(s, child)
    await tick(s, hub)
    (note,) = await notes(s, child)
    assert PR in note and "冲突" in note


@pytest.mark.parametrize("also", [False, True])
async def test_what_the_lead_just_saw_is_not_told_again(db_session, monkeypatch, also):
    """没人能接，要告诉牵头的员工；它那一轮里自己等到了同一个结论：只留下别的话。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch, 7, 8), await maker(s)
    child.status = "done"
    s.row.status, s.row.waiting_on = "waiting", {"kind": "human", "human_text": "等人补一句"}
    assert await execute.resume(s.db, s.row, s.bob, "标题也改一下")
    await s.db.commit()
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    await tick(s, hub)
    assert [wake["what"] for wake in s.row.delivery["github_wake"]] == ["ci"]
    if also:
        await _review(s, "changes_requested", "鉴权漏了", association="MEMBER")
        await tick(s, hub, 4 * MINUTE)
        assert [wake["what"] for wake in s.row.delivery["github_wake"]] == ["ci", "talk"]
    got = await github_hooks.wait_ci(s.db, s.row, s.lead.id, PR, [], utcnow(), hub.http)
    assert got["done"] and not got["passed"]
    await _finish_runs(s.db, s.row)
    s.row.status, s.row.waiting_on = "in_progress", None
    await s.db.commit()
    await tick(s, hub, 6 * MINUTE)
    told = await notes(s, s.row)
    assert len(told) == int(also), told
    if also:
        assert "鉴权漏了" in told[0] and "检查没过" not in told[0]


# ---- 检查跑完了，看一眼 ------------------------------------------------------------------------


async def test_github_that_never_answers_is_given_up(db_session, monkeypatch):
    """接口一直不通：隔得越来越久地再试，几次都不行就不看了；之后又有检查没过，照样会叫人。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    await ci(s, run=5)
    hub.down = True
    for after in (2, 4, 7, 13, 24):
        asked = len(hub.asked)
        await tick(s, hub, after * MINUTE)
        assert len(hub.asked) > asked and s.row.delivery["ci_look"], after
    await tick(s, hub, 55 * MINUTE)
    assert "ci_look" not in s.row.delivery
    asked = len(hub.asked)
    await tick(s, hub, 200 * MINUTE)
    assert len(hub.asked) == asked and await notes(s, child) == []
    hub.down = False
    await ci(s, run=6)
    await tick(s, hub, 203 * MINUTE)
    assert "unit" in (await notes(s, child))[0]


async def test_the_api_that_lags_behind_the_event_is_read_again(db_session, monkeypatch):
    """事件说跑完了、没过，接口还显示在跑：不会再有新事件来，过一会儿自己再看一次。"""
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await ci(s, run=5)
    assert await tick(s, hub) == 0 and await notes(s, child) == []
    hub.checks[HEAD] = [check("unit", "failure", 5)]
    asked = len(hub.asked)
    assert await tick(s, hub, 3 * MINUTE) == 0 and len(hub.asked) == asked
    assert await tick(s, hub, 4 * MINUTE) == 2
    assert "unit" in (await notes(s, child))[0]


async def test_the_api_that_never_catches_up_is_not_read_forever(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    hub, child = Hub(monkeypatch), await maker(s)
    hub.checks[HEAD] = [check("unit", None, 5)]
    await ci(s, run=5)
    await tick(s, hub)
    assert s.row.delivery["ci_look"]
    await tick(s, hub, 95 * MINUTE)
    assert "ci_look" not in s.row.delivery and await notes(s, child) == []


async def test_without_a_token_an_older_commit_does_not_count(db_session, monkeypatch):
    """没配令牌，按收到的事件算：已经推了新提交的，旧提交没过不叫人；新的没过才叫。"""
    s = await _lead(db_session, monkeypatch)
    child = await maker(s)
    await _pull(s, "synchronize")
    await ci(s, run=5)
    await _pull(s, "synchronize", NEW_HEAD)
    assert await tick(s) == 0
    assert await notes(s, child) == [] and "ci_look" not in s.row.delivery
    await ci(s, run=6, head=NEW_HEAD)
    assert await tick(s, None, 4 * MINUTE) == 2
    assert NEW_HEAD[:7] in (await notes(s, child))[0]


async def test_without_a_token_other_checks_still_running_are_waited_for(db_session, monkeypatch):
    s = await _lead(db_session, monkeypatch)
    child = await maker(s)
    await _event(s.db, "workflow_run", _run(6, "e2e", "in_progress", None))
    await ci(s, run=5)
    assert await tick(s) == 0 and await notes(s, child) == []
    assert "ci_look" not in s.row.delivery  # 跑完时会再有事件，不用留着
    done = _run(6, "e2e", "completed", "success")
    await _event(s.db, "workflow_run", done)
    assert await tick(s, None, 4 * MINUTE) == 2
    assert "tests" in (await notes(s, child))[0]


# ---- 评论、评审意见 ----------------------------------------------------------------------------


async def test_more_comments_than_shown_says_how_many_are_left(db_session, monkeypatch):
    """一分钟里来了二十几条：列前面的，写明还有几条、去哪里看。"""
    s, hub, child = await _case(db_session, monkeypatch)
    extra = 5
    for n in range(pr_talk.SHOWN + extra):
        await _comment(s, f"意见{n:02d}")
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    shown = [n for n in range(pr_talk.SHOWN + extra) if f"意见{n:02d}" in note]
    assert shown == list(range(pr_talk.SHOWN))
    assert f"还有 {extra} 条没列出来，去 PR 上看" in note


async def test_comments_that_fit_are_all_there(db_session, monkeypatch):
    s, hub, child = await _case(db_session, monkeypatch)
    for n in range(pr_talk.SHOWN):
        await _comment(s, f"意见{n:02d}")
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert f"意见{pr_talk.SHOWN - 1:02d}" in note and "没列出来" not in note


UNSEEN = "如果有行内意见，平台没读到，自己去 PR 上看"


async def test_a_review_without_a_token_says_the_inline_ones_are_unseen(db_session, monkeypatch):
    s, hub, child = await _case(db_session, monkeypatch)
    hub.cfg = github_hooks.Config()
    await _review(s, "commented", "整体可以，细节看行内")
    assert await tick(s, hub) == 2
    (note,) = await notes(s, child)
    assert "整体可以" in note and UNSEEN in note


async def test_inline_comments_that_never_come_are_said_so(db_session, monkeypatch):
    """行内意见一直读不到：不能一直不交，也不能当成没有。"""
    s, hub, child = await _case(db_session, monkeypatch)
    hub.inline[21] = [{"path": "a.py", "line": 3, "body": "这里不对", "user": {}}]
    await _review(s, "commented", "")
    hub.down = True
    for after in (2, 4, 7, 13, 24):
        assert await tick(s, hub, after * MINUTE) == 0, after
        assert s.row.delivery["pr_talk"] and await notes(s, child) == []
    assert await tick(s, hub, 55 * MINUTE) == 2
    (note,) = await notes(s, child)
    assert UNSEEN in note and "pr_talk" not in s.row.delivery


@pytest.mark.parametrize("told", ["maker", "lead"])
async def test_talk_during_a_running_turn_counts_as_one_round(db_session, monkeypatch, told):
    """它这一轮一直在跑，陆续来的评论合在下一轮：只算叫了一次，不会把这一小时的次数用完。

    做 PR 的员工已经结束的，交给牵头的，也一样算。"""
    s, hub, child = await _case(db_session, monkeypatch)
    if told == "lead":
        child.status, child = "done", s.row
    child.status, child.waiting_on = "waiting", {"kind": "human", "human_text": "等人补一句"}
    assert await execute.resume(s.db, child, s.bob, "标题也改一下")
    await s.db.commit()
    many = pr_talk.ROUNDS + 2
    for n in range(many):
        await _comment(s, f"意见{n:02d}")
        await tick(s, hub, (2 + 2 * n) * MINUTE)
    await rests(s, child)
    await _quiet_down(s)
    await tick(s, hub, 20 * MINUTE)
    (note,) = await notes(s, child)
    assert [n for n in range(many) if f"意见{n:02d}" in note] == list(range(many))
    await rests(s, child)
    await _quiet_down(s)
    await _comment(s, "又一条")
    assert await tick(s, hub, 25 * MINUTE) == 2
    assert "又一条" in (await notes(s, child))[0]


async def test_what_waits_along_does_not_make_rounds_free(db_session, monkeypatch):
    """每次有人说话之前都有一条 AI 员工代发的存着：存着的不算叫过，每小时的次数照样有上限。"""
    s, hub, child = await _case(db_session, monkeypatch)
    for n in range(pr_talk.ROUNDS + 1):
        now = utcnow()
        await _turn_as(s, s.bob, now - MINUTE, now + MINUTE)
        await _comment(s, f"已改{n}", "bob-gh")
        assert await tick(s, hub, (2 + 6 * n) * MINUTE) == 0, n
        assert await notes(s, child) == []
        await _quiet_down(s)
        await _comment(s, f"意见{n}")
        await tick(s, hub, (4 + 6 * n) * MINUTE)
        if n < pr_talk.ROUNDS:
            (note,) = await notes(s, child)
            assert f"已改{n}" in note and f"意见{n}" in note
            await rests(s, child)
            await _quiet_down(s)
    assert await notes(s, child) == []
    await tick(s, hub, 70 * MINUTE)
    assert f"意见{pr_talk.ROUNDS}" in (await notes(s, child))[0]
