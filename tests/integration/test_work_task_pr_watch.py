"""平台盯着开发类任务的 PR：合并了自动记「已合并」，被关掉记一笔，5 分钟内不重复查。"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import delivery, pr_watch
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _use

PR = "https://github.com/acme/shop/pull/7"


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
