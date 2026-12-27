"""验收到点、平台正在读 GitHub 时他点了：以他点的为准；自动通过不带着后面的安排开工，写明哪几件。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from coreman.core.db.models import User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import aftercare, flow, merge_review, service
from tests.integration.test_work_task_progress import BASE, _setup
from tests.integration.test_work_task_review_pass import (
    DAY,
    PR,
    _events,
    _reminders,
    _review,
    _tick,
)

MERGED = merge_review.PullRequest("t", "a" * 40, "closed", True, base="main")


def _merged_pr(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        return MERGED

    monkeypatch.setattr(merge_review, "read", read)


@pytest.mark.parametrize("option", ["reject", "pass", "reject, then handed in again"])
@pytest.mark.parametrize("moment", ["reminder", "deadline"])
async def test_his_click_while_github_is_being_read_wins(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, moment: str, option: str
):
    """读 PR 要好几秒，这期间不锁着：他点了退回或通过，平台读完不能再提醒他，也不能盖成自动通过。
    退回后马上又交上来的，等的是新的一次验收，从头算日子。"""
    _, alice, root = await _review(db_session, f"改好了 {PR}")
    row_id, user_id = root.id, alice.id
    at = datetime.fromisoformat(root.ask[service.PASS_AT])
    _merged_pr(monkeypatch)
    if moment == "deadline":
        assert await _tick(db_session, at - DAY) == 1
    told = len(await _reminders(db_session))
    clicked: list[tuple[str, dict[str, Any] | None]] = []

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        async with make_session_factory(db_engine)() as other:
            row, person = await other.get(WorkTask, row_id), await other.get(User, user_id)
            assert row is not None and person is not None and row.ask is not None
            choice = option.split(",")[0]
            await service.answer(
                other, row, person, ask_id=row.ask["id"], option=choice, text="配色不对"
            )
            if choice != option:
                service.to_review(row, f"配色改好了 {PR}")
            clicked.append((row.status, row.ask))
            await other.commit()
        return MERGED

    monkeypatch.setattr(merge_review, "read", read)
    now = at - DAY if moment == "reminder" else at + timedelta(minutes=1)
    assert await _tick(db_session, now) == 0
    await db_session.refresh(root)
    assert clicked == [(root.status, root.ask)]
    assert (root.status == "done") is (option == "pass")
    assert (root.status == "review") is option.endswith("again")
    assert len(await _reminders(db_session)) == told
    assert await _events(db_session, root, "review_auto_pass") == []


async def test_auto_pass_says_which_follow_ups_were_not_started(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """到期自动通过不算他同意后面的安排：那件事留着没开工，经过里写明是哪一件。"""
    _merged_pr(monkeypatch)
    lead, helper, alice, root = await _setup(db_session)
    root.reviewer_user_id = alice.id
    service.to_review(root, "对账脚本改好了")
    item = {"kind": "ai", "to_id": str(helper.id), "to_name": helper.name, "text": "补上对账说明"}
    await aftercare.route(db_session, root, [item], bot=lead, result="改好了", base_url=BASE)
    await flow.settle(
        db_session,
        root,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    ((later, _),) = await aftercare.unstarted(db_session, root)
    at = datetime.fromisoformat(root.ask[service.PASS_AT])
    await _tick(db_session, at - DAY)
    assert await _tick(db_session, at + timedelta(minutes=1)) == 1
    assert root.status == "done"
    [text] = await _events(db_session, root, "review_auto_pass")
    assert text.endswith(f"。后面安排给 AI 员工的没有开工：{later.code}")
    await db_session.refresh(later)
    assert (later.status, later.claimed_at) == ("todo", None)
