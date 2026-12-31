"""合并后发第一个环境不用再点（见 `carry._straight`）；别的发布已经带上去的，发布卡自动收掉。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.db.models import RepoGate, WorkTask, WorkTaskEvent
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import github_hooks
from tests.fakes.github import MERGED
from tests.integration.test_work_task_card_checks import _platform_reads
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import PROD, SAND, Case, _stages
from tests.integration.test_work_task_ship_repos import (
    _commit,
    _is_merged,
    _question,
    _repos,
    _tool,
)

OLD = "e" * 40
REPO = "https://github.com/o/r"
TO_SAND = {"release_repo": REPO, "release_env": "sand", "touches_money": False}


async def _by_hand(
    db_session, monkeypatch: pytest.MonkeyPatch, releases: list[dict[str, Any]], who: str = "bob-gh"
) -> Case:
    """bob 自己在 GitHub 上合并了，主干构建也过了。"""
    case, _ = await _repos(db_session, monkeypatch, releases)
    _platform_reads(monkeypatch, case)
    case.bob.github_login = "bob-gh"
    case.alice.github_login = "alice-gh"
    _is_merged(case.github)
    case.github.pr.update(merged_by={"login": who}, merged_at="2026-12-01T00:00:00Z")
    # 那里现在跑着 OLD，这次只带上 #7。
    case.github.start("promote.yml")
    case.github.finish(42, sha=OLD, tag="v1")
    case.github.older.add(OLD)
    only_this = [_commit(MERGED, OLD, "改接口 (#7)")]
    for head in ("main", MERGED):
        case.github.compared[f"{OLD}...{head}"] = {"total_commits": 1, "commits": only_this}
    await db_session.commit()
    return case


async def test_first_environment_follows_the_merge(db_session, monkeypatch: pytest.MonkeyPatch):
    """他自己合并的、不涉及钱和表结构：第一个环境直接发，算他的；发正式照常问他。"""
    case = await _by_hand(db_session, monkeypatch, [SAND, PROD])
    out = await _tool(case, TO_SAND)
    assert out["skipped"] == "approved" and "合并后直接发到 sand" in out["next"], out
    question = await _question(case, out)
    assert question.ask is None and question.assignee_user_id == case.bob.id
    await case.tick()
    assert len(case.github.sent("/promote.yml/dispatches")) == 1
    case.github.finish(43)
    await case.tick(10)
    assert question.status == "done" and _stages(case.row)[-1] == "merged"
    noted = await db_session.scalar(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id == question.id,
            WorkTaskEvent.agent_detail.has_key("straight"),
        )
    )
    assert noted["straight"] == [f"o/r@{MERGED}"]
    assert "no_money" not in str(noted)

    asked = await _question(case, await _tool(case, {**TO_SAND, "release_env": "prod"}))
    assert asked.status == "todo" and asked.ask["release"]["env"] == "prod"
    assert case.github.sent("/prod.yml/dispatches") == []


async def test_only_once_for_each_merge(db_session, monkeypatch: pytest.MonkeyPatch):
    """发了没成：再发要他点，不会自己一遍遍重发。"""
    case = await _by_hand(db_session, monkeypatch, [SAND, PROD])
    assert (await _tool(case, TO_SAND))["skipped"] == "approved"
    await case.tick()
    case.github.fail(43, "deploy", "timeout")
    await case.tick(10)
    question = await _question(case, await _tool(case, TO_SAND))
    assert question.status == "todo" and "no_money" not in question.ask["release"]


@pytest.mark.parametrize("why", ["money", "unsaid", "tables", "unread", "stranger", "only one"])
async def test_still_asks_when_it_is_not_plain(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str
):
    releases = [SAND] if why == "only one" else [SAND, PROD]
    who = {"stranger": "nobody"}.get(why, "bob-gh")
    case = await _by_hand(db_session, monkeypatch, releases, who)
    if why == "tables":
        case.github.files[7] = ["migrations/versions/0009_add.py"]
    if why == "unread":
        case.github.files[7] = None
    said = {"money": {"touches_money": True}, "unsaid": {"touches_money": None}}.get(why, {})
    args = {k: v for k, v in {**TO_SAND, **said}.items() if v is not None}
    question = await _question(case, await _tool(case, args))
    assert question.status == "todo" and question.ask["release"]["env"] == "sand"
    await case.tick()
    assert case.github.sent("/dispatches") == []


async def test_someone_who_may_not_release_does_not_count(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """合并的人不在放行人里：照常问放行人。"""
    case = await _by_hand(db_session, monkeypatch, [SAND, PROD], "alice-gh")
    question = await _question(case, await _tool(case, TO_SAND))
    assert question.status == "todo" and question.assignee_user_id == case.bob.id


async def test_merge_only_is_asked_again(db_session, monkeypatch: pytest.MonkeyPatch):
    """卡上写着合并并发布、他选了只合并：发第一个环境照常问。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND, PROD])
    _platform_reads(monkeypatch, case)
    await case.approve(MERGE_CARD, "merge_ok")
    await case.tick()
    question = await _question(case, await _tool(case, TO_SAND))
    assert question.status == "todo"


