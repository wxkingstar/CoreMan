"""登记了合并后手工生效的仓库：不发发布卡、不要人补点同意，核对生效后直接记已上线。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.db.models import RepoGate
from coreman.core.work_tasks import delivery
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_ship import MERGE_CARD, RELEASE_CARD
from tests.integration.test_work_task_ship_cards_only import REPO
from tests.integration.test_work_task_ship_github import PROD
from tests.integration.test_work_task_ship_repos import BOTH, WEB, _is_merged, _repos, _tool

DONE = {"stage": "released", "url": PR, "note": "维护者在 prod 执行，读回规则正确，页面正常"}


async def _hand(db_session, repo: str = "o/r") -> None:
    row = await db_session.get(RepoGate, repo)
    row.by_hand, row.releases = True, []
    await db_session.commit()


async def _case(db_session, monkeypatch: pytest.MonkeyPatch, web: list[dict[str, Any]]):
    case, github = await _repos(db_session, monkeypatch, [], web)
    await _hand(db_session)
    return case, github


async def _record(case: Any, **args: Any) -> dict[str, Any]:
    from tests.integration.test_work_task_patrol import _use

    return await _use(case.db, case.row, case.lead, case.turn, "record_stage", args)


async def _merge(case: Any, card: dict[str, Any]) -> None:
    from coreman.core.work_tasks import service
    from tests.integration.test_work_task_ship_repos import _question

    question = await _question(case, await _tool(case, card))
    option = question.ask["options"][0]["key"]
    await service.answer(case.db, question, case.bob, ask_id=question.ask["id"], option=option)
    await case.db.commit()
    await case.tick()


async def test_no_release_card_is_sent(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _case(db_session, monkeypatch, [])
    refused = await _tool(case, RELEASE_CARD)
    assert "合并后手工生效" in refused["message"] and "不发发布卡" in refused["message"]


async def test_applied_change_is_live_without_a_release_approval(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, web = await _case(db_session, monkeypatch, [])
    await _hand(db_session, "o/web")
    # 还没合并的不能记。
    early = await _record(case, **DONE)
    assert "合并了再记" in early["message"]

    await _merge(case, BOTH)
    assert "o/r、o/web 登记的是合并后手工生效" in await case.note()
    assert case.row.delivery["stage"] == "merged"

    unneeded = await _record(case, stage="release_approved", url=REPO)
    assert "不发发布卡" in unneeded["message"]
    vague = await _record(case, **{**DONE, "url": "https://files.example.com/check.html"})
    assert "url 填这个仓库合并的 PR" in vague["message"]
    silent = await _record(case, stage="released", url=PR)
    assert "note 写谁执行的" in silent["message"]

    # 两个仓库各记一次：都生效了整件事才算上线。
    first = await _record(case, **DONE)
    assert first["ok"] and "o/web 没有上线" in first["next"]
    assert not delivery.released(case.row) and "version" not in case.row.delivery
    assert (await _record(case, **{**DONE, "url": WEB}))["ok"]
    assert delivery.released(case.row)
    assert case.row.delivery["version"] == web.merged[:12]
    again = await _record(case, **DONE)
    assert "合并了再记" in again["message"]


async def test_the_other_repo_still_needs_its_release(db_session, monkeypatch: pytest.MonkeyPatch):
    """另一个仓库有发布流程：手工生效的先记了，整件事仍等它上线；它一上线就都算上线了。"""
    case, web = await _case(db_session, monkeypatch, [PROD])
    await _merge(case, BOTH)
    assert "o/web 没有上线" in (await _record(case, **DONE))["next"]
    assert not delivery.released(case.row)
    web.finish(42)
    await case.tick(10)
    assert delivery.released(case.row)


async def test_already_merged_pr_says_what_is_left(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _case(db_session, monkeypatch, [])
    _is_merged(case.github)
    out = await _tool(case, MERGE_CARD)
    assert out["skipped"] == "merged" and "o/r 登记的是合并后手工生效" in out["next"]
