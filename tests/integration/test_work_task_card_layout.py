"""进展卡的排版：先看到要定的事、走到哪一步、哪些没测到，长的背景和其他进展收起来。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.db.models import WorkTask
from coreman.core.feishu_cards import style
from coreman.core.work_tasks import cards, delivery, merge_review, progress
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import SAND
from tests.integration.test_work_task_ship_repos import (
    BOTH,
    WEB_ITEM,
    _question,
    _repos,
    _tool,
)

SAID = {"changes": "缩短登录页文案，只改文字", "untested": "真机和 Safari"}


@pytest.mark.parametrize(
    ("done", "total", "bar"),
    [
        (0, 0, "□□□□□□□□"),
        (1, 3, "■■■□□□□□"),
        (652, 660, "■■■■■■■□"),
        (660, 660, "■■■■■■■■"),
    ],
)
def test_the_bar_is_full_only_when_everything_is_done(done: int, total: int, bar: str):
    assert progress._bar(done, total) == bar


def _dev(*history: tuple[str, str]) -> WorkTask:
    entries = [
        {"stage": stage, "at": f"2026-12-0{n}T00:00:00+00:00", "url": url}
        for n, (stage, url) in enumerate(history, start=1)
    ]
    return WorkTask(
        goal_kind="development",
        delivery={"stage": entries[-1]["stage"], "history": entries} if entries else None,
    )


FIRST, SECOND = (f"https://github.com/o/r/pull/{n}" for n in (1, 2))


@pytest.mark.parametrize(
    ("history", "ask", "at"),
    [
        ([], None, 0),
        ([("pr_open", FIRST)], None, 1),
        ([("pr_open", FIRST), ("accepted", FIRST)], None, 3),
        ([("pr_open", FIRST), ("merged", FIRST), ("released", "")], None, 5),
        # 上一批上线之后又开了 PR：按开着的算，不停在「已上线」。
        ([("pr_open", FIRST), ("merged", FIRST), ("pr_open", SECOND), ("released", "")], None, 1),
        # 正在问人的以问的事为准。
        ([("pr_open", FIRST), ("merged", FIRST), ("released", "")], {"merge": {}}, 5),
        ([("released", "")], {"merge": {"pr_url": SECOND}}, 3),
        ([("released", "")], {"release": {"env": "prod"}}, 4),
        ([("released", "")], {"acceptance": {}}, 2),
    ],
)
def test_the_stage_follows_the_batch_in_hand(history, ask, at):
    assert delivery.segment(_dev(*history), ask) == at


def test_the_stage_bar_marks_past_current_and_next():
    bar = progress.stage_bar(_dev(("released", "")), {"merge": {"pr_url": SECOND}}, held=True)
    colors = [column["background_style"] for column in bar["columns"]]
    assert colors == ["green-100"] * 3 + ["orange-100", style.STAGE_NEXT]
    assert progress.stage_bar(WorkTask(goal_kind="general"), None, held=False) is None


def test_the_header_says_what_it_waits_for():
    merge, release = {"merge": {"pr_url": FIRST}}, {"release": {"env": "prod"}}
    assert progress._waits_for([merge, merge]) == "等批准合并"
    assert progress._waits_for([release]) == "等批准发布"
    assert progress._waits_for([{"acceptance": {}}]) == "等验收"
    assert progress._waits_for([merge, release]) == progress._waits_for([{}]) == "等人处理"
    assert progress._waiting_tag(["甲"])["text"]["content"] == "等甲"
    assert progress._waiting_tag(["甲", "乙"])["text"]["content"] == "等甲等 2 人"


def _rendered(card: dict[str, Any]) -> list[str]:
    return [str(element) for element in card["body"]["elements"]]


def _at(blocks: list[str], text: str) -> int:
    return next(i for i, block in enumerate(blocks) if text in block)


async def test_a_merge_card_leads_with_the_decision(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    case.row.summary = "修完两个站点的问题"
    long = "验收、检查和退回办法。" * 60
    both = {**BOTH, **SAID, "context": long, "more": [{**WEB_ITEM, **SAID}]}
    question = await _question(case, await _tool(case, both))
    first, second = merge_review.each(question.ask["merge"])
    assert {key: first[key] for key in SAID} == {key: second[key] for key in SAID} == SAID

    shown = await progress.render(db_session, case.row, "https://coreman.example.com")
    assert shown is not None
    # 阶段条的自定义底色要在卡上声明，否则飞书不认。
    assert style.STAGE_NEXT in shown.card["config"]["style"]["color"]
    header, blocks = shown.card["header"], _rendered(shown.card)
    assert header["subtitle"]["content"].startswith("等批准合并")
    assert header["text_tag_list"][0]["text"]["content"].startswith("等")
    order = [
        _at(blocks, "**现在要你定**"),
        _at(blocks, progress.STAGES_ID),
        _at(blocks, "**1. 缩短登录页文案，只改文字**"),
        _at(blocks, "**没测到**：真机和 Safari"),
        _at(blocks, long),
        _at(blocks, "merge_ok"),
        _at(blocks, "修完两个站点的问题"),
    ]
    assert order == sorted(order) and order[0] == 0
    panels = [e for e in shown.card["body"]["elements"] if e["tag"] == "collapsible_panel"]
    assert [panel["expanded"] for panel in panels] == [False, False]


async def test_without_the_two_lines_the_background_stays_open(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """只写了其中一句：背景里可能有别处没写的，不收起来。"""
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    card = {**MERGE_CARD, "changes": SAID["changes"], "context": "没测的写在这里。" * 60}
    question = await _question(case, await _tool(case, card))
    elements = cards.ask_elements(question, question.ask)
    (panel,) = [e for e in elements if e["tag"] == "collapsible_panel"]
    assert panel["expanded"] is True


async def test_the_two_lines_have_a_limit(db_session, monkeypatch: pytest.MonkeyPatch):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    out = await _tool(case, {**MERGE_CARD, "changes": "长" * 61})
    assert out["error"] == "invalid_arguments" and "changes 最多 60 字" in out["message"]


def test_untested_is_written_per_pr_unless_it_is_the_same():
    one = {"pr_url": FIRST, "untested": "真机"}
    two = {"pr_url": SECOND, "untested": "没有"}
    said = str(cards._untested([one, two]))
    assert "o/r#1：真机" in said or "r#1：真机" in said
    assert "没有" not in said
    assert "没测到的：没有" in str(cards._untested([two]))
    assert cards._untested([{"pr_url": FIRST}]) == []
    # 员工写的话不当 markdown 画。
    assert "<at" not in str(cards._untested([{**one, "untested": "<at id=all></at>"}]))
