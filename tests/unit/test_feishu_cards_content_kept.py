"""回复太长、块太大、编译出错时，换个样子发出去，但一字一行都不能少。"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

import coreman.core.feishu_cards.compile as compile_module
from coreman.core.feishu_cards.compile import (
    MAX_CARD_BYTES,
    Compiled,
    compile_reply,
    simple_cards,
)
from coreman.core.feishu_cards.sanitize import validate_card
from coreman.core.feishu_cards.thinking import thinking_panel


def size(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode())


def elements(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for card in cards for e in card["body"]["elements"]]


def markdown_of(cards: list[dict[str, Any]]) -> str:
    return "\n".join(e["content"] for e in elements(cards) if e["tag"] == "markdown")


def bare(text: str) -> str:
    """去掉空白和代码围栏：切开时会在每一片前后补围栏，只比内容。"""
    return re.sub(r"\s+", "", re.sub(r"```\w*", "", text))


def assert_sendable(cards: list[dict[str, Any]]) -> None:
    for card in cards:
        assert validate_card(card) == []
        assert size(card) <= MAX_CARD_BYTES


def block(kind: str, data: Any) -> str:
    return f"```card:{kind}\n{json.dumps(data, ensure_ascii=False)}\n```"


# ---------------------------------------------------------------- 超长正文


CODE = "\n".join(f"line_{i} = {i}" for i in range(3000))
# 没有换行的长段落只能按字数硬切。
UNBROKEN = "".join(f"第{i}句话没有换行。" for i in range(2000))
LONG_REPLY = f"先看脚本：\n```python\n{CODE}\n```\n脚本后面紧跟的话。\n\n{UNBROKEN}\n\n最后一句。"


def test_long_code_and_unbroken_paragraph_are_split_without_losing_a_word() -> None:
    compiled = compile_reply(LONG_REPLY)
    assert compiled.problems == [] and len(compiled.cards) > 1
    assert_sendable(compiled.cards)
    assert bare(markdown_of(compiled.cards)) == bare(LONG_REPLY)
    # 单张卡被拒时改发的文字版，拼起来也是全文。
    assert bare("\n".join(compiled.texts)) == bare(LONG_REPLY)


def test_simple_cards_keep_every_word_of_a_long_reply() -> None:
    cards = simple_cards(LONG_REPLY)
    assert len(cards) > 1
    assert_sendable(cards)
    assert bare(markdown_of(cards)) == bare(LONG_REPLY)


def test_long_code_without_a_closing_fence_keeps_its_last_line() -> None:
    # 模型写到一半停下时代码块没有收尾，最后一行是内容，不能当成围栏去掉。
    text = f"```python\n{CODE}"
    cards = simple_cards(text)
    assert len(cards) > 1
    assert_sendable(cards)
    assert bare(markdown_of(cards)) == bare(text)


# ---------------------------------------------------------------- 一张卡装不下的块


def test_oversized_details_become_plain_text_with_every_line() -> None:
    lines = [f"第 {i} 行日志 status=ok" for i in range(1500)]
    compiled = compile_reply(
        "日志如下：\n\n" + block("details", {"title": "完整日志", "text": "\n".join(lines)})
    )
    assert compiled.problems == [] and len(compiled.cards) > 1
    assert_sendable(compiled.cards)
    shown = markdown_of(compiled.cards)
    assert "完整日志" in shown
    assert re.findall(r"第 \d+ 行日志 status=ok", shown) == lines


def test_columns_with_too_many_components_become_plain_text() -> None:
    # 体积很小，但两栏加起来有 300 个组件，超过飞书单卡上限，又不能把一行两栏拆到两张卡。
    cols = [
        [{"type": "note", "text": f"{side}{i}。"} for i in range(50)] for side in ("左栏", "右栏")
    ]
    compiled = compile_reply(block("columns", {"columns": cols}))
    assert compiled.problems == []
    assert_sendable(compiled.cards)
    shown = markdown_of(compiled.cards)
    for side in ("左栏", "右栏"):
        assert re.findall(rf"{side}(\d+)。", shown) == [str(i) for i in range(50)]


def test_split_table_keeps_every_row_once_and_in_order() -> None:
    wide = " | ".join(["很长的单元格内容" * 3] * 6)
    head = "| 名称 | " + " | ".join(f"列{i}" for i in range(6)) + " |\n|" + "---|" * 7
    rows = "\n".join(f"| 行{i} | {wide} |" for i in range(300))
    compiled = compile_reply(f"{head}\n{rows}")
    assert compiled.problems == []
    assert_sendable(compiled.cards)
    tables = [e for e in elements(compiled.cards) if e["tag"] == "table"]
    assert len(tables) > 1
    wanted = [f"行{i}" for i in range(300)]
    first = tables[0]["columns"][0]["name"]
    assert [row[first] for table in tables for row in table["rows"]] == wanted
    # 每一张都要看得出各列是什么。
    assert [c["display_name"] for c in tables[0]["columns"]] == [
        "名称",
        *(f"列{i}" for i in range(6)),
    ]
    assert all(t["columns"] == tables[0]["columns"] for t in tables)
    # 每页十行，行数不到十行的按实际行数。
    assert [t["page_size"] for t in tables] == [min(10, len(t["rows"])) for t in tables]
    # 某一张被拒时改发文字，文字版同样带表头、不缺行。
    assert len(compiled.texts) == len(tables)
    assert all(text.startswith("| 名称 | 列0 |") for text in compiled.texts)
    assert re.findall(r"^\| (行\d+) \|", "\n".join(compiled.texts), re.M) == wanted


# ---------------------------------------------------------------- 被拒时改发的文字版


def test_fallback_text_keeps_tables_images_and_rules() -> None:
    rows = "\n".join(f"| 项{i} | {i}\\|{i * 2} |" for i in range(8))
    urls = [f"https://example.com/{name}.png" for name in "abc"]
    text = (
        f"前文。\n\n| 指标 | 本周 |\n|---|---|\n{rows}\n\n---\n\n![包]({urls[0]})\n\n"
        f"中间。\n\n![]({urls[1]})\n\n![]({urls[2]})\n\n结尾。"
    )
    compiled = compile_reply(
        text, images={url: f"img_v3_{name}" for url, name in zip(urls, "abc", strict=True)}
    )
    assert compiled.problems == []
    # 先确认这些内容在卡片里确实是单独的组件，不在正文组件里。
    kinds = [e["tag"] for e in elements(compiled.cards)]
    assert kinds == ["markdown", "table", "hr", "img", "markdown", "img_combination", "markdown"]
    assert compiled.texts == [
        "\n\n".join(
            [
                "前文。",
                # 单元格里的竖线要转义，否则改发出去列就错位了。
                "\n".join(
                    [
                        "| 指标 | 本周 |",
                        "|---|---|",
                        *(f"| 项{i} | {i}\\|{i * 2} |" for i in range(8)),
                    ]
                ),
                "---",
                "![包](img_v3_a)",
                "中间。",
                "![](img_v3_b)",
                "![](img_v3_c)",
                "结尾。",
            ]
        )
    ]


def test_table_inside_details_stays_readable() -> None:
    table = "| 渠道 | 销量 |\n|---|---|\n| 线上 | 6 |\n| 线下 | 4 |"
    compiled = compile_reply(block("details", {"title": "明细", "text": f"说明\n\n{table}"}))
    assert compiled.problems == []
    [panel] = elements(compiled.cards)
    shown = "\n".join(e["content"] for e in panel["elements"])
    # 折叠面板里放不了表格组件，得写成文字表格，表头和每一行都在。
    for line in ("| 渠道 | 销量 |", "| 线上 | 6 |", "| 线下 | 4 |"):
        assert line in shown


def test_second_header_block_is_shown_in_the_body() -> None:
    compiled = compile_reply(
        "\n\n".join(
            [
                block("header", {"title": "第一部分", "subtitle": "上午"}),
                "前半段正文。",
                block("header", {"title": "第二部分", "subtitle": "下午"}),
                "后半段正文。",
            ]
        )
    )
    assert compiled.problems == []
    [card] = compiled.cards
    assert card["header"]["title"]["content"] == "第一部分"
    shown = markdown_of([card])
    assert "第一部分" not in shown
    order = [shown.index(t) for t in ("前半段正文。", "第二部分", "下午", "后半段正文。")]
    assert order == sorted(order)
    # 文字版没有标题栏，第一个标题写在最前面。
    assert compiled.texts[0].startswith("**第一部分**\n\n")
    assert "第二部分" in compiled.texts[0] and "下午" in compiled.texts[0]


# ---------------------------------------------------------------- 编译器自身出错


def test_compiler_crash_still_returns_the_whole_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Compiled:
        raise RuntimeError("compiler bug")

    monkeypatch.setattr(compile_module, "_compile", broken)
    reply = f"结论。\n\n{block('kpi', [{'label': '订单', 'value': '97'}])}\n\n{UNBROKEN}"
    compiled = compile_reply(reply, prefix=[thinking_panel("步骤")], summary="预览文字")
    # 调用方据此知道这不是一张正常编译出来的卡。
    assert compiled.problems == ["compile_failed: RuntimeError"]
    assert len(compiled.cards) > 1
    assert_sendable(compiled.cards)
    panel, *body = elements(compiled.cards)
    assert panel["tag"] == "collapsible_panel" and {e["tag"] for e in body} == {"markdown"}
    assert compiled.summary == "预览文字"
    assert compiled.cards[0]["config"]["summary"] == {"content": "预览文字"}
    for shown in (markdown_of(compiled.cards), "\n".join(compiled.texts)):
        assert "订单" in shown and "97" in shown and "```card" not in shown
        assert bare(shown).startswith("结论。") and bare(shown).endswith(bare(UNBROKEN))
