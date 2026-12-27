"""一条回复编译成的卡片长什么样：每种块是不是它该有的组件、并排与先后顺序、分卡、表单字段。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from coreman.core.feishu_cards import style
from coreman.core.feishu_cards.compile import compile_reply, count_elements
from coreman.core.feishu_cards.context import MAX_CHARTS, MAX_TABLES
from coreman.core.feishu_cards.sanitize import MAX_ELEMENTS, validate_card
from coreman.core.feishu_cards.thinking import thinking_panel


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


def tags(node: Any) -> list[str]:
    return [n["tag"] for n in walk(node) if "tag" in n]


def words(node: Any) -> str:
    """组件里看得见的文字。"""
    return "\n".join(str(n["content"]) for n in walk(node) if isinstance(n.get("content"), str))


def body_of(text: str, **kwargs: Any) -> list[dict[str, Any]]:
    compiled = compile_reply(text, **kwargs)
    assert compiled.problems == []
    [card] = compiled.cards
    elements: list[dict[str, Any]] = card["body"]["elements"]
    return elements


PIE = {"chart": "pie", "title": "渠道占比", "items": [["线上", 6], ["线下", 4]]}


# ---------------------------------------------------------------- 每种块都是自己的组件


def test_kpi_is_a_row_of_rounded_tiles() -> None:
    [row] = body_of(
        block(
            "kpi", [{"label": "订单", "value": "97", "delta": "+8"}, {"label": "客诉", "value": 2}]
        )
    )
    assert row["tag"] == "column_set" and row["flex_mode"] == "bisect"
    tiles = [col["elements"][0] for col in row["columns"]]
    assert [t["tag"] for t in tiles] == ["interactive_container"] * 2
    assert "**97**" in words(tiles[0]) and "订单" in words(tiles[0]) and "↑8" in words(tiles[0])
    assert "**2**" in words(tiles[1]) and "客诉" in words(tiles[1])


def test_table_block_is_a_table_component_with_typed_columns() -> None:
    [caption, table] = body_of(
        block(
            "table",
            {
                "title": "本周",
                "columns": [
                    {"key": "n", "title": "名称"},
                    {"key": "v", "title": "数量", "type": "number"},
                    {"key": "s", "title": "状态", "type": "tag"},
                ],
                "rows": [{"n": "甲", "v": 3, "s": "正常"}, {"n": "乙", "v": 5, "s": "异常"}],
            },
        )
    )
    assert "本周" in caption["content"] and table["tag"] == "table"
    assert [(c["display_name"], c["data_type"]) for c in table["columns"]] == [
        ("名称", "lark_md"),
        ("数量", "number"),
        ("状态", "options"),
    ]
    name, count, state = (c["name"] for c in table["columns"])
    assert [(r[name], r[count], r[state][0]) for r in table["rows"]] == [
        ("甲", 3, {"text": "正常", "color": "green"}),
        ("乙", 5, {"text": "异常", "color": "red"}),
    ]


def test_item_block_is_a_picture_beside_text() -> None:
    url = "https://example.com/bag.png"
    text = block("item", {"title": "经典托特包", "meta": ["成色 优"], "image": url})
    [panel] = body_of(text, images={url: "img_v3_bag"})
    assert panel["tag"] == "interactive_container"
    [row] = panel["elements"]
    picture, detail = row["columns"]
    assert picture["elements"][0]["img_key"] == "img_v3_bag"
    assert "**经典托特包**" in words(detail) and "成色 优" in words(detail)


def test_timeline_block_marks_each_step_with_its_status_icon() -> None:
    steps = [
        {"time": "9/17", "text": "下单", "status": "done"},
        {"time": "9/20", "text": "清关中", "status": "warning"},
    ]
    rows = body_of(block("timeline", steps))
    assert [r["tag"] for r in rows] == ["column_set"] * 2
    for row, step in zip(rows, steps, strict=True):
        when, what = row["columns"]
        token, color = style.STATUS[step["status"]]
        assert when["elements"][0]["icon"] == style.icon(token, color)
        assert step["time"] in words(when) and step["text"] in words(what)


def test_note_block_is_small_grey_text_with_an_icon() -> None:
    [note] = body_of(block("note", "口径：不含退款"))
    assert note["tag"] == "div" and note["icon"]["tag"] == "standard_icon"
    assert note["text"]["content"] == "口径：不含退款"
    assert note["text"]["text_color"] == "grey" and note["text"]["text_size"] == style.TEXT_NOTE


def test_callout_block_is_a_panel_in_its_level_color() -> None:
    [panel] = body_of(block("callout", {"level": "danger", "title": "库存告急", "text": "剩 3 件"}))
    assert panel["tag"] == "interactive_container"
    assert panel["background_style"] == style.LEVELS["danger"]["bg"]
    assert "库存告急" in words(panel) and "剩 3 件" in words(panel)


def test_raw_block_keeps_native_components() -> None:
    [bar] = body_of(
        block(
            "raw",
            {
                "elements": [
                    {
                        "tag": "column_set",
                        "columns": [
                            {
                                "tag": "column",
                                "elements": [{"tag": "markdown", "content": "原生内容"}],
                            }
                        ],
                    }
                ],
                "fallback": "退回的文字",
            },
        )
    )
    assert bar["tag"] == "column_set" and words(bar) == "原生内容"


# ---------------------------------------------------------------- 多栏


def test_columns_hold_plain_text_beside_other_blocks() -> None:
    [row] = body_of(
        block(
            "columns",
            {
                "columns": [
                    ["直接写的文字", {"type": "note", "text": "左栏口径"}],
                    [
                        {"type": "markdown", "text": "**右栏**说明"},
                        {"type": "item", "title": "经典托特包"},
                    ],
                ]
            },
        )
    )
    assert row["tag"] == "column_set" and row["flex_mode"] == "stretch"
    left, right = row["columns"]
    assert [e["tag"] for e in left["elements"]] == ["markdown", "div"]
    assert left["elements"][0]["content"] == "直接写的文字"
    assert left["elements"][1]["text"]["content"] == "左栏口径"
    assert [e["tag"] for e in right["elements"]] == ["markdown", "interactive_container"]
    assert right["elements"][0]["content"] == "**右栏**说明"
    assert "经典托特包" in words(right["elements"][1])


def test_chart_inside_a_column_is_drawn_in_its_own_panel() -> None:
    [row] = body_of(block("columns", {"columns": [[{"type": "chart", **PIE}], ["右栏"]]}))
    left, right = row["columns"]
    [panel] = left["elements"]
    assert panel["tag"] == "interactive_container" and tags(panel).count("chart") == 1
    assert words(right) == "右栏"


def test_columns_with_an_empty_side_fall_back_to_full_width() -> None:
    # 空着半边不好看，剩下的内容按整行写。
    body = body_of(block("columns", {"columns": [["只有左边有话"], []]}))
    assert [e["tag"] for e in body] == ["markdown"]
    assert "只有左边有话" in words(body)


def test_chart_over_quota_inside_a_column_shows_its_numbers() -> None:
    chart = block("chart", {**PIE, "title": "前面的图"})
    table = block("table", {"columns": ["名称"], "rows": [["甲"]]})
    # 前面的图表、表格把名额用完，栏里这张画不出来，得把数写出来，不能留一栏空白。
    last = {
        "type": "chart",
        "chart": "bar",
        "title": "第六张图",
        "x": ["华东", "华南"],
        "series": [{"name": "销量", "values": [31, 27]}],
    }
    body = body_of(
        "\n\n".join(
            [chart] * MAX_CHARTS
            + [table] * MAX_TABLES
            + [block("columns", {"columns": [[last], ["右栏"]]})]
        )
    )
    row = body[-1]
    assert row["tag"] == "column_set" and tags(body).count("chart") == MAX_CHARTS
    left, right = row["columns"]
    assert all(word in words(left) for word in ("第六张图", "华东", "31", "华南", "27"))
    assert words(right) == "右栏"


# ---------------------------------------------------------------- 先后顺序


def kind_at(element: dict[str, Any]) -> str:
    return "图" if "chart" in tags(element) else words(element)


def test_lone_half_width_chart_stays_before_the_text_that_explains_it() -> None:
    half = block("chart", {**PIE, "title": None, "size": "half"})
    note = block("note", "口径")
    body = body_of("\n\n".join(["前文", half, "后文", note]))
    assert [kind_at(e) for e in body] == ["前文", "图", "后文", "口径"]
    # 后面紧跟的是另一个整行的块，也一样。
    body = body_of("\n\n".join([half, note, "后文"]))
    assert [kind_at(e) for e in body] == ["图", "口径", "后文"]
    # 中间隔着文字的两个半宽块不能凑成一行，否则文字会跑到前一张图上面。
    body = body_of("\n\n".join([half, "中间", half]))
    assert [kind_at(e) for e in body] == ["图", "中间", "图"]


def test_paired_half_width_charts_keep_their_order_and_text() -> None:
    pair = [
        block("chart", {**PIE, "title": title, "size": "half"}) for title in ("第一张", "第二张")
    ]
    compiled = compile_reply("\n\n".join(pair))
    [row] = compiled.cards[0]["body"]["elements"]
    assert row["tag"] == "column_set"
    for column, title in zip(row["columns"], ("第一张", "第二张"), strict=True):
        assert title in words(column) and tags(column).count("chart") == 1
    # 这一行被拒改发文字时，两张图的数都要在。
    [text] = compiled.texts
    assert text.index("第一张") < text.index("第二张")


# ---------------------------------------------------------------- 按组件数分卡


@pytest.mark.parametrize(
    "blocks",
    [
        [block("note", f"第 {i} 条口径。") for i in range(150)],
        [
            block("kpi", [{"label": f"第 {i} 条口径。", "value": str(k)} for k in range(4)])
            for i in range(40)
        ],
    ],
    ids=["notes", "kpi_rows"],
)
def test_many_tiny_blocks_are_split_by_component_count(blocks: list[str]) -> None:
    compiled = compile_reply("\n\n".join(blocks))
    assert compiled.problems == [] and len(compiled.cards) > 1
    for card in compiled.cards:
        assert count_elements(card) <= MAX_ELEMENTS and validate_card(card) == []
    # 除了最后一张都装得差不多满，不能从第二张起一块一张，刷出几十张卡。
    assert all(count_elements(card) > MAX_ELEMENTS * 0.8 for card in compiled.cards[:-1])
    shown = [text for card in compiled.cards for text in words(card).split("\n")]
    positions = [
        next(n for n, text in enumerate(shown) if f"第 {i} 条口径。" in text)
        for i in range(len(blocks))
    ]
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    ("steps", "reply"),
    [
        (["查订单"] * 40, "\n\n".join(block("note", f"第 {i} 条口径。") for i in range(60))),
        (["查" * 3000], "\n\n".join(f"第 {i} 段。{'字' * 300}" for i in range(26))),
    ],
    ids=["components", "bytes"],
)
def test_thinking_panel_counts_toward_the_first_card(steps: list[str], reply: str) -> None:
    panel = thinking_panel("思考")
    text = panel["elements"][0]
    panel = {
        **panel,
        "elements": [{**text, "element_id": f"step{i}", "content": s} for i, s in enumerate(steps)],
    }
    alone = compile_reply(reply)
    assert alone.problems == [] and len(alone.cards) == 1
    # 正文自己放得下，加上思考面板放不下时要分卡，而不是超限后整条退成简化卡。
    compiled = compile_reply(reply, prefix=[panel])
    assert compiled.problems == [] and len(compiled.cards) == 2
    assert compiled.cards[0]["body"]["elements"][0]["tag"] == "collapsible_panel"
    assert "collapsible_panel" not in tags(compiled.cards[1])


# ---------------------------------------------------------------- 表单


FIELDS = [
    {"name": "city", "label": "城市", "required": True, "placeholder": "到哪个城市"},
    {"name": "reason", "label": "事由", "type": "textarea"},
    {"name": "budget", "label": "预算", "type": "number"},
    {"name": "day", "label": "日期", "type": "date", "required": True},
    {"name": "kind", "label": "交通", "type": "select", "options": ["高铁", "飞机"]},
    {
        "name": "extras",
        "label": "需要什么",
        "type": "multi_select",
        "options": ["酒店", "接送", "餐补"],
        "required": True,
        "placeholder": "可多选",
    },
]


def form_nodes() -> list[dict[str, Any]]:
    [form] = body_of(block("form", {"title": "出差申请", "fields": FIELDS}), requester="u_1")
    assert form["tag"] == "form"
    nodes: list[dict[str, Any]] = form["elements"]
    return nodes


def test_form_has_an_input_of_the_right_kind_for_every_field() -> None:
    nodes = form_nodes()
    inputs = [n for n in nodes if "name" in n and n["tag"] != "button"]
    assert [(n["name"], n["tag"], n["required"]) for n in inputs] == [
        ("city", "input", True),
        ("reason", "input", False),
        ("budget", "input", False),
        ("day", "date_picker", True),
        ("kind", "select_static", False),
        ("extras", "multi_select_static", True),
    ]
    by_name = {n["name"]: n for n in inputs}
    assert by_name["reason"]["input_type"] == "multiline_text"
    assert "input_type" not in by_name["city"]
    assert {name: n["placeholder"]["content"] for name, n in by_name.items()} == {
        "city": "到哪个城市",
        "reason": "请填写",
        "budget": "请填写",
        "day": "选择日期",
        "kind": "请选择",
        "extras": "可多选",
    }
    # 选了什么就把那几个字交回来：显示的字和提交的值必须一样。
    for name in ("kind", "extras"):
        [options] = [f["options"] for f in FIELDS if f["name"] == name]
        shown = [(o["text"]["content"], o["value"]) for o in by_name[name]["options"]]
        assert shown == [(o, o) for o in options]


def test_every_form_input_is_labelled() -> None:
    nodes = form_nodes()
    labels: dict[str, str] = {}
    for before, node in zip([None, *nodes], nodes, strict=False):
        if node["tag"] == "input":
            labels[node["name"]] = node["label"]["content"]
        elif "name" in node and node["tag"] != "button":
            # 日期、下拉组件自己没有标签，标签是它上面那一行字，必填的带星号。
            assert before is not None and before["tag"] == "markdown"
            labels[node["name"]] = before["content"]
    assert labels == {
        "city": "城市",
        "reason": "事由",
        "budget": "预算",
        "day": "日期 *",
        "kind": "交通",
        "extras": "需要什么 *",
    }


def test_form_inputs_match_the_names_the_submit_button_collects() -> None:
    nodes = form_nodes()
    inputs = [n for n in nodes if "name" in n and n["tag"] != "button"]
    submit = nodes[-1]
    value = submit["behaviors"][0]["value"]
    # 对不上的字段填了也收不到，全部显示成「未填」。
    assert [n["name"] for n in inputs] == list(value["labels"])
    # 提交后按这份名单把整张表单置灰。
    assert value["buttons"] == [n["element_id"] for n in [*inputs, submit]]


def test_form_shows_its_title_and_the_wording_of_the_submit_button() -> None:
    day = {"name": "day", "label": "日期", "type": "date", "placeholder": "哪天出发"}
    data = {
        "title": "出差申请",
        "submit": "提交申请",
        "fields": [day, {"name": "why", "label": "事由"}],
    }
    [form] = body_of(block("form", data), requester="u_1")
    title, _label, picker, text, submit = form["elements"]
    assert title["content"] == "**出差申请**"
    assert picker["placeholder"]["content"] == "哪天出发"
    # 填的内容整段发给模型，不限长就能塞进一整篇文章。
    assert text["max_length"] == 500
    assert submit["text"]["content"] == "提交申请" and submit["form_action_type"] == "submit"
