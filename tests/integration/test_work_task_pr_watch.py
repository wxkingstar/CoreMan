"""平台盯着开发类任务的 PR：合并了自动记「已合并」，被关掉记一笔，都叫牵头的员工；
5 分钟内不重复查。"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import GithubWebhookEvent, Task
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery, github_hooks, pr_watch, ship
from tests.integration.test_work_task_github_retry import _another
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use

PR = "https://github.com/acme/shop/pull/7"
EVERY = pr_watch.FALLBACK_EVERY


def _github(state: dict, seen: list[str]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.headers["authorization"] == "Bearer t0ken"
        return httpx.Response(200, json={"html_url": PR, **state})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_merged_pr_is_recorded_and_checks_are_spaced(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    assert (
        await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    )["ok"]
    assert await pr_watch.tick(db_session, utcnow(), None) == 0
    seen: list[str] = []
    open_pr = _github({"state": "open", "merged": False}, seen)
    now = utcnow()
    assert await pr_watch.tick(db_session, now, "t0ken", open_pr) == 0
    assert seen == ["https://api.github.com/repos/acme/shop/pulls/7"]
    # 5 分钟内不再查。
    assert await pr_watch.tick(db_session, now + timedelta(minutes=1), "t0ken", open_pr) == 0
    assert len(seen) == 1
    at = "2026-12-01T00:00:00Z"
    pr = {"state": "closed", "merged": True, "merge_commit_sha": "c" * 40, "merged_at": at}
    merged = _github(pr, seen)
    assert await pr_watch.tick(db_session, now + timedelta(minutes=6), "t0ken", merged) == 1
    assert row.delivery["stage"] == "merged"
    last = row.delivery["history"][-1]
    assert last["by"] == "平台" and "没有记录到有人批准" in last["note"]
    assert row.delivery["merge_sha"] == "c" * 40
    assert row.delivery["merges"] == {"acme/shop": {"sha": "c" * 40, "pr_url": PR, "at": at}}


async def test_closed_pr_is_noted_once(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    seen: list[str] = []
    closed = _github({"state": "closed", "merged": False}, seen)
    now = utcnow()
    assert await pr_watch.tick(db_session, now, "t0ken", closed) == 1
    assert delivery.closed(row) == {"acme/shop#7"} and not delivery.open_prs(row)
    assert await pr_watch.tick(db_session, now + timedelta(hours=1), "t0ken", closed) == 0


async def test_a_recorded_merge_is_not_looked_at_again(db_session, monkeypatch: pytest.MonkeyPatch):
    """记过合并了，之后另一个 PR 验收过、阶段又回到「已验收」：不再查它，不会重复记一次合并。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    other = PR.replace("/7", "/8")
    for url in (other, PR):
        await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": url})
    delivery.set_merge(row, PR, "c" * 40)
    delivery.record_system(db_session, row, "merged", url=PR)
    waived = {"stage": "accepted", "waived": True, "url": other, "note": "只改了文档"}
    assert (await _use(db_session, row, lead, turn, "record_stage", waived))["ok"]
    assert row.delivery["stage"] == "accepted" and row.delivery["pr_url"] == PR
    seen: list[str] = []
    merged = _github({"state": "closed", "merged": True, "merge_commit_sha": "c" * 40}, seen)
    assert await pr_watch.tick(db_session, utcnow(), "t0ken", merged) == 0
    assert seen == [] and row.delivery["stage"] == "accepted"


async def _woken(db_session, row) -> list[Task]:  # type: ignore[no-untyped-def]
    return list(
        await db_session.scalars(
            select(Task).where(
                Task.session_key == f"work:{row.code}",
                Task.payload["work_trigger"].astext == "github",
            )
        )
    )


async def test_an_unreadable_pr_is_read_again_soon(db_session, monkeypatch: pytest.MonkeyPatch):
    """限流、服务端出错：不算查过，过几分钟再读，不用等满间隔。确实没有的才算查过。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    answers = [502, 429, 404]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answers.pop(0))

    now = utcnow()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for left in (2, 1):
            for _ in range(2):
                assert await pr_watch.tick(db_session, now, "t0ken", http, EVERY) == 0
                assert len(answers) == left and "pr_checked_at" not in row.delivery
            now += pr_watch.UNREAD_WAIT
        await pr_watch.tick(db_session, now, "t0ken", http, EVERY)
        assert row.delivery["pr_checked_at"] == now.isoformat()
        assert "pr_unread_at" not in row.delivery
        await pr_watch.tick(db_session, now + pr_watch.UNREAD_WAIT, "t0ken", http, EVERY)
    assert answers == []


async def test_one_unanswered_read_ends_the_round_for_all(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """GitHub 限流、不通：不挨个把每件都试一遍，歇几分钟再来；只有一个 PR 总读不出时别的照样查。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    for number in range(8, 12):
        await _another(db_session, row, PR.replace("/7", f"/{number}"))
    seen: list[str] = []
    bad = {str(n) for n in range(7, 12)}

    def handler(request: httpx.Request) -> httpx.Response:
        number = request.url.path.rpartition("/")[2]
        seen.append(number)
        return httpx.Response(502 if number in bad else 200, json={"state": "open"})

    now = utcnow()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for second in range(0, 600, 30):
            at = now + timedelta(seconds=second)
            assert await pr_watch.tick(db_session, at, "t0ken", http, EVERY) == 0
        assert len(seen) == 2
        # 别的好了、7 还是读不出：它排在后面，不挡别的。
        seen.clear()
        bad = {"7"}
        await pr_watch.tick(db_session, now + timedelta(minutes=10), "t0ken", http, EVERY)
    assert set(seen) >= {"9", "10", "11"} and seen.count("7") == 1


@pytest.mark.parametrize("merged", [True, False])
async def test_a_change_found_by_polling_wakes_the_lead_once(
    db_session, monkeypatch: pytest.MonkeyPatch, merged: bool
):
    """轮询看到合并、关掉：和 webhook 一样叫牵头的员工；晚到的 webhook 不再叫一次。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    await _finish_runs(db_session, row)
    state = {"state": "closed", "merged": merged, "merge_commit_sha": "c" * 40 if merged else None}
    assert await pr_watch.tick(db_session, utcnow(), "t0ken", _github(state, [])) == 1
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 1
    (woke,) = await _woken(db_session, row)
    assert ("已经合并" if merged else "被关掉了") in woke.payload["work_note"]
    await _finish_runs(db_session, row)
    late = {"action": "closed", "pull_request": {"number": 7, "html_url": PR, **state}}
    trimmed = github_hooks.trim("pull_request", {"repository": {"full_name": "acme/shop"}, **late})
    assert trimmed is not None
    db_session.add(GithubWebhookEvent(delivery_id="late", **trimmed))
    await db_session.flush()
    assert await github_hooks.tick(db_session, utcnow(), github_hooks.Config()) == 0
    assert len(await _woken(db_session, row)) == 1


async def test_a_merge_the_platform_is_doing_does_not_wake_the_lead(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    await _use(db_session, row, lead, turn, "record_stage", {"stage": "pr_open", "url": PR})
    await _finish_runs(db_session, row)

    async def busy(session, root, **kwargs):  # type: ignore[no-untyped-def]
        return "T-1" if kwargs.get("pr_url") == PR else ""

    monkeypatch.setattr(ship, "busy", busy)
    state = {"state": "closed", "merged": True, "merge_commit_sha": "c" * 40}
    assert await pr_watch.tick(db_session, utcnow(), "t0ken", _github(state, [])) == 1
    assert row.delivery["stage"] == "merged" and "github_wake" not in row.delivery
