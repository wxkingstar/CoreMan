"""卡片块里的内容不丢：折叠正文、手机记录、表单字段、原生表格名额，以及流式期间的退路。"""

import json
from collections.abc import Iterator
from typing import Any

import pytest

from coreman.core.feishu_cards import compile as card_compiler
from coreman.core.feishu_cards.compile import card_shell, compile_reply, count_elements
from coreman.core.feishu_cards.reply_buttons import parse_form
from coreman.core.feishu_cards.sanitize import validate_card
from coreman.core.feishu_cards.stream import (
    MAX_STREAM_ELEMENTS,
    STREAM_BUDGET,
    Plan,
    StreamUnit,
    plan,
    stream_units,
)

INITIAL = [{"kind": "text", "ids": ["answer"], "text": "…", "digest": ""}]


def block(kind: str, data: Any) -> str:
    return f"```card:{kind}\n{json.dumps(data, ensure_ascii=False)}\n```"


def walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def tagged(node: Any, tag: str) -> list[dict[str, Any]]:
    return [n for n in walk(node) if n.get("tag") == tag]


# ---------------------------------------------------------------- 终稿


def test_raw_tables_beyond_the_quota_are_dropped_and_the_reply_stays_rich() -> None:
    table = {"tag": "table", "columns": [{"name": "a", "display_name": "甲"}], "rows": [{"a": "1"}]}
    reply = "\n\n".join(
        [
            block("raw", {"elements": [*[table] * 7, {"tag": "markdown", "content": "合计"}]}),
            block("kpi", {"items": [{"label": "订单", "value": 97}]}),
        ]
    )
    compiled = compile_reply(reply)
    # 自检一旦不过，整条回复会退成只有文字的简化卡，别的块一起没了。
    assert compiled.problems == []
    [card] = compiled.cards
    assert len(tagged(card, "table")) == 5
    # 只去掉多出来的表格，后面的组件和别的块都还在。
    raw = json.dumps(card, ensure_ascii=False)
    assert "合计" in raw and "订单" in raw


def test_details_panel_carries_the_whole_text() -> None:
    body = "| 环节 | 用时 |\n|---|--:|\n| 打包 | 12 |\n| 出库 | 30 |\n\n```\nline 1\nline 2\n```"
    collapsed = compile_reply(block("details", {"title": "完整日志", "text": body}))
    assert collapsed.problems == []
    [panel] = tagged(collapsed.cards[0], "collapsible_panel")
    assert panel["expanded"] is False
    inside = "\n".join(e["content"] for e in tagged(panel["elements"], "markdown"))
    # 面板里放不了表格组件：表头和每一行都要以文字出现。
    for text in ("环节", "用时", "| 打包 | 12 |", "| 出库 | 30 |", "line 1\nline 2"):
        assert text in inside
    opened = compile_reply(block("details", {"title": "日志", "text": "正文", "expanded": True}))
    [panel] = tagged(opened.cards[0], "collapsible_panel")
    assert panel["expanded"] is True
    assert [e["content"] for e in tagged(panel["elements"], "markdown")] == ["正文"]


@pytest.mark.parametrize("source", ["markdown", "block"])
@pytest.mark.parametrize(("rows", "hidden"), [(30, None), (35, 5)])
def test_phone_records_say_how_many_rows_are_left_out(
    source: str, rows: int, hidden: int | None
) -> None:
    if source == "markdown":
        reply = "| 订单 | 金额 | 状态 | 渠道 |\n|---|--:|---|---|\n" + "\n".join(
            f"| A{i} | {i} | 已发货 | 官网 |" for i in range(1, rows + 1)
        )
    else:
        columns = [{"key": k, "title": t} for k, t in zip("abcd", "单额态渠", strict=True)]
        data = [{"a": f"A{i}", "b": i, "c": "已发货", "d": "官网"} for i in range(1, rows + 1)]
        reply = block("table", {"columns": columns, "rows": data})
    compiled = compile_reply(reply, mobile=True)
    assert compiled.problems == []
    text = "\n".join(e["content"] for e in tagged(compiled.cards, "markdown"))
    # 手机上只列前 30 行，剩下多少要写明，不然看的人以为就这么多。
    assert [f"**A{i}**" in text for i in range(1, rows + 1)] == [
        i <= 30 for i in range(1, rows + 1)
    ]
    if hidden is None:
        assert "未列出" not in text
    else:
        assert f"还有 {hidden} 行未列出" in text
    # 电脑上不改写：还是表格，一行不少。
    [wide] = tagged(compile_reply(reply).cards, "table")
    assert len(wide["rows"]) == rows


