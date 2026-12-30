"""进展卡的排版：先看到要定的事、走到哪一步、哪些没测到，长的背景和其他进展收起来。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.db.models import WorkTask
from coreman.core.feishu_cards import style
from coreman.core.work_tasks import cards, delivery, merge_review, progress, service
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
        _at(blocks, "merge_ok"),
        _at(blocks, long),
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


def test_untested_sits_with_its_own_pr():
    one = {"pr_url": FIRST, "preview_url": "https://a", **SAID}
    two = {"pr_url": SECOND, "preview_url": "https://b", "changes": "乙", "untested": "没有"}
    boxes = [e for e in cards._merges_elements([one, two]) if e["tag"] == "interactive_container"]
    first, second = (box["elements"][0]["content"] for box in boxes)
    assert "没测到**</font>：真机和 Safari" in first and FIRST in first
    assert "没测到的：没有" in second and SECOND in second
    assert "没测到**：真机" in str(cards._untested({"untested": "真机"}))
    assert cards._untested({"pr_url": FIRST}) == []
    # 员工写的话不当 markdown 画。
    assert "<at" not in str(cards._untested({"untested": "<at id=all></at>"}))


RELEASE = {
    "owner": "o",
    "repo": "api",
    "repo_url": "https://github.com/o/api",
    "env": "prod",
    "last": True,
    "tag": "abc-123",
    "plan": {
        "online": "old-1",
        "target": "abc-123",
        "count": 1,
        "prs": [{"number": 7, "title": "fix(mq): 空闲时不再报警", "url": f"{FIRST}7"}],
    },
}


def _ask(**more: Any) -> dict[str, Any]:
    options = [{"key": "release_ok", "label": "同意上线（正式环境）"}, dict(service.FORWARD)]
    return {"id": "a1", "kind": "question", "question": "发到正式吗", "options": options, **more}


def test_a_release_card_keeps_versions_and_background_under_the_buttons():
    row = WorkTask(id=1, code="T-1-Q1", brief="[问题]\n" + "服务会重启。" * 80)
    ask = _ask(release={**RELEASE, **SAID}, context="服务会重启", other=True)
    *shown, details = cards.ask_elements(row, ask)
    above = str(shown)
    assert "**改了什么**：缩短登录页文案" in above and "真机和 Safari" in above
    assert "abc-123" not in above and "old-1" not in above and "服务会重启" not in above
    # 标题里的 fix(mq): 看卡的人用不上。
    assert ") 空闲时不再报警" in above and "fix(mq)" not in above
    assert details["expanded"] is False
    assert all(word in str(details) for word in ("abc-123", "old-1", "服务会重启"))
    # 「该问别人」不和同意一样大。
    form = shown[-1]["elements"]
    aside = next(b for b in form if b["tag"] == "button" and b["type"] == "text")
    assert aside["text"]["content"] == "该问别人"

    # 没写那两句的照原样：版本和背景都看得到。
    plain = str(cards.ask_elements(row, _ask(release=RELEASE, context="服务会重启", other=True)))
    assert "abc-123" in plain and "'expanded': True" in plain


def test_acceptance_steps_are_one_line_each():
    row = WorkTask(id=1, code="T-1-Q1", brief="[问题]\n别的细节")
    checks = [
        {"open": "打开首页", "url": "https://a.example.com/x", "expect": "有入口"},
        {"open": "刷新", "expect": "还在"},
    ]
    ask = _ask(acceptance={}, context="别的细节", checks=checks, **SAID)
    *shown, details = cards.ask_elements(row, ask)
    assert "1. [打开首页](https://a.example.com/x) → 有入口\\n2. 刷新 → 还在" in str(shown)
    assert "别的细节" in str(details) and "别的细节" not in str(shown)


def test_the_roster_says_who_does_which():
    merge, release = {"merge": {"pr_url": FIRST}}, {"release": {"env": "prod"}}
    asks = [("甲", merge), ("乙", {"acceptance": {}}), ("甲", release)]
    assert progress._roster(asks) == "- 甲：第 1 件批准合并、第 3 件批准发布\n- 乙：第 2 件验收"


async def test_acceptance_checks_are_validated_and_kept(db_session, monkeypatch):
    case, _ = await _repos(db_session, monkeypatch, [SAND])
    checks = [{"open": "打开首页", "url": "https://a.example.com", "expect": "有入口"}]
    asked = {"acceptance": True, "prs": [MERGE_CARD["pr_url"]], "checks": checks, **SAID}
    bad = [{**checks[0], "url": "javascript:x"}]
    out = await _tool(case, {**asked, "checks": bad})
    assert out["error"] == "invalid_arguments" and "url" in out["message"]
    out = await _tool(case, {"checks": checks})
    assert "acceptance=true" in out["message"]
    question = await _question(case, await _tool(case, asked))
    assert question.ask["checks"] == checks
    assert {key: question.ask[key] for key in SAID} == SAID
