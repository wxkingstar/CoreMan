"""同意之后情况变了：主干构建坏了、要上线的多了，不拿旧的同意去做；指定了版本的同意一直算数。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.work_tasks import cards, delivery
from tests.fakes.github import MERGED, TAG
from tests.integration.test_work_task_carry import _again
from tests.integration.test_work_task_delivery import PR
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import MERGE_CARD, RELEASE_CARD, _click
from tests.integration.test_work_task_ship_github import PROD, SAND, Case, _case, _push
from tests.integration.test_work_task_ship_scope import (
    PROD_CARD,
    RED,
    _on_main,
    _other,
    _shipping,
)

REPO, LATER_PR = "https://github.com/o/r", "https://github.com/o/r/pull/9"
BROKEN = "主干构建没过：image（https://ci.example.com/1）"


# ---- 主干构建 --------------------------------------------------------------------------------


async def _live_on_sand(case: Case) -> None:
    await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    case.github.finish(43)
    await case.tick(10)


async def test_a_build_that_broke_since_he_agreed_is_shown_before_going_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式发布因为别的原因没成、期间主干构建坏了：发新卡写明，不拿之前的同意把坏的发上去。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    await case.approve(PROD_CARD, "release_ok")
    await case.tick(10)
    case.github.fail(44, "Migrate", "lock timeout")
    await case.tick(10)
    assert "沿用这次的同意" in await case.note()
    sent = len(case.github.sent("/dispatches"))

    case.github.pushes = [_push(**RED)]
    out, question = await _again(case, PROD_CARD)
    assert "skipped" not in out and question is not None and question.ask is not None, out
    assert BROKEN in str(cards.ask_elements(question, question.ask))
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == sent


async def test_a_broken_build_he_already_saw_is_not_asked_about_twice(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """卡上写明构建没过、他点了照发，流程没成：构建还是那样，接着发，不再问一次。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    case.github.pushes = [_push(**RED)]
    first = await case.ask(PROD_CARD)
    assert BROKEN in str(cards.ask_elements(first, first.ask))
    await _click(db_session, first, case.bob, "release_ok")
    await case.tick(10)
    case.github.fail(44, "Migrate", "lock timeout")
    await case.tick(10)
    out, question = await _again(case, PROD_CARD)
    assert out["skipped"] == "approved" and question is not None, out
    await case.tick(10)
    case.github.finish(45)
    await case.tick(10)
    assert question.status == "done" and case.row.delivery["stage"] == "released"


async def test_another_build_breaking_is_shown_even_if_he_accepted_the_first(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """他看过、认了的是镜像构建没过；后来坏的是别的一项，他没看过：发新卡写明是哪一项。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    case.github.pushes = [_push(**RED)]
    await case.approve(PROD_CARD, "release_ok")
    await case.tick(10)
    case.github.fail(44, "Migrate", "lock timeout")
    await case.tick(10)
    sent = len(case.github.sent("/dispatches"))

    case.github.pushes = [_push(**RED), _push(**{**RED, "id": 2, "name": "schema"})]
    out, question = await _again(case, PROD_CARD)
    assert "skipped" not in out and question is not None and question.ask is not None, out
    assert "schema（https://ci.example.com/1）" in str(cards.ask_elements(question, question.ask))
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == sent


# ---- 合并后要上线的多了 ----------------------------------------------------------------------


@pytest.mark.parametrize("whose", ["another task", "nobody's"])
async def test_more_going_live_with_the_merge_needs_a_new_look(
    db_session, monkeypatch: pytest.MonkeyPatch, whose: str
):
    """同意了「合并并上线」、因为冲突没合成，期间主干上多了一个 PR：是别的任务里没人同意上线的，先发
    新卡，不先合并进去；没有任务管着、人自己合的照样沿用。"""
    case = await _shipping(db_session, monkeypatch)
    case.github.pr["mergeable_state"] = "dirty"
    first = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert first.status == "done" and "冲突" in first.summary
    case.github.pr["mergeable_state"] = "clean"
    _on_main(case, 5)
    if whose == "another task":
        await _other(case)
    out, question = await _again(case, MERGE_CARD)
    assert question is not None
    await case.tick()
    if whose == "nobody's":
        assert out["skipped"] == "approved" and case.github.pr["merged"]
        return
    assert "skipped" not in out and question.ask is not None, out
    listed = [pr["number"] for pr in question.ask["merge"]["release"]["plan"]["prs"]]
    assert 5 in listed
    assert not case.github.pr["merged"] and case.github.sent("/dispatches") == []


# ---- 指定了版本的同意 ------------------------------------------------------------------------


async def _merged_later(case: Case) -> None:
    """这个仓库之后又合并了这件事的另一个 PR。"""
    delivery.set_merge(case.row, LATER_PR, "d" * 40)
    await case.db.commit()


async def _record(case: Case, env: str) -> dict[str, Any]:
    """员工把批准发布记下来：平台要查得到他在卡上点过的同意。"""
    return await _use(
        case.db,
        case.row,
        case.lead,
        case.turn,
        "record_stage",
        {
            "stage": "release_approved",
            "url": REPO,
            "release_env": env,
            "approver_id": str(case.bob.id),
        },
    )


async def test_agreeing_to_one_environment_is_not_agreeing_to_the_next(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """同意发到前一个环境，不能记成已经批准发正式。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    refused = await _record(case, "prod")
    assert "没有查到" in refused["message"], refused
    await case.approve(PROD_CARD, "release_ok")
    assert (await _record(case, "prod")).get("ok")


@pytest.mark.parametrize("tag", ["", TAG])
async def test_a_named_version_stays_approved_when_more_is_merged(
    db_session, monkeypatch: pytest.MonkeyPatch, tag: str
):
    """卡上写明了版本的，之后又合并的本来就不在里面，同意照样算数；没写版本的要重新问。"""
    case = await _case(db_session, monkeypatch, [])
    delivery.set_merge(case.row, PR, MERGED)
    await db_session.commit()
    await case.approve({**RELEASE_CARD, **({"release_tag": tag} if tag else {})}, "release_ok")
    assert (await _record(case, "production"))["ok"]
    await _merged_later(case)
    recorded = await _record(case, "production")
    if tag:
        assert recorded.get("ok"), recorded
        assert case.row.delivery["history"][-1]["approver"] == "bob"
    else:
        assert "没有查到" in recorded["message"]


async def test_what_was_checked_on_the_earlier_environment_stays_approved(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """正式环境发的是前一个环境验过的那次，发布记录里没写版本号也一样：之后又合并的还没到那里。"""
    case = await _shipping(db_session, monkeypatch, [SAND, PROD])
    await _live_on_sand(case)
    data = dict(case.row.delivery)
    data["deployments"] = [
        {k: v for k, v in entry.items() if k != "tag"} for entry in data["deployments"]
    ]
    case.row.delivery = data
    await db_session.commit()
    question = await case.ask(PROD_CARD)
    release = question.ask["release"]
    assert "tag" not in release and release["before"] == "sand"
    await _click(db_session, question, case.bob, "release_ok")
    await _merged_later(case)
    recorded = await _record(case, "prod")
    assert recorded.get("ok"), recorded
