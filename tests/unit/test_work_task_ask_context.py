"""问题卡的背景：卡片上是压成一行并截断的，任务页要拿到保留分行的全文。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import cards, merge_review, view
from coreman.core.work_tasks.service import make_ask

FULL = "这次变了什么：只合入了最新代码。\n只需复看：1）已取消；2）拒收保留作废记录。\n评审报告：https://files.example.com/r"


def _row(brief: str, context: str) -> WorkTask:
    ask = make_ask(kind="question", to_user_id=uuid.uuid4(), question="确认仍通过？", options=[])
    return WorkTask(
        code="T-1-Q1", title="问：确认仍通过？", brief=brief, ask={**ask, "context": context}
    )


def test_ask_out_carries_full_context_with_line_breaks() -> None:
    out = view.ask_out(
        _row(f"[问题]\n{FULL}", "这次变了什么：只合入了最新代码。 只需复看…"), {}, None
    )
    assert out is not None
    assert out["context"].endswith("…")
    assert out["context_full"] == FULL


def test_ask_out_has_no_full_context_without_question_brief() -> None:
    out = view.ask_out(_row("普通任务说明", "一句背景"), {}, None)
    assert out is not None and out["context_full"] == ""


def _card_context(row: WorkTask) -> list[dict]:
    return cards.context_elements(row, row.ask["context"])


def test_card_shows_full_short_context_with_line_breaks() -> None:
    blocks = _card_context(_row(f"[问题]\n{FULL}", "这次变了什么：只合入了最新代码。 只需复看…"))
    assert len(blocks) == 1 and blocks[0]["tag"] == "markdown"
    content = blocks[0]["content"]
    assert "…" not in content
    assert content.splitlines() == [
        "<font color='grey'>背景：这次变了什么：只合入了最新代码。</font>",
        "<font color='grey'>只需复看：1）已取消；2）拒收保留作废记录。</font>",
        "<font color='grey'>[#评审报告](https://files.example.com/r)</font>",
    ]


def test_card_puts_long_context_in_expanded_panel_without_clipping() -> None:
    long = "\n".join(
        f"{n}. 场景 {n}：https://www.example.com/case/{n} —— 说明" * 3 for n in range(1, 8)
    )
    assert 300 < len(long) <= 1200
    (panel,) = _card_context(_row(f"[问题]\n{long}", long[:299] + "…"))
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is True
    content = panel["elements"][0]["content"]
    assert "…" not in content
    assert content.count("https://www.example.com/case/") == 21
    assert content.count("[#场景 7](https://www.example.com/case/7)") == 1


def test_card_folds_and_points_to_task_page_when_context_is_huge() -> None:
    huge = "很长的背景。" * 600
    (panel,) = _card_context(_row(f"[问题]\n{huge}", huge[:299] + "…"))
    assert panel["expanded"] is False
    assert len(panel["elements"][0]["content"]) <= 2001
    assert "全文见任务页" in panel["header"]["title"]["content"]


def test_card_falls_back_to_clipped_context_for_old_rows() -> None:
    (block,) = _card_context(_row("普通任务说明", "一句背景"))
    assert block["content"] == "<font color='grey'>背景：一句背景</font>"


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        (
            "先看：买家页 https://a.example.com/x?a=1&b=2",
            "先看：[#买家页](https://a.example.com/x?a=1&b=2)",
        ),
        (
            "新商品：https://a.example.com/1；原商品: https://a.example.com/2。",
            "[#新商品](https://a.example.com/1)；[#原商品](https://a.example.com/2)。",
        ),
        ("1. https://a.example.com/1", "1. [#链接](https://a.example.com/1)"),
        ("2. 样品 A：https://a.example.com/1", "2. [#样品 A](https://a.example.com/1)"),
        ("打开 https://a.example.com/1 ，应看到", "打开 [#链接](https://a.example.com/1) ，应看到"),
        (
            "新商品（样品 E）：https://a.example.com/1",
            "[#新商品（样品 E）](https://a.example.com/1)",
        ),
        ("商品页（https://a.example.com/1）", "商品页（[#链接](https://a.example.com/1)）"),
        ("**预览**：https://a.example.com/1.", "**预览**：[#链接](https://a.example.com/1)."),
        ("报告 <https://a.example.com/1>", "[#报告](https://a.example.com/1)"),
        (
            "报告 [https://a.example.com/1](https://a.example.com/1)",
            "[#报告](https://a.example.com/1)",
        ),
        ("词条 https://a.example.com/x_(y)", "[#词条](https://a.example.com/x_(y))"),
        ("[文字](https://a.example.com/1)", "[文字](https://a.example.com/1)"),
        ("`curl https://a.example.com/1`", "`curl https://a.example.com/1`"),
        ("<a href='https://a.example.com/1'>看</a>", "<a href='https://a.example.com/1'>看</a>"),
    ],
)
def test_long_addresses_become_titled_links(said: str, shown: str) -> None:
    assert cards.short_links(said) == shown


def test_lines_inside_a_list_item_stay_apart() -> None:
    said = (
        "看两处：\n先看第一处\n1. 自动建品\n新商品：https://a.example.com/1\n   应看到：标题一致\n"
        "2. 上架\n\n看完点通过"
    )
    (panel,) = cards.acceptance_elements(_row(f"[问题]\n{said}", ""), "")
    assert panel["elements"][0]["content"] == (
        "看两处：\n先看第一处\n1. 自动建品<br>[#新商品](https://a.example.com/1)<br>应看到：标题一致\n"
        "2. 上架\n\n看完点通过"
    )


def test_a_clipped_text_never_ends_with_half_a_link() -> None:
    said = "字" * (cards.WHOLE_CARD_MAX - 20) + "。报告：https://a.example.com/a/very/long/path"
    (panel,) = cards.acceptance_elements(_row(f"[问题]\n{said}", ""), "")
    assert "http" not in panel["elements"][0]["content"]


MERGE = {
    "pr_url": "https://github.com/o/web/pull/7",
    "title": "fix: links",
    "preview_url": "https://preview.example.com",
}
RELEASE = {"repo_url": "https://github.com/o/web", "owner": "o", "repo": "web", "env": "prod"}


@pytest.mark.parametrize("number", [0, 2])
@pytest.mark.parametrize(
    ("ship", "links"),
    [
        ({"merge": MERGE}, "**合并前请先看**：[fix: links]"),
        ({"merge": {**MERGE, "light": True, "patch": "+1"}}, "**合并前请先看**：[fix: links]"),
        ({"merge": merge_review.together([MERGE, MERGE])}, "**合并前请先看**：2 个 PR"),
        ({"release": RELEASE}, "**发布**：[o/web]"),
    ],
)
def test_merge_and_release_cards_say_what_changed_above_the_links(
    ship: dict[str, Any], links: str, number: int
) -> None:
    """合并卡、发布卡上也写着改了什么，在 PR、环境上面；只有这一题、和别的题在一张卡上都一样。"""
    row = _row(f"[问题]\n{FULL}", "这次变了什么：只合入了最新代码。 只需复看…")
    row.id, row.ask = 7, {**row.ask, **ship}
    texts = [str(e.get("content", "")) for e in cards.ask_elements(row, row.ask, number=number)]
    (said,) = [
        i for i, text in enumerate(texts) if "[#评审报告](https://files.example.com/r)" in text
    ]
    assert said < next(i for i, text in enumerate(texts) if text.startswith(links))