def test_form_number_and_multi_select_can_be_filled_in() -> None:
    form = block(
        "form",
        {
            "fields": [
                {
                    "name": "kinds",
                    "label": "类型",
                    "type": "multi_select",
                    "options": ["高铁", "飞机", "轮船"],
                },
                {"name": "n", "label": "数量", "type": "number"},
                {"name": "day", "label": "时段", "type": "select", "options": ["上午", "下午"]},
            ]
        },
    )
    compiled = compile_reply(form, requester="u_1")
    assert compiled.problems == []
    by_name = {
        n["name"]: n for n in walk(compiled.cards[0]) if n.get("name") in ("kinds", "n", "day")
    }
    # 多选要能勾好几项；数字没有选项，只能是输入框。
    assert {name: node["tag"] for name, node in by_name.items()} == {
        "kinds": "multi_select_static",
        "n": "input",
        "day": "select_static",
    }
    assert [o["value"] for o in by_name["kinds"]["options"]] == ["高铁", "飞机", "轮船"]
    [submit] = [n for n in walk(compiled.cards[0]) if n.get("form_action_type") == "submit"]
    value = submit["behaviors"][0]["value"]
    click = parse_form(value, {"kinds": ["高铁", " 飞机 ", ""], "n": "3", "day": "上午"})
    assert click is not None
    assert click.text == "（填写了表单）\n类型：高铁、飞机\n数量：3\n时段：上午"
    empty = parse_form(value, {"kinds": []})
    assert empty is not None and "类型：（未填）" in empty.text


# ---------------------------------------------------------------- 流式：单元


def shown(units: list[StreamUnit]) -> list[str]:
    """每个单元给人看的是什么：正文原文，或者块里能认出来的那样东西。"""
    out = []
    for unit in units:
        raw = json.dumps(unit.elements, ensure_ascii=False)
        if unit.kind == "text":
            out.append(unit.text)
        elif '"chart_spec"' in raw:
            out.append("图表")
        else:
            out.append(next(mark for mark in ("正在生成表格", "口径", "[1, 2") if mark in raw))
    return out


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ("", []),
        ("\n\n后文", ["后文"]),
        ("\n\n" + block("note", {"text": "口径"}), ["口径"]),
        ("\n\n```card:table\n", ["正在生成表格"]),
        ("\n\n```card:kpi\n[1, 2\n```", ["[1, 2"]),
    ],
    ids=["last", "text", "full-width-block", "pending", "invalid"],
)
def test_a_lone_half_width_chart_is_shown_while_streaming(after: str, expected: list[str]) -> None:
    pie = {"chart": "pie", "size": "half", "items": [["甲", 3], ["乙", 5]]}
    units = stream_units("前文\n\n" + block("chart", pie) + after)
    # 落单的半宽块不等另一半，按写的先后出现。
    assert shown(units) == ["前文", "图表", *expected]


def test_paired_half_width_charts_are_shown_once_and_the_odd_one_stays_alone() -> None:
    charts = [
        block("chart", {"chart": "pie", "size": "half", "items": [[name, 3], ["其他", 5]]})
        for name in ("甲", "乙", "丙")
    ]
    row, odd, text = stream_units("\n\n".join([*charts, "后文"]))
    assert len(tagged(list(row.elements), "chart")) == 2
    assert len(tagged(list(odd.elements), "chart")) == 1
    assert "丙" in json.dumps(odd.elements, ensure_ascii=False)
    assert text.text == "后文"


def test_a_block_feishu_would_refuse_is_shown_as_text_while_streaming() -> None:
    log = "\n".join(f"step {i} done" for i in range(3000))
    reply = "前文\n\n" + block("details", {"title": "完整日志", "text": log}) + "\n\n后文"
    before, unit, after = stream_units(reply)
    assert (before.text, after.text) == ("前文", "后文")
    [element] = unit.elements
    assert element["tag"] == "markdown"
    assert "完整日志" in element["content"] and "step 0 done\nstep 1 done" in element["content"]
    assert validate_card(card_shell(list(unit.elements))) == []
    # 换成文字后放得下：流式不停，后面的正文照样出现。
    steps = plan(INITIAL, [before, unit, after], anchor="thinking_panel", shown=2_000)
    assert not steps.frozen and [r["kind"] for r in steps.layout] == ["text", "block", "text"]


def test_a_refused_half_width_chart_does_not_share_a_row_with_the_next_one() -> None:
    def chart(label: str) -> str:
        series = [{"name": "量", "values": [1]}]
        return block("chart", {"chart": "bar", "size": "half", "x": [label], "series": series})

    # 换成文字后就是整行的正文，不能再和后面的图表挤成两栏。
    refused, fine = stream_units(chart("a" * 32_000) + "\n\n" + chart("甲"))
    assert [e["tag"] for e in refused.elements] == ["markdown"]
    assert len(tagged(list(fine.elements), "chart")) == 1


def test_a_refused_block_without_any_text_leaves_a_placeholder() -> None:
    raw = {"elements": [{"tag": "markdown", "content": "长" * 11_000}]}
    [unit] = stream_units(block("raw", raw))
    # 空的 markdown 组件飞书也拒收，得有个字。
    assert [e["content"] for e in unit.elements] == ["…"]


