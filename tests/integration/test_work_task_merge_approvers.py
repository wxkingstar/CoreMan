"""合并问谁、谁说了算：群里派出来的内部系统改动先问发起人；GitHub 上的批准只认放行名单里的人
新提交的评审、新发的 `/merge`。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from coreman.core.db.models import RepoGate, User, WorkTask
from coreman.core.systems_catalog import mcp_client
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks, ship
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    _event,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.test_work_task_group_create import BASE, _person
from tests.integration.test_work_task_ship import ISSUANCE, MERGE_CARD, _ask, _factory, _setup

REPO = "o/r"


async def _open(db_session, monkeypatch) -> SimpleNamespace:
    """平台能替人合并的一件事：alice 发起，bob 是技术负责人，carol 是只在放行名单里的人。"""
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )
    carol = await _person(db_session, "carol")
    for user in (alice, bob, carol):
        user.github_login = f"{user.login_name}-gh"
    await db_session.commit()
    return SimpleNamespace(
        db=db_session,
        lead=lead,
        turn=turn,
        row=row,
        gateway=gateway,
        alice=alice,
        bob=bob,
        carol=carol,
    )


async def _gate(s, kind: str, *approvers: User) -> None:
    s.db.add(RepoGate(repo=REPO, kind=kind, approvers=[user.id for user in approvers]))
    await s.db.commit()


async def _merge_card(s) -> WorkTask:
    return await _ask(s.db, s.row, s.lead, s.turn, s.bob, MERGE_CARD)


async def _reviewed(s, user: User, action: str = "submitted", state: str = "approved"):
    review = {
        "id": 21,
        "state": state,
        "commit_id": HEAD,
        "user": {"login": user.github_login, "type": "User"},
        "submitted_at": utcnow().isoformat(),
    }
    pr = {"number": 7, "html_url": PR}
    return await _github(
        s, "pull_request_review", {"action": action, "review": review, "pull_request": pr}
    )


async def _commented(s, user: User, action: str = "created"):
    comment = {
        "id": 11,
        "body": "/merge",
        "user": {"login": user.github_login, "type": "User"},
        "created_at": utcnow().isoformat(),
    }
    issue = {"number": 7, "pull_request": {"html_url": PR}}
    return await _github(s, "issue_comment", {"action": action, "issue": issue, "comment": comment})


async def _github(s, event: str, payload: dict[str, Any]):
    """GitHub 来一条通知，平台处理完，再做它手上该做的合并。返回那条通知怎么处理的。"""
    row = await _event(s.db, event, {"repository": {"full_name": REPO}, **payload})
    await github_hooks.tick(s.db, utcnow(), github_hooks.Config())
    await s.db.commit()
    await ship.tick(_factory(s.db), utcnow(), ISSUANCE, base_url=BASE)
    await s.db.refresh(s.row)
    return row


def _as_sent(question: WorkTask) -> dict[str, Any]:
    return {
        "status": question.status,
        "waiting_on": question.waiting_on,
        "asked": question.assignee_user_id,
        "ask": question.ask,
    }


async def _not_merged(s, question: WorkTask, sent: dict[str, Any]) -> None:
    """卡还在等人答，和发出时一样；没记批准，也没有合并。"""
    await s.db.refresh(question)
    assert question.ask is not None and _as_sent(question) == sent
    assert s.row.delivery["stage"] == "pr_open"
    assert s.gateway.calls == []


async def _merged_as(s, question: WorkTask, user: User) -> None:
    await s.db.refresh(question)
    assert question.status == "done" and question.assignee_user_id == user.id
    assert s.gateway.subjects == [user.login_name]
    assert s.row.delivery["stage"] == "merged"


@pytest.mark.parametrize("via", [_reviewed, _commented])
async def test_a_tech_owner_who_may_not_approve_cannot_do_it_on_github_either(
    db_session, monkeypatch: pytest.MonkeyPatch, via
):
    """仓库登记了只有 carol 能放行：技术负责人 bob 在 GitHub 上批准不算，卡接着等 carol。"""
    s = await _open(db_session, monkeypatch)
    await _gate(s, "external", s.carol)
    question = await _merge_card(s)
    assert question.ask["to_user_id"] == str(s.carol.id)
    sent = _as_sent(question)
    his = await via(s, s.bob)
    assert his.outcome == "approved: 0 card(s)"
    await _not_merged(s, question, sent)

    hers = await via(s, s.carol)
    assert hers.outcome == "approved: 1 card(s)"
    await _merged_as(s, question, s.carol)


@pytest.mark.parametrize(
    ("say", "action"),
    [
        # 收回自己说过的 /merge；别人改写放行人的旧评论（通知里的作者还是放行人）。
        (_commented, "deleted"),
        (_commented, "edited"),
        # 改写批准时写的话，不是又批准了一次。
        (_reviewed, "edited"),
    ],
)
async def test_changing_what_was_said_is_not_an_approval(
    db_session, monkeypatch: pytest.MonkeyPatch, say, action: str
):
    s = await _open(db_session, monkeypatch)
    question = await _merge_card(s)
    sent = _as_sent(question)
    event = await say(s, s.bob, action)
    assert event.processed_at is not None and event.outcome.startswith("ignored")
    await _not_merged(s, question, sent)
    # 他真的新说一次才算。
    await say(s, s.bob)
    await _merged_as(s, question, s.bob)


async def test_a_dismissed_review_is_not_an_approval(db_session, monkeypatch: pytest.MonkeyPatch):
    s = await _open(db_session, monkeypatch)
    question = await _merge_card(s)
    sent = _as_sent(question)
    event = await _reviewed(s, s.bob, "dismissed", "dismissed")
    assert event.processed_at is not None and event.outcome.startswith("ignored")
    await _not_merged(s, question, sent)


@pytest.mark.parametrize("listed", [True, False])
async def test_an_internal_change_sent_from_a_group_asks_whoever_wanted_it(
    db_session, monkeypatch: pytest.MonkeyPatch, listed: bool
):
    """没写负责人的事，驱动它的就是发起人：他在放行名单里就问他，不问排在前面、不了解这件事的人；
    不在才问名单里的第一位。"""
    s = await _open(db_session, monkeypatch)
    await _gate(s, "internal", s.carol, s.alice if listed else s.bob)
    s.row.owners = None
    assert s.row.requester_user_id == s.alice.id
    await s.db.commit()
    question = await _merge_card(s)
    asked = s.alice if listed else s.carol
    assert question.ask["to_user_id"] == str(asked.id)
    assert question.assignee_user_id == asked.id
