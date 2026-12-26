"""图表 spec 画出来的内容：字段名与数据行对得上、每个数都在，堆叠、高亮、标注按要求生效。

飞书不校验 chart_spec：字段名写错照收，画出来是一张空图。这里按 VChart 的取数规则（先按
xField / yField / categoryField 等找字段，再到数据行里取值）把图还原成一个个数据点再比对。
"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.feishu_cards import style
from coreman.core.feishu_cards.charts import chart_spec
from coreman.core.richtext.schema import ChartBlock

# 一个数据点：(图形, 系列, 类目或横坐标, 数值)
Point = tuple[str, Any, Any, Any]


def spec_of(**data: Any) -> dict[str, Any]:
    return chart_spec(ChartBlock.model_validate(data))


def parts(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """组合图逐个序列看，其余图表整张就是一个序列。"""
    return spec["series"] if spec["type"] == "common" else [spec]


def rows_of(spec: dict[str, Any], part: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = spec["data"][part.get("dataIndex", 0)]["values"]
    return rows


def fields_of(part: dict[str, Any]) -> tuple[str, str, str | None]:
    """(类目字段, 数值字段, 系列字段)。横向的图类目在纵轴；分组柱状的横轴是 [类目, 系列]。"""
    if part["type"] in {"pie", "funnel", "radar", "circularProgress"}:
        band, value = part.get("categoryField"), part.get("valueField")
    elif part.get("direction") == "horizontal":
        band, value = part.get("yField"), part.get("xField")
    else:
        band, value = part.get("xField"), part.get("yField")
    if isinstance(band, list):
        band, inner = band
        assert inner == part.get("seriesField"), "分组柱状按系列并排"
    assert band and value, f"{part['type']} 没写坐标字段"
    return band, value, part.get("seriesField")


def drawn(spec: dict[str, Any]) -> list[Point]:
    out: list[Point] = []
    for part in parts(spec):
        band, value, group = fields_of(part)
        for row in rows_of(spec, part):
            used = [f for f in (band, value, group, part.get("sizeField")) if f]
            assert set(used) <= set(row), f"{part['type']} 用到的字段 {used} 不在数据行 {row} 里"
            out.append((part["type"], row[group] if group else None, row[band], row[value]))
    return out


X = ["1月", "2月"]
TWO = [{"name": "甲", "values": [10, 20]}, {"name": "乙", "values": [30, 40]}]
SHARES = [["线上", 60], ["线下", 40]]


def grid(kind: str) -> list[Point]:
    """两个系列、两个月按「先月份后系列」排出来的四个点。"""
    return [
        (kind, "甲", "1月", 10),
        (kind, "乙", "1月", 30),
        (kind, "甲", "2月", 20),
        (kind, "乙", "2月", 40),
    ]


CASES: dict[str, tuple[dict[str, Any], list[Point]]] = {
    "line": (
        {"chart": "line", "x": X, "series": TWO},
        # 末点另用一个散点序列标出来。
        [*grid("line"), ("scatter", "甲", "2月", 20), ("scatter", "乙", "2月", 40)],
    ),
    "area": ({"chart": "area", "x": X, "series": TWO, "labels": "none"}, grid("area")),
    "bar_single": (
        {"chart": "bar", "x": X, "series": TWO[:1]},
        [("bar", None, "1月", 10), ("bar", None, "2月", 20)],
    ),
    "bar_group": ({"chart": "bar", "x": X, "series": TWO}, grid("bar")),
    "bar_stack": ({"chart": "bar", "x": X, "series": TWO, "stack": "stack"}, grid("bar")),
    "hbar": (
        {"chart": "hbar", "items": SHARES},
        [("bar", "线上", "线上", 60), ("bar", "线下", "线下", 40)],
    ),
    "pie": (
        {"chart": "pie", "items": SHARES},
        [("pie", None, "线上", 60), ("pie", None, "线下", 40)],
    ),
    "donut": (
        {"chart": "donut", "items": SHARES},
        [("pie", None, "线上", 60), ("pie", None, "线下", 40)],
    ),
    "funnel": (
        {"chart": "funnel", "items": [["曝光", 90], ["下单", 30]]},
        [("funnel", None, "曝光", 90), ("funnel", None, "下单", 30)],
    ),
    "combo": (
        {"chart": "combo", "x": X, "series": TWO},
        [
            ("bar", "甲", "1月", 10),
            ("bar", "甲", "2月", 20),
            ("line", "乙", "1月", 30),
            ("line", "乙", "2月", 40),
        ],
    ),
    "combo_two_bars": (
        {
            "chart": "combo",
            "x": X,
            "series": [
                *({**s, "kind": "bar"} for s in TWO),
                {"name": "丙", "values": [1, 2], "kind": "line"},
            ],
        },
        [*grid("bar"), ("line", "丙", "1月", 1), ("line", "丙", "2月", 2)],
    ),
    "progress": (
        {"chart": "progress", "items": [["华东", 0.8], ["华南", 0.25]]},
        [
            ("linearProgress", "华东 80%", "华东 80%", 0.8),
            ("linearProgress", "华南 25%", "华南 25%", 0.25),
        ],
    ),
    "ring": (
        {"chart": "ring", "items": [["完成率", 0.72]]},
        [("circularProgress", "完成率", "完成率", 0.72)],
    ),
    "radar": (
        {
            "chart": "radar",
            "x": ["价格", "品质", "服务"],
            "series": [
                {"name": "本品", "values": [80, 70, 90]},
                {"name": "竞品", "values": [65, None, 75]},
            ],
        },
        [
            ("radar", "本品", "价格", 80),
            ("radar", "本品", "品质", 70),
            ("radar", "本品", "服务", 90),
            ("radar", "竞品", "价格", 65),
            ("radar", "竞品", "品质", None),
            ("radar", "竞品", "服务", 75),
        ],
    ),
    "scatter": (
        {"chart": "scatter", "points": [{"x": 24.5, "y": 3}, {"x": 33, "y": 8}]},
        [("scatter", None, 24.5, 3), ("scatter", None, 33, 8)],
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_every_data_point_is_drawn_where_the_block_put_it(name: str) -> None:
    data, expected = CASES[name]
    spec = spec_of(**data)
    assert drawn(spec) == expected
    # 有系列字段时按系列配色：颜色少了，几个系列会撞成一色。
    for part in parts(spec):
        group = part.get("seriesField")
        if group and spec["type"] != "common":
            assert len(spec["color"]) == len({row[group] for row in rows_of(spec, part)})
        # 不堆叠的多系列柱子要并排，横轴只写类目会叠在同一个位置上。
        if part["type"] == "bar" and part.get("direction") != "horizontal":
            several = len({row.get("s") for row in rows_of(spec, part)}) > 1
            assert isinstance(part["xField"], list) is (several and not part.get("stack"))


def test_every_chart_kind_is_covered() -> None:
    kinds = set(ChartBlock.model_fields["chart"].annotation.__args__)  # type: ignore[union-attr]
    assert {data["chart"] for data, _ in CASES.values()} == kinds


# ---------------------------------------------------------------- 散点与雷达


def test_scatter_keeps_group_and_bubble_size_of_each_point() -> None:
    spec = spec_of(
        chart="scatter",
        points=[
            {"x": 1, "y": 2, "size": 30, "group": "A类"},
            {"x": 2, "y": 5, "size": 12, "group": "B类"},
            {"x": 3, "y": 4, "group": "A类"},
        ],
        labels="all",
    )
    group, size = spec["seriesField"], spec["sizeField"]
    assert [(r[group], r[size], r["t"]) for r in rows_of(spec, spec)] == [
        ("A类", 30, "2"),
        ("B类", 12, "5"),
        ("A类", 0, "4"),
    ]
    # 气泡按数值放大，不能再写死点的大小。
    assert spec["size"][0] < spec["size"][1] and "size" not in spec["point"]["style"]
    assert len(set(spec["color"])) == 2
    assert spec["legends"]["visible"] is True


def test_scatter_points_without_a_group_keep_their_own_color() -> None:
    points = [{"x": 1, "y": 2, "group": "A类"}, {"x": 2, "y": 5}]
    spec = spec_of(chart="scatter", points=points)
    # 只有一部分点写了分组时，没写的单独成一组，不能连带把分组都去掉。
    assert drawn(spec) == [("scatter", "A类", 1, 2), ("scatter", "组2", 2, 5)]


def test_radar_radius_follows_the_full_score() -> None:
    data = {"chart": "radar", "x": ["价格", "品质", "服务"], "series": [{"values": [8, 7, 9]}]}
    [radius] = [a for a in spec_of(**data, max=20)["axes"] if a["orient"] == "radius"]
    assert (radius["min"], radius["max"]) == (0, 20)
    [radius] = [a for a in spec_of(**data)["axes"] if a["orient"] == "radius"]
    assert radius["max"] == 10


def test_radar_labels_every_value_only_when_asked() -> None:
    data = {"chart": "radar", "x": ["价格", "品质", "服务"], "series": [{"values": [8, 7, 9]}]}
    quiet = spec_of(**data)
    assert quiet["label"]["visible"] is False
    shown = spec_of(**data, labels="all")
    assert shown["label"]["visible"] is True
    assert [r["t"] for r in rows_of(shown, shown)] == ["8", "7", "9"]


# ---------------------------------------------------------------- 堆叠


@pytest.mark.parametrize(
    ("stack", "stacked", "percent"),
    [("none", False, False), ("stack", True, False), ("percent", True, True)],
)
def test_area_stacks_only_when_asked(stack: str, stacked: bool, percent: bool) -> None:
    spec = spec_of(chart="area", x=X, series=TWO, stack=stack)
    main = spec["series"][0]
    assert bool(main.get("stack")) is stacked
    assert bool(main.get("percent")) is percent
    formatter = spec["axes"][1]["label"]["formatter"]
    assert formatter == ("{label:.0%}" if percent else "{label:,.0f}")
    # 标点不会跟着堆叠，堆叠时标出来的位置是错的，所以不标。
    assert (len(spec["series"]) == 1) is stacked


def test_stack_has_no_effect_on_lines_or_a_single_series() -> None:
    # 折线和单系列没有可堆叠的东西，仍按普通图画，末点照常标出来。
    for chart, series in (("line", TWO), ("area", TWO[:1])):
        spec = spec_of(chart=chart, x=X, series=series, stack="percent")
        main, mark = spec["series"]
        assert not main.get("stack") and not main.get("percent")
        assert mark["type"] == "scatter"
        assert spec["axes"][1]["label"]["formatter"] == "{label:,.0f}"


def test_percent_stack_labels_show_the_share_within_each_category() -> None:
    spec = spec_of(chart="area", x=X, series=TWO, stack="percent", labels="all")
    assert [r["t"] for r in rows_of(spec, spec["series"][0])] == ["25%", "75%", "33.3%", "66.7%"]


# ---------------------------------------------------------------- 高亮


THREE = [["甲", 30], ["乙", 50], ["丙", 20]]


@pytest.mark.parametrize("chart", ["hbar", "pie", "donut", "funnel", "progress"])
@pytest.mark.parametrize(
    ("highlight", "wanted"), [(["丙"], "丙"), ("max", "乙")], ids=["by_name", "max"]
)
def test_only_the_highlighted_item_is_orange(
    chart: str, highlight: str | list[str], wanted: str
) -> None:
    spec = spec_of(chart=chart, items=THREE, highlight=highlight)
    names = [band for _, _, band, _ in drawn(spec)]
    lit = [n for n, c in zip(names, spec["color"], strict=True) if c == style.CHART_HIGHLIGHT]
    # 条形进度把百分比拼在类目名后面。
    assert [n.split(" ")[0] for n in lit] == [wanted]
    plain = spec_of(chart=chart, items=THREE)
    assert style.CHART_HIGHLIGHT not in plain["color"]


# ---------------------------------------------------------------- 标注开关


def test_ranking_bars_label_all_one_or_none() -> None:
    def texts(**extra: Any) -> tuple[bool, list[str]]:
        spec = spec_of(chart="hbar", items=THREE, format={"unit": "件"}, **extra)
        return spec["label"]["visible"], [r["t"] for r in rows_of(spec, spec)]

    assert texts() == (True, ["50件", "30件", "20件"])
    assert texts(labels="max") == (True, ["50件", "", ""])
    assert texts(labels="none") == (False, ["", "", ""])


def test_grouped_bars_label_the_peak_of_each_series() -> None:
    series = [{"name": "甲", "values": [10, 20]}, {"name": "乙", "values": [40, 30]}]
    spec = spec_of(chart="bar", x=X, series=series, labels="max")
    assert [r["t"] for r in rows_of(spec, spec)] == ["", "40", "20", ""]


def test_pie_without_labels_shows_a_legend_instead() -> None:
    labelled = spec_of(chart="pie", items=THREE)
    assert labelled["label"]["visible"] is True and labelled["legends"]["visible"] is False
    assert [r["t"] for r in rows_of(labelled, labelled)] == ["甲 30%", "乙 50%", "丙 20%"]
    quiet = spec_of(chart="pie", items=THREE, labels="none")
    assert [r["t"] for r in rows_of(quiet, quiet)] == ["", "", ""]
    # 既不标名字也没图例，就看不出哪块是哪项。
    assert quiet["label"]["visible"] is False and quiet["legends"]["visible"] is True


def test_funnel_labels_and_conversion_rates_switch_together() -> None:
    shown = spec_of(chart="funnel", items=THREE)
    assert [r["t"] for r in rows_of(shown, shown)] == ["乙 50", "甲 30", "丙 20"]
    assert shown["label"]["visible"] is True and shown["transformLabel"]["visible"] is True
    quiet = spec_of(chart="funnel", items=THREE, labels="none")
    assert quiet["label"]["visible"] is False and quiet["transformLabel"]["visible"] is False


def test_progress_without_labels_keeps_only_names() -> None:
    spec = spec_of(chart="progress", items=[["华东", 0.8]], labels="none")
    assert rows_of(spec, spec) == [{"type": "华东", "value": 0.8}]


# ---------------------------------------------------------------- 完成度与重名


@pytest.mark.parametrize(
    ("extra", "value", "text", "ratio"),
    [
        # 给了目标值按目标值算，不能当成百分数（120 会显示成 120%）。
        ({"max": 200}, 120, "60%", 0.6),
        ({"format": {"percent_input": "percent"}}, 1.2, "1.2%", 0.012),
        # 写明是比值时，超额完成的 1.6 是 160%，不是 1.6%。
        ({"format": {"percent_input": "ratio"}}, 1.6, "160%", 1),
        ({}, 45, "45%", 0.45),
        ({}, 0.45, "45%", 0.45),
    ],
    ids=["target", "percent", "ratio", "guess_percent", "guess_ratio"],
)
def test_completion_is_scaled_the_way_the_value_was_given(
    extra: dict[str, Any], value: float, text: str, ratio: float
) -> None:
    bar = spec_of(chart="progress", items=[["华东", value]], **extra)
    assert rows_of(bar, bar) == [{"type": f"华东 {text}", "value": ratio}]
    ring = spec_of(chart="ring", items=[["华东", value]], **extra)
    assert ring["indicator"]["title"]["style"]["text"] == text
    assert rows_of(ring, ring) == [{"type": "华东", "value": ratio}]


def test_completion_uses_one_scale_and_the_asked_decimals() -> None:
    # 有一项超过 1.5 就整组按百分数算：0.8 和 45 放在一起，0.8 是 0.8% 不是 80%。
    spec = spec_of(chart="progress", items=[["华东", 45], ["华南", 0.8]])
    assert [r["value"] for r in rows_of(spec, spec)] == [0.45, 0.008]
    one = {"items": [["华东", 0.4567]], "format": {"decimals": 2}}
    bar = spec_of(chart="progress", **one)
    assert rows_of(bar, bar)[0]["type"] == "华东 45.67%"
    ring = spec_of(chart="ring", **one)
    assert ring["indicator"]["title"]["style"]["text"] == "45.67%"


def test_same_named_series_and_items_stay_apart() -> None:
    series = [
        {"name": "甲", "values": [1]},
        {"name": "甲", "values": [2]},
        {"name": "甲", "values": [3]},
        {"values": [4]},
    ]
    spec = spec_of(chart="bar", x=["1月"], series=series)
    # 同名会被合成一个系列；没起名的补一个能看的名字。
    assert drawn(spec) == [
        ("bar", "甲", "1月", 1),
        ("bar", "甲(2)", "1月", 2),
        ("bar", "甲(3)", "1月", 3),
        ("bar", "系列4", "1月", 4),
    ]
    pie = spec_of(chart="pie", items=[["甲", 3], ["甲", 1]])
    assert [(band, value) for _, _, band, value in drawn(pie)] == [("甲", 3), ("甲(2)", 1)]