def test_two_half_blocks_too_big_for_one_row_are_stacked_while_streaming() -> None:
    def chart(name: str) -> str:
        # 各自放得进一张卡，并成一行就超过飞书的 30KB。
        series = [{"name": "量", "values": [1]}]
        return block(
            "chart", {"chart": "bar", "size": "half", "x": [name * 6_000], "series": series}
        )

    first, second = stream_units(chart("甲") + "\n\n" + chart("乙"))
    for unit, name in ((first, "甲"), (second, "乙")):
        assert len(tagged(list(unit.elements), "chart")) == 1
        assert name in json.dumps(unit.elements, ensure_ascii=False)
        assert validate_card(card_shell(list(unit.elements))) == []


def test_a_renderer_failure_turns_only_that_block_into_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: Any) -> list[dict[str, Any]]:
        raise TypeError("renderer bug")

    monkeypatch.setattr(card_compiler, "render_kpi", broken)
    kpi = block("kpi", {"items": [{"label": "订单", "value": 97}]})
    units = stream_units(f"前文\n\n{kpi}\n\n" + block("note", {"text": "口径"}))
    assert [u.kind for u in units] == ["text", "block", "block"]
    [element] = units[1].elements
    assert element["tag"] == "markdown"
    assert "订单" in element["content"] and "97" in element["content"]
    assert "口径" in json.dumps(units[2].elements, ensure_ascii=False)


# ---------------------------------------------------------------- 流式：预算


def notes(count: int) -> str:
    return "\n\n".join(block("note", {"text": f"第 {i} 条"}) for i in range(count))


def push(layout: list[dict[str, Any]], text: str, *, shown: int) -> Plan:
    return plan(layout, stream_units(text), anchor="thinking_panel", shown=shown)


def test_text_that_outgrows_the_budget_keeps_what_is_already_on_the_card() -> None:
    chart = {"chart": "bar", "x": ["类" * 6_000], "series": [{"name": "量", "values": [1]}]}
    head = "前文\n\n" + block("chart", chart) + "\n\n"
    first = push(INITIAL, head + "开头。", shown=2_000)
    assert not first.frozen
    [_, _, tail] = first.layout
    grown = push(first.layout, head + "开头。" + "再写一点。" * 10, shown=2_000)
    # 预算之内照常打字。
    assert not grown.frozen
    assert grown.texts == [(tail["ids"][0], "开头。" + "再写一点。" * 10)]
    full = push(grown.layout, head + "开头。" + "再写一点。" * 900, shown=2_000)
    # 放不下了：不再更新，也记住卡片上停在哪段文字，收尾时整卡替换。
    assert full.frozen and full.texts == [] and full.actions == []
    assert full.layout == grown.layout
    used = len(json.dumps(stream_units(head)[1].elements, ensure_ascii=False).encode())
    assert used < STREAM_BUDGET  # 单看图表放得下，是正文把预算撑满的


def test_growing_text_is_charged_for_its_new_length_only() -> None:
    first = push([], "a" * 1_000, shown=2_000)
    # 卡片上别的内容占掉大半，只给单元留 1700 字节。
    tight = STREAM_BUDGET - 1_700
    grown = push(first.layout, "a" * 1_500, shown=tight)
    assert not grown.frozen and grown.texts == [("answer", "a" * 1_500)]
    full = push(grown.layout, "a" * 2_000, shown=tight)
    assert full.frozen and full.texts == [] and full.layout == grown.layout


def test_blocks_arriving_together_are_added_up_against_the_budget() -> None:
    series = [{"name": "量", "values": [1]}]
    charts = [block("chart", {"chart": "bar", "x": [n * 5_000], "series": series}) for n in "甲乙"]
    # 单看每张都放得下，一起插进去就超了：先出现前一张。
    out = push([], "\n\n".join(charts), shown=2_000)
    assert out.frozen and len(out.layout) == 1
    [insert] = out.actions
    raw = json.dumps(insert, ensure_ascii=False)
    assert "甲甲" in raw and "乙乙" not in raw


def test_blocks_stop_appearing_before_the_card_has_too_many_elements() -> None:
    first = push([], notes(50), shown=2_000)
    assert not first.frozen and len(first.layout) == 50
    more = push(first.layout, notes(70), shown=2_000)
    # 体积还早，组件个数先到上限：卡片上已有的那些也要算进去。
    assert more.frozen and 50 < len(more.layout) < 70
    placed = stream_units(notes(70))[: len(more.layout)]
    total = count_elements([list(u.elements) for u in placed])
    assert total <= MAX_STREAM_ELEMENTS < total + count_elements(list(placed[0].elements))
    [insert] = more.actions
    assert insert["params"]["target_element_id"] == first.layout[-1]["ids"][-1]
