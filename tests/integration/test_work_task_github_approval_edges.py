"""GitHub 上的批准什么时候不能顶替点卡：之后发过卡、他没点就收掉了；平台代点没成时照常发卡。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import OutboxItem, RepoGate, WorkTask
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import merge_review, service
from tests.integration.test_work_task_github_hooks import NEW_HEAD
from tests.integration.test_work_task_merge_ready import (  # noqa: F401 两个 fixture 对整个文件生效
    _ask,
    _bob_on_github,
    _hub,
    _no_tables,
    _questions,
    _review,
    _webhook_on,
)
from tests.integration.test_work_task_waits import PR8, _call, _lead

SECOND = {
    "pr_url": PR8,
    "report_url": "https://files.example.com/8",
    "report_commit": NEW_HEAD,
    "touches_money": False,
}


async def _asked_about_both(s, **more: Any) -> WorkTask:
    """一张卡问两个 PR：要在卡上点，GitHub 上的批准不顶替。"""
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    s.row.delivery = {
        **s.row.delivery,
        "history": [*s.row.delivery["history"], {"stage": "accepted"}],
    }
    await s.db.commit()
    out = await _ask(s, more=[SECOND], **more)
    assert out.get("code") and "skipped" not in out, out
    (card,) = await _questions(s)
    assert card.status == "todo" and card.ask["merge"]
    return card


async def _collect(s, card: WorkTask, how: str) -> None:
    """他没点，卡收掉了：调度员取消，或看他打字说先不合、记成完成。"""
    if how == "cancelled":
        done = await _call(s, "cancel_task", code=card.code, reason="先不合，等周一")
    else:
        done = await _call(s, "resolve_task", code=card.code, result="先不合，等周一")
    assert done.get("ok"), done
    await s.db.commit()
    await s.db.refresh(s.row)


async def _asks_in_the_group(s, card: WorkTask) -> bool:
    """问题画在群里的进展卡上，等人点。"""
    sent = await s.db.scalars(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.like(f"work-task:{s.row.id}:progress%"))
        .order_by(OutboxItem.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return f"ask:{card.ask['id']}" in sent.one().payload["_progress"]["attn"]


@pytest.mark.parametrize("how", ["cancelled", "done"])
@pytest.mark.parametrize("approved", ["before", "after"])
async def test_an_approval_older_than_a_card_he_left_alone_is_not_used(
    db_session, monkeypatch, how, approved
):
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await _bob_on_github(s)
    if approved == "before":
        hub.reviews = [_review()]
    first = await _asked_about_both(s)
    await _collect(s, first, how)
    if approved == "after":
        # 卡收掉之后他才批准：那是他最新的意思，算数。
        hub.reviews = [_review(at=utcnow() + timedelta(seconds=5))]
    out = await _ask(s)
    *_, last = await _questions(s)
    assert last.id != first.id
    if approved == "after":
        assert out["skipped"] == "approved" and last.waiting_on["kind"] == "ship"
        return
    assert out.get("code") == last.code and "skipped" not in out, out
    # 新发了一张等他点，没有去合并。
    assert last.status == "todo" and "exact" not in last.ask["merge"]
    assert last.assignee_user_id == s.bob.id and last.waiting_on is None
    assert await _asks_in_the_group(s, last)


async def test_a_card_left_alone_for_another_pr_does_not_void_this_approval(
    db_session, monkeypatch
):
    """他没点就收掉的那张卡问的是另一个 PR：这个 PR 上的批准照样算。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await _bob_on_github(s)
    assert (await _call(s, "record_stage", stage="pr_open", url=PR8))["ok"]
    s.row.delivery = {
        **s.row.delivery,
        "history": [*s.row.delivery["history"], {"stage": "accepted"}],
    }
    await s.db.commit()
    assert (await _ask(s, **SECOND)).get("code")
    (other,) = await _questions(s)
    assert other.status == "todo" and other.ask["merge"]["pr_url"] == PR8
    await _collect(s, other, "cancelled")
    hub.reviews = [_review()]
    assert (await _ask(s))["skipped"] == "approved"


async def test_the_card_is_sent_as_usual_when_the_platform_cannot_answer_for_him(
    db_session, monkeypatch
):
    """平台正要按 GitHub 上的批准代点时，另一张卡上刚点了同意、已经在合并：代点不成，照常发卡给原来
    要问的那位，不留半截。"""
    s = await _lead(db_session, monkeypatch)
    hub = _hub(monkeypatch, 7, 8)
    await _bob_on_github(s)
    registered = await s.db.get(RepoGate, "acme/shop")
    registered.approvers = [s.alice.id, s.bob.id]
    await s.db.commit()
    both = await _asked_about_both(s)
    hub.reviews = [_review()]
    clicked = []

    async def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/issues/7/events") and not clicked:
            clicked.append(both.code)
            yes = merge_review.APPROVE["key"]
            await service.answer(s.db, both, s.bob, ask_id=both.ask["id"], option=yes)
            await s.db.flush()
        return hub._reply(request)

    hub.http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    out = await _ask(s, to_user_id=str(s.alice.id))
    assert clicked and both.waiting_on["kind"] == "ship"
    assert out.get("code") and "skipped" not in out, out
    *_, card = await _questions(s)
    assert card.code == out["code"] and card.id != both.id
    assert card.assignee_user_id == s.alice.id and card.ask["to_user_id"] == str(s.alice.id)
    assert card.status == "todo" and card.waiting_on is None
    assert "exact" not in card.ask["merge"]
    assert await _asks_in_the_group(s, card)