# ---- 线上已经包含：自动收卡 --------------------------------------------------------------------


async def _finished(case: Case, workflow: str, head: str = MERGED) -> None:
    """GitHub 通知：别人的一次发布跑完了，发的是 `head`。"""
    payload = {
        "action": "completed",
        "repository": {"full_name": "o/r"},
        "workflow_run": {
            "id": 91,
            "name": workflow,
            "status": "completed",
            "conclusion": "success",
            "html_url": f"{REPO}/actions/runs/91",
            "head_sha": head,
            "event": "push",
            "pull_requests": [],
        },
    }
    trimmed = github_hooks.trim("workflow_run", payload)
    assert trimmed is not None
    case.db.add(
        github_hooks.GithubWebhookEvent(delivery_id="d-91", received_at=utcnow(), **trimmed)
    )
    await case.db.commit()
    cfg = github_hooks.Config(deploy={"*": {"sand": "to sand", "prod": "to prod"}})
    await github_hooks.tick(case.db, utcnow(), cfg)
    await case.db.commit()


async def _waiting(case: Case, args: dict[str, Any]) -> WorkTask:
    question = await _question(case, await _tool(case, args))
    assert question.status == "todo"
    return question


async def test_release_card_closes_once_it_is_online(db_session, monkeypatch: pytest.MonkeyPatch):
    """问正式的卡还没点，别人的发布已经把这次的改动带上去了：收掉，结果只交回一次。"""
    case = await _by_hand(db_session, monkeypatch, [SAND])
    question = await _waiting(case, {"release_repo": REPO, "release_env": "sand"})
    await _finished(case, "to sand")
    await db_session.refresh(question)
    assert question.status == "done" and question.ask is None
    assert "已经把这次的改动带到 sand" in question.summary
    note = await case.note()
    assert question.code in note and "不用再点" in note and "平台收到 GitHub 通知" not in note
    await case.tick()
    assert case.github.sent("/dispatches") == []


@pytest.mark.parametrize("why", ["other env", "one of two", "older"])
async def test_release_card_stays_when_not_everything_is_online(
    db_session, monkeypatch: pytest.MonkeyPatch, why: str
):
    case = await _by_hand(db_session, monkeypatch, [SAND, PROD])
    args: dict[str, Any] = {"release_repo": REPO, "release_env": "sand"}
    if why == "one of two":
        case.github.others["o/web"]._merge()
        args["more"] = [{"release_repo": "https://github.com/o/web", "release_env": "sand"}]
    question = await _waiting(case, args)
    head = "9" * 40 if why == "older" else MERGED
    await _finished(case, "to prod" if why == "other env" else "to sand", head)
    await db_session.refresh(question)
    assert question.status == "todo" and question.ask["release"]["env"] == "sand"


async def test_gate_without_releases_is_untouched(db_session, monkeypatch: pytest.MonkeyPatch):
    """没登记发布步骤的仓库没有第一个环境可直接发。"""
    case = await _by_hand(db_session, monkeypatch, [SAND, PROD])
    (await db_session.get(RepoGate, "o/r")).releases = []
    await db_session.commit()
    out = await _tool(case, TO_SAND)
    assert out.get("skipped") != "approved"
