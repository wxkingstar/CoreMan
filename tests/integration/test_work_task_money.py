"""合并卡必须写明涉不涉及钱、价格、预约报价：涉及的只合并，上线另问一次。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.work_tasks import cards, merge_review, ship
from tests.integration.test_work_task_carry import SAND_CARD, _again
from tests.integration.test_work_task_ship import LIGHT_CARD, MERGE_CARD, _click
from tests.integration.test_work_task_ship_github import SAND, _case, _push, _stages
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    WEB_ITEM,
    _platform_reads,
    _question,
    _repos,
    _tool,
)

UNSAID = {key: value for key, value in MERGE_CARD.items() if key != "touches_money"}
YES = {"touches_money": True, "money_note": "报价单的运费改按重量算，影响新报价"}


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (UNSAID, "问合并必须写 touches_money"),
        ({**MERGE_CARD, "touches_money": "false"}, "问合并必须写 touches_money"),
        ({key: LIGHT_CARD[key] for key in ("pr_url", "light")}, "问合并必须写 touches_money"),
        ({**MERGE_CARD, "touches_money": True}, "要写 money_note"),
        ({**MERGE_CARD, **YES, "money_note": "长" * 101}, "money_note 最多 100 字"),
        # 每个 PR 各写各的，不沿用第一个的。
        (
            {**MERGE_CARD, "more": [{k: v for k, v in WEB_ITEM.items() if k != "touches_money"}]},
            "第 2 个：问合并必须写 touches_money",
        ),
    ],
)
async def test_every_merge_card_says_whether_money_is_involved(
    db_session, monkeypatch: pytest.MonkeyPatch, args: dict[str, Any], said: str
):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    out = await _tool(case, args)
    assert out["error"] == "invalid_arguments" and said in out["message"], out


async def test_money_is_merged_only_and_going_live_is_asked_again(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case = await _case(db_session, monkeypatch, [SAND])
    case.github.pushes = [_push()]
    question = await case.ask({**MERGE_CARD, **YES})
    options = [(o["key"], o["label"]) for o in question.ask["options"]]
    assert options[0] == ("merge_ok", "同意，只合并") and "ship_ok" not in dict(options)
    shown = str(cards.ask_elements(question, question.ask))
    assert "**涉及钱、价格**：报价单的运费改按重量算，影响新报价。这次只合并，上线另外问" in shown
    await _click(db_session, question, case.bob, "merge_ok")
    await case.tick()
    assert question.status == "done" and case.github.sent("/dispatches") == []
    assert _stages(case.row)[-1] == "merged"
    note = await case.note()
    assert "涉及钱、价格或预约报价，这次只合并" in note and "release_env=sand" in note
    # 上线要他再点一次，不沿用合并的同意。
    out, again = await _again(case, SAND_CARD)
    assert "skipped" not in out and again is not None
    await _click(db_session, again, case.bob, "release_ok")
    await case.tick(10)
    assert len(case.github.sent("/dispatches")) == 1


async def test_one_with_money_keeps_the_whole_card_from_going_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    both = {**BOTH, "more": [{**WEB_ITEM, **YES}]}
    question = await _question(case, await _tool(case, both))
    assert question.ask["options"][0]["label"] == "同意，只合并"
    first, second = merge_review.each(question.ask["merge"])
    assert (first["money"], second["money"]) == ("", YES["money_note"])
    assert first["held"]["why"] == second["held"]["why"] == "money"


@pytest.mark.parametrize("money", [False, True])
async def test_consent_given_before_money_was_mentioned_is_not_reused(
    db_session, monkeypatch: pytest.MonkeyPatch, money: bool
):
    """他同意「合并并上线」时卡上说不涉及钱（或以前的卡没写），这次说涉及：重新请他看；之后问上线，
    也不能拿那次连着上线的同意来用。"""
    case = await _case(db_session, monkeypatch, [SAND])
    _platform_reads(monkeypatch, case)
    case.github.pushes = [_push()]
    case.github.merge_reply = (405, {"message": "Base branch was modified"})
    question = await case.approve(MERGE_CARD, "ship_ok")
    for _ in range(12):
        await case.tick(300)
        if question.status == "done":
            break
    assert question.status == "done" and not case.github.pr["merged"]
    case.github.merge_reply = None
    if not money:
        out, _ = await _again(case, MERGE_CARD)
        assert out["skipped"] == "approved"
        return

    out, again = await _again(case, {**MERGE_CARD, **YES})
    assert "skipped" not in out and again is not None
    await _click(db_session, again, case.bob, "merge_ok")
    await case.tick(10)
    assert case.github.pr["merged"]
    out, release = await _again(case, SAND_CARD)
    assert "skipped" not in out and release is not None


def test_answers_on_a_money_card_say_the_release_was_not_agreed():
    release = {"repo_url": "https://github.com/o/r", "repo": "r", "env": "sand", "last": True}
    card = {"pr_url": "https://github.com/o/r/pull/7", "release": release}
    old = ship.answered({"chosen": "ship_ok", "merge": {**card, "migrations": []}})
    assert [(did, agreed) for did, _, agreed in old] == [("merge", True), ("release", True)]
    money = ship.answered({"chosen": "ship_ok", "merge": {**card, "money": "改报价"}})
    assert [(did, agreed) for did, _, agreed in money] == [("merge", True), ("release", False)]


async def test_a_card_sent_before_the_upgrade_is_still_the_same_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """升级前发出去、还没答的卡没写涉不涉及钱：同样的再问一次不重复发。"""
    case = await _case(db_session, monkeypatch, [SAND])
    question = await case.ask(MERGE_CARD)
    old = {key: value for key, value in question.ask["merge"].items() if key != "money"}
    question.ask = {**question.ask, "merge": old}
    await db_session.commit()
    out = await _tool(case, MERGE_CARD)
    assert out["skipped"] == "already_asked" and out["code"] == question.code
