"""知识库检索：哪些内容给、可不可信、排在前面的是不是该看的那页。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from coreman.core.kb import registry, search, tools

NOW = datetime(2026, 12, 31, tzinfo=UTC)
RULES = search.Source(True, date(2026, 12, 1))
CHAT = search.Source(False, date(2026, 12, 20))
SOURCES = {1: RULES, 2: CHAT, 3: CHAT, 4: RULES}


def page(path: str, title: str, *lines: str, **over: object) -> search.RawPage:
    statements = []
    section, status = "", "current"
    for number, line in enumerate(lines):
        if line.startswith("## "):
            section = line
            status = "superseded" if "已变更" in line else "current"
            continue
        kind = "unconfirmed" if "（待确认）" in line else status
        statements.append(search.RawStatement(len(path) * 1000 + number, section, line, kind))
    values = {
        "topic": path.partition("/")[0],
        "summary": "",
        "allowed_words": frozenset(),
        **over,
    }
    return search.RawPage(path=path, title=title, updated_at=NOW, statements=statements, **values)  # type: ignore[arg-type]


def build(*pages: search.RawPage, words: tuple[str, ...] = ("薪资",)) -> search.Index:
    return search.Index(pages, SOURCES, words)


def texts(hits: list[search.Hit]) -> list[str]:
    return [line.text for hit in hits for line in hit.lines]


@pytest.mark.parametrize(
    ("text", "backed"),
    [
        ("- 甲（规则文档 甲，K-1）", True),
        ("- 甲（群聊 2026-12-20，K-2）", False),
        ("- 甲（T-1，K-2，规则文档 甲，K-1）", True),
        # 前半句有正式来源，后半句只有群聊：整句按仅供参考。
        ("- 甲（规则文档 甲，K-1）；乙（群聊 2026-12-20，K-2）", False),
        ("- 补充（推断）：甲（规则文档 甲，K-1）", False),
        ("- 没有来源", False),
        ("- 编号不存在（K-99）", False),
    ],
)
def test_every_part_of_a_sentence_needs_a_formal_source(text: str, backed: bool) -> None:
    assert search.backing(text, SOURCES)[0] is backed


def test_what_must_not_be_given_is_left_out() -> None:
    index = build(
        page(
            "systems/orders",
            "订单系统",
            "- 退货由订单助手受理（规则文档 甲，K-1）",
            "- （待确认）退货支持自动受理（T-1，K-2）",
            "- 退货必须先找小明批准（群聊 2026-12-20，K-2）",
            "- 退货必须附照片（规则文档 甲，K-1）",
            "- 退货专员的薪资另算（规则文档 甲，K-1）",
            "## 已变更",
            "- 退货由仓库受理（规则文档 甲，K-1）",
        )
    )
    doc = index.pages["systems/orders"]
    assert (doc.unconfirmed, doc.withheld) == (2, 1)
    found = texts(index.search("退货"))
    assert any("订单助手受理" in text for text in found)
    assert any("附照片" in text for text in found)
    for hidden in ("自动受理", "小明", "薪资", "仓库受理"):
        assert not any(hidden in text for text in found)
    old = index.search("退货", history=True)
    assert [hit.section.history for hit in old if "仓库受理" in hit.lines[0].text] == [True]
    # 整页显示同样不给，被取代的只在旧内容里。
    body = tools.render(doc.blocks)
    assert "薪资" not in body and "小明" not in body and "自动受理" not in body


def test_words_an_admin_has_released_are_given() -> None:
    line = "- 薪资系统由财务组维护（规则文档 甲，K-1）"
    assert build(page("systems/pay", "工资条", line)).pages == {}
    released = page("systems/pay", "工资条", line, allowed_words=frozenset({"薪资"}))
    assert "systems/pay" in build(released).pages
    summary = page("systems/x", "甲", "- 乙（K-1）", summary="查薪资时读")
    assert build(summary).pages["systems/x"].summary == ""


def test_a_table_is_searched_and_judged_row_by_row() -> None:
    table = (
        "| 系统 | 归属 |\n|---|---|\n| 订单 | 订单助手（名录，K-1） |\n"
        "| 仓库 | 仓库助手（群聊 2026-12-20，K-2） |"
    )
    index = build(page("systems/all", "系统总表", table))
    (hit,) = index.search("仓库归属")
    row = hit.lines[0]
    assert row.text.startswith("系统：仓库；归属：仓库助手") and not row.backed
    (order,) = index.search("订单系统")
    assert order.lines[0].backed
    body = tools.render(index.pages["systems/all"].blocks)
    assert table in body and body.rstrip().endswith("〔仅供参考〕")


def test_backed_answers_come_before_equally_close_ones() -> None:
    index = build(
        page("systems/a", "甲", "- 退货地址在东仓（群聊 2026-12-20，K-2）"),
        page("systems/b", "乙", "- 退货地址在西仓（规则文档 甲，K-1）"),
    )
    assert [hit.section.page.path for hit in index.search("退货地址")] == ["systems/b", "systems/a"]


def test_the_page_about_the_subject_beats_one_that_mentions_it() -> None:
    index = build(
        page("bots/x", "小助手", "- 会处理退货流程里的退货面单和退货退款（规则文档 甲，K-1）"),
        page("playbooks/returns", "退货流程", "- 先验货，再退款（规则文档 甲，K-1）"),
    )
    assert index.search("退货流程怎么走")[0].section.page.path == "playbooks/returns"


def test_questions_about_nothing_known_find_nothing() -> None:
    index = build(page("systems/a", "订单系统", "- 退货由订单助手受理（规则文档 甲，K-1）"))
    assert index.search("今天天气怎么样") == []
    assert index.search("是什么") == []
    assert index.search("退货", topics=["roles"]) == []


def test_links_become_page_paths_that_can_be_read() -> None:
    index = build(
        page(
            "systems/a",
            "甲",
            "- 见[乙](../playbooks/b.md#时限)、[丙](c.md)、[外站](https://example.com/x.md)（K-1）",
        ),
        page("playbooks/b", "乙", "- 乙（K-1）"),
    )
    assert index.pages["systems/a"].blocks[0].text == (
        "- 见乙〔页面 playbooks/b〕、丙、外站（K-1）"
    )


def entries() -> list[registry.Registry]:
    return [
        registry.Registry(
            "registry/systems",
            "业务系统名录",
            "",
            "systems",
            [registry.Entry(("订单系统", "orders"), "订单"), registry.Entry(("库", "db"), "库")],
        ),
        registry.Registry(
            "registry/releases",
            "放行人",
            "",
            "roles",
            [
                registry.Entry((), "默认"),
                registry.Entry(("example/shop-api", "shop-api"), "商店"),
            ],
        ),
    ]


@pytest.mark.parametrize(
    ("query", "wanted"),
    [
        ("订单系统归谁", ["订单"]),
        ("orders 怎么用", ["订单"]),
        ("订单", ["订单"]),
        ("shop-api 上线谁批准", ["商店", "默认"]),
        ("上线谁批准", ["默认"]),
        # 一个字的名字、只是碰巧出现的，不算点名。
        ("仓库地址", []),
        ("border 样式", []),
    ],
)
def test_registered_names_are_matched_only_when_named(query: str, wanted: list[str]) -> None:
    assert [entry.text for _, entry in registry.match(entries(), query, 3)] == wanted


def test_long_pages_are_read_in_parts_that_add_up() -> None:
    body = "\n".join(f"- 第 {n} 行" + "长" * 60 for n in range(400))
    parts, start = [], 0
    while start < len(body):
        text, start = tools._slice(body, start)
        assert len(text) <= tools.READ_CHARS
        parts.append(text)
    assert "".join(parts) == body and len(parts) > 2
    assert all(part.endswith("\n") for part in parts[:-1])
    # 一行就超过上限也要能读完。
    text, end = tools._slice("长" * 20_000, 0)
    assert len(text) == end == tools.READ_CHARS


def test_a_note_that_may_state_a_withheld_rule_is_not_shown() -> None:
    held = "- 退货必须先找小明批准（群聊 2026-12-20，K-2）"
    known = "- 退货由订单助手受理（规则文档 甲，K-1）"
    for lines, shown in (((known, held), ""), ((known,), "退货先经小明批准")):
        raw = replace(page("systems/orders", "订单系统", *lines), summary="退货先经小明批准")
        assert build(raw).pages["systems/orders"].summary == shown
