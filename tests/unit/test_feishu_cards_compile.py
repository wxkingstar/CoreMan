import json
import re
from typing import Any

import pytest

from coreman.core.feishu_cards.compile import (
    MAX_CARD_BYTES,
    _chunks,
    compile_reply,
    count_elements,
    image_urls,
    plain_text,
    simple_cards,
    streaming_text,
    summary_of,
)
from coreman.core.feishu_cards.samples import SAMPLE_IMAGE_URL, SAMPLES
from coreman.core.feishu_cards.sanitize import validate_card
from coreman.core.feishu_cards.stream import stream_units
from coreman.core.feishu_cards.thinking import thinking_panel
from coreman.core.richtext.degrade import readable
from coreman.runtime.gateway_feishu.cards import post_content, stream_card


def tags(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["tag"]] if "tag" in node else []
        return own + [t for v in node.values() for t in tags(v)]
    if isinstance(node, list):
        return [t for v in node for t in tags(v)]
    return []


def size(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False).encode())


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_every_sample_compiles_to_valid_cards(name: str) -> None:
    compiled = compile_reply(
        SAMPLES[name], prefix=[thinking_panel("步骤")], images={SAMPLE_IMAGE_URL: "img_v3_x"}
    )
    assert compiled.problems == []
    assert compiled.rich
    assert compiled.summary
    for card in compiled.cards:
        assert validate_card(card) == []
        assert size(card) <= MAX_CARD_BYTES
    # 思考面板只在主卡最前面。
    assert compiled.cards[0]["body"]["elements"][0]["tag"] == "collapsible_panel"


def test_header_block_becomes_card_header_and_summary() -> None:
    compiled = compile_reply(SAMPLES["daily"])
    card = compiled.cards[0]
    assert card["header"]["title"]["content"] == "经营日报 · 9 月 25 日"
    assert card["header"]["template"] == "turquoise"
    assert card["config"]["summary"] == {"content": "经营日报 · 9 月 25 日"}
    assert card["config"]["width_mode"] == "fill"
    assert "header" not in tags(card["body"])
    # 副标题放正文第一行：header 里的 subtitle 在窄屏只显示一行且点不开。
    assert "subtitle" not in card["header"]
    first = card["body"]["elements"][0]
    assert first["tag"] == "div"
    assert first["text"]["content"] == "数据截至 23:59"


def test_adjacent_half_blocks_share_one_row() -> None:
    compiled = compile_reply(SAMPLES["daily"])
    rows = [
        e
        for e in compiled.cards[0]["body"]["elements"]
        if e["tag"] == "column_set" and tags(e).count("chart") == 2
    ]
    assert len(rows) == 1
    assert rows[0]["flex_mode"] == "stretch"


def test_lone_half_block_is_rendered_full_width() -> None:
    text = '```card:chart\n{"chart": "pie", "size": "half", "items": [["a", 1], ["b", 2]]}\n```'
    body = compile_reply(text).cards[0]["body"]["elements"]
    # 落单的半宽图表占整行，仍放在面板里。
    assert len(body) == 1 and tags(body[0]).count("chart") == 1
    assert body[0]["tag"] == "interactive_container"


def test_sixth_chart_degrades_to_a_data_table() -> None:
    block = '```card:chart\n{"chart": "bar", "x": ["a", "b"], "series": [{"values": [1, 2]}]}\n```'
    compiled = compile_reply("\n\n".join([block] * 6))
    card = compiled.cards[0]
    assert tags(card).count("chart") == 5
    # 第 6 个降级成数据表（数字列触发转成 table 组件），数据不丢。
    assert tags(card).count("table") == 1
    assert compiled.problems == []


def test_long_reply_spills_into_continuation_cards() -> None:
    paragraph = "这是一段很长的说明文字。" * 200
    text = "\n\n".join(f"## 第 {i} 节\n\n{paragraph}" for i in range(20))
    compiled = compile_reply(text, prefix=[thinking_panel("步骤")])
    assert len(compiled.cards) > 1
    assert compiled.problems == []
    for index, card in enumerate(compiled.cards):
        assert size(card) <= MAX_CARD_BYTES
        assert count_elements(card) <= 200
        first = card["body"]["elements"][0]["tag"]
        assert (first == "collapsible_panel") == (index == 0)
        assert ("summary" in card["config"]) == (index == 0)
    joined = json.dumps(compiled.cards, ensure_ascii=False)
    assert joined.count("第 19 节") == 1


def test_streaming_shows_placeholder_for_unfinished_block() -> None:
    text = '结论先行。\n\n```card:chart\n{"chart": "line", "x": ["a"'
    compiled = compile_reply(text, final=False)
    content = json.dumps(compiled.cards[0], ensure_ascii=False)
    assert "正在生成图表" in content
    assert '"x"' not in content
    assert "正在生成图表" in streaming_text(text)
    assert streaming_text(text).startswith("结论先行。")


def test_invalid_block_is_shown_as_code_not_dropped() -> None:
    text = '```card:kpi\n{"items": "not a list of objects"}\n```'
    content = json.dumps(compile_reply(text).cards[0], ensure_ascii=False)
    assert "```json" in content
    assert "not a list of objects" in content


def test_overlong_timeline_step_is_listed_not_shown_as_json() -> None:
    long = "见到客户时右滑。" + "字" * 200
    block = json.dumps({"steps": [{"text": long}, {"text": "拍照"}]}, ensure_ascii=False)
    text = f"```card:timeline\n{block}\n```"
    content = json.dumps(compile_reply(text).cards[0], ensure_ascii=False)
    assert "```json" not in content
    assert "steps" not in content
    assert long in content
    assert streaming_text(text) == f"1. {long}\n2. 拍照"


def test_streaming_text_degrades_finished_blocks_and_keeps_plain_text() -> None:
    assert streaming_text("普通回答，没有块。") == "普通回答，没有块。"
    text = SAMPLES["logistics"]
    shown = streaming_text(text)
    assert "```card" not in shown
    assert "鉴定通过" in shown


def test_simple_cards_have_only_markdown_and_never_truncate() -> None:
    [card] = simple_cards(SAMPLES["inspection"], prefix=[thinking_panel("x")])
    assert set(tags(card["body"]["elements"][1:])) == {"markdown"}
    assert validate_card(card) == []
    body = "".join(f"第{i}段。" * 30 + "\n\n" for i in range(2000))
    cards = simple_cards(body)
    assert len(cards) > 1
    assert all(size(c) <= MAX_CARD_BYTES and validate_card(c) == [] for c in cards)
    assert "第1999段" in json.dumps(cards[-1], ensure_ascii=False)


def test_simple_cards_budget_counts_json_escapes() -> None:
    code = "```json\n" + '{"k": "v\\n"}\n' * 3000 + "```"
    cards = simple_cards(code)
    assert all(size(c) <= MAX_CARD_BYTES for c in cards)


def test_long_code_block_is_split_on_lines_with_fences_repaired() -> None:
    code = "\n\n".join(f"# comment {i}\nx = {i}  # " + "注释" * 40 for i in range(200))
    chunks = _chunks(f"```python\n{code}\n```\n\n结尾。", 3000)
    assert len(chunks) > 2
    for chunk in chunks:
        assert chunk.count("```") % 2 == 0
    assert all(c.startswith("```python") for c in chunks[:-1])


@pytest.mark.parametrize(
    "text",
    [
        '```card:table\n{"columns": [{"key": "a"}], "rows": [{"a": "x\\ud83d"}]}\n```',
        '```card:table\n{"columns": [{"key": "a", "type": "number"}], "rows": [{"a": '
        + "9" * 400
        + "}]}\n```",
        '```card:chart\n{"chart": "radar", "x": ["a", "b", "c"], '
        '"series": [{"values": [1e308, 1, 2]}]}\n```',
        '```card:raw\n{"elements": [{"tag": "markdown", "content": "hi", "margin": NaN}]}\n```',
        '```card:kpi\n{"items": [{"label": "x", "value": Infinity}]}\n```',
    ],
)
def test_hostile_block_input_never_breaks_delivery(text: str) -> None:
    compiled = compile_reply(text)
    assert compiled.problems == []
    for card in compiled.cards:
        json.dumps(card, allow_nan=False).encode("utf-8")
    streaming_text(text).encode("utf-8")
    readable(text).encode("utf-8")
    simple_cards(text)


def test_renderer_crash_degrades_only_that_block(monkeypatch: pytest.MonkeyPatch) -> None:
    import coreman.core.feishu_cards.compile as compile_module

    def boom(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise RuntimeError("renderer bug")

    monkeypatch.setattr(compile_module, "render_kpi", boom)
    compiled = compile_reply(SAMPLES["item"])
    assert compiled.problems == []
    content = json.dumps(compiled.cards, ensure_ascii=False)
    assert "浏览" in content and "建议调到 $4,099" in content


def test_oversized_table_is_split_by_rows_not_dropped() -> None:
    wide = " | ".join(["很长的单元格内容" * 3] * 6)
    rows = "\n".join(f"| 行{i} | {wide} |" for i in range(300))
    head = "| 名称 | " + " | ".join(f"列{i}" for i in range(6)) + " |\n|" + "---|" * 7
    compiled = compile_reply(f"{head}\n{rows}\n\n结论在最后。")
    assert compiled.problems == []
    assert len(compiled.cards) > 1
    joined = json.dumps(compiled.cards, ensure_ascii=False)
    assert "行299" in joined and "结论在最后" in joined


def test_every_card_has_its_own_fallback_text() -> None:
    paragraph = "说明文字。" * 400
    text = "\n\n".join(f"## 第 {i} 节\n\n{paragraph}" for i in range(20))
    compiled = compile_reply(text)
    assert len(compiled.texts) == len(compiled.cards) > 1
    assert "第 0 节" in compiled.texts[0] and "第 19 节" in compiled.texts[-1]
    assert sum(t.count("## 第") for t in compiled.texts) == 20


def test_unclosed_block_at_the_end_keeps_following_prose() -> None:
    text = '前文。\n\n```card:note\n{"text": "口径说明"}\n后面忘了关围栏的正文。'
    content = json.dumps(compile_reply(text).cards, ensure_ascii=False)
    assert "口径说明" in content and "后面忘了关围栏的正文" in content
    assert "```json" not in content


def test_image_urls_include_item_and_column_images() -> None:
    text = (
        "![a](https://example.com/a.png)\n\n"
        '```card:item\n{"title": "t", "image": "https://example.com/b.png"}\n```\n\n'
        '```card:columns\n{"columns": [[{"type": "item", "title": "c", '
        '"image": "https://example.com/c.png"}], ["![d](https://example.com/d.png)"]]}\n```'
    )
    assert image_urls(text) == [
        "https://example.com/a.png",
        "https://example.com/b.png",
        "https://example.com/c.png",
        "https://example.com/d.png",
    ]


def test_summary_is_first_plain_sentence() -> None:
    assert summary_of("**GMV** 涨了 [12%](https://example.com)\n\n详情") == "GMV 涨了 12%"
    assert summary_of("") == ""


def test_empty_reply_still_produces_a_valid_card() -> None:
    compiled = compile_reply("")
    assert compiled.problems == []
    assert compiled.cards[0]["body"]["elements"]


def test_subtitle_repeated_as_first_body_line_is_dropped() -> None:
    header = '```card:header\n{"title": "测试通过", "subtitle": "当前模型：甲（高推理）"}\n```\n\n'
    repeated = compile_reply(header + "**当前模型**：甲（高推理）\n\n其余正文")
    body = repeated.cards[0]["body"]["elements"]
    assert [e["tag"] for e in body] == ["markdown"]
    assert json.dumps(body, ensure_ascii=False).count("甲（高推理）") == 1
    assert repeated.cards[0]["header"]["title"]["content"] == "测试通过"
    # 正文第一行不一样时副标题照常显示。
    kept = compile_reply(header + "其余正文\n\n**当前模型**：甲（高推理）")
    assert kept.cards[0]["body"]["elements"][0]["tag"] == "div"


def _block(kind: str, data: Any) -> str:
    return f"```card:{kind}\n{json.dumps(data, ensure_ascii=False)}\n```"


def _row_numbers(value: Any) -> list[int]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return [int(n) for n in re.findall(r"第(\d+)行", text)]


_BIG_MD_TABLE = "| 名称 | 说明 |\n|---|---|\n" + "\n".join(
    f"| 第{i}行 | {'字' * 80} |" for i in range(190)
)
_SMALL_CHART = {"chart": "bar", "x": ["华东"], "series": [{"name": "销量", "values": [31]}]}


@pytest.mark.parametrize("title", [None, "明细"])
def test_big_table_keeps_every_row_with_or_without_a_title(title: str | None) -> None:
    rows = [[f"第{i}行", "字" * 80] for i in range(190)]
    data = {"columns": ["名称", "说明"], "rows": rows, "title": title}
    compiled = compile_reply(_block("table", data))
    assert compiled.problems == []
    assert _row_numbers(compiled.cards) == list(range(190))
    # 某张卡被拒、改发文字时，每张各带自己那几行，也不能少。
    assert [_row_numbers(t) for t in compiled.texts] == [_row_numbers(c) for c in compiled.cards]
    shown = json.dumps(compiled.cards, ensure_ascii=False)
    assert shown.count("**明细**") == (1 if title else 0)


@pytest.mark.parametrize("rows", [50, 190])
def test_sixth_table_keeps_every_row_under_a_header(rows: int) -> None:
    small = {"columns": ["名称", "说明"], "rows": [["甲", "乙"]]}
    big = {"columns": ["名称", "说明"], "rows": [[f"第{i}行", "字" * 80] for i in range(rows)]}
    compiled = compile_reply("\n\n".join([_block("table", small)] * 5 + [_block("table", big)]))
    assert compiled.problems == []
    assert _row_numbers(compiled.cards) == list(range(rows))
    # 太长而分成几段的 Markdown 表格，每段都要有表头，否则只显示成一行行竖线。
    parts = [
        e["content"]
        for card in compiled.cards
        for e in card["body"]["elements"]
        if e["tag"] == "markdown"
    ]
    assert parts and all(p.startswith("| 名称 | 说明 |\n| --- | --- |\n| 第") for p in parts)


def test_simple_card_keeps_every_table_row() -> None:
    data = {"columns": ["名称"], "rows": [[f"第{i}行"] for i in range(50)]}
    assert _row_numbers(simple_cards(_block("table", data))) == list(range(50))


@pytest.mark.parametrize(
    "reply",
    [
        _block("columns", {"columns": [["| 渠道 | 销量 |\n|---|---|\n| 线上 | 6 |"], ["右栏"]]}),
        "\n\n".join(
            [_block("chart", _SMALL_CHART)] * 5
            + [_block("columns", {"columns": [[{"type": "chart", **_SMALL_CHART}], ["右栏"]]})]
        ),
    ],
    ids=["markdown_table", "sixth_chart"],
)
def test_table_inside_a_column_does_not_ruin_the_whole_card(reply: str) -> None:
    compiled = compile_reply(reply)
    assert compiled.problems == []
    row = compiled.cards[0]["body"]["elements"][-1]
    assert row["tag"] == "column_set"
    shown = json.dumps(row, ensure_ascii=False)
    assert "| 线上 | 6 |" in shown or "| 华东 | 31 |" in shown


@pytest.mark.parametrize("kind", ["details", "columns"])
def test_big_table_inside_a_block_is_split_to_fit(kind: str) -> None:
    if kind == "details":
        data: dict[str, Any] = {"title": "明细", "text": _BIG_MD_TABLE}
    else:
        data = {"columns": [[_BIG_MD_TABLE], ["右栏"]]}
    compiled = compile_reply(_block(kind, data))
    assert compiled.problems == []
    assert _row_numbers(compiled.cards) == list(range(190))


def test_fallback_text_of_a_split_table_is_readable() -> None:
    columns = [
        {"key": "n", "title": "名称|编号"},
        {"key": "s", "type": "tag"},
        {"key": "p", "type": "person"},
        {"key": "m", "type": "money"},
        "d",
    ]
    rows = [[f"第{i}行", "正常", "小明", 1234.5, "字" * 80] for i in range(190)]
    data = {"columns": columns, "rows": rows}
    compiled = compile_reply(_block("table", data), people={"小明": "ou_1"})
    assert len(compiled.cards) > 1
    for text in compiled.texts:
        head, _, row, *_ = text.splitlines()
        assert head == "| 名称\\|编号 | s | p | m | d |"
        assert re.match(r"\| 第\d+行 \| 正常 \| 小明 \| \$1,234\.50 \| 字", row)


def test_fallback_text_of_a_markdown_table_escapes_its_header() -> None:
    rows = "\n".join(f"| 甲{i} | 一<br>二 |" for i in range(6))
    compiled = compile_reply(f"| 名称\\|编号 | 说明 |\n|---|---|\n{rows}")
    lines = compiled.texts[0].splitlines()
    assert lines[0] == "| 名称\\|编号 | 说明 |"
    assert lines[2:] == [f"| 甲{i} | 一 二 |" for i in range(6)]


def test_split_native_table_shows_tags_as_text_in_fallback() -> None:
    table = {
        "tag": "table",
        "columns": [
            {"name": "n", "display_name": "名称", "data_type": "text"},
            {"name": "s", "display_name": "状态", "data_type": "options"},
        ],
        "rows": [
            {"n": f"第{i}行" + "字" * 80, "s": [{"text": "正常", "color": "green"}]}
            for i in range(190)
        ],
    }
    compiled = compile_reply(_block("raw", {"elements": [table]}))
    assert len(compiled.cards) > 1
    assert compiled.texts[0].splitlines()[2].endswith("字 | 正常 |")


# ---------------------------------------------------------------- @所有人

_AT_ALL = "<at id=all></at>"
_AT_ALL_REPLIES: dict[str, str] = {
    "prose": f"{_AT_ALL} 今晚发版",
    "prose_quoted": '<at id="all">所有人</at> 今晚发版',
    "prose_ids": "<at ids='all'></at> 今晚发版",
    "header": _block("header", {"title": f"{_AT_ALL} 日报"}) + f"\n\n{_AT_ALL} 正文",
    "callout": _block("callout", {"title": f"{_AT_ALL} 注意", "text": f"{_AT_ALL} 今晚发版"}),
    "kpi": _block("kpi", {"items": [{"label": "订单", "value": "1", "note": _AT_ALL}]}),
    "item": _block("item", {"title": f"{_AT_ALL} 样品", "meta": [_AT_ALL]}),
    "timeline": _block("timeline", {"steps": [{"text": f"{_AT_ALL} 发版", "time": "09:00"}]}),
    "timeline_overlong": _block("timeline", {"steps": [{"text": _AT_ALL + "字" * 600}]}),
    "table": _block(
        "table",
        {
            "title": f"{_AT_ALL} 排班",
            "columns": [
                {"key": "a", "name": "说明"},
                {"key": "b", "name": "b", "type": "markdown"},
            ],
            "rows": [{"a": f"{_AT_ALL} 早班", "b": f"{_AT_ALL} 晚班"}],
        },
    ),
    "note": _block("note", {"text": f"{_AT_ALL} 口径"}),
    "recommend": _block("recommend", {"title": f"{_AT_ALL} 今晚发", "reason": f"问 {_AT_ALL}"}),
    "details": _block("details", {"title": f"{_AT_ALL} 明细", "text": f"{_AT_ALL} 正文"}),
    "raw": _block(
        "raw",
        {
            "elements": [
                {"tag": "markdown", "content": f"{_AT_ALL} 今晚发版"},
                {"tag": "div", "text": {"tag": "lark_md", "content": _AT_ALL}},
            ],
            "fallback": f"{_AT_ALL} 今晚发版",
        },
    ),
}


def _outlets(text: str) -> dict[str, str]:
    """同一条回复在飞书各出口实际发出去的内容。"""
    outlets = {
        "final": compile_reply(text).cards,
        "streaming": [[u.text, list(u.elements)] for u in stream_units(text)],
        "stream_card": stream_card("", text),
        "simple": simple_cards(text),
        "post": [post_content(t) for t in [*compile_reply(text).texts, plain_text(text)]],
    }
    return {name: json.dumps(sent, ensure_ascii=False) for name, sent in outlets.items()}


@pytest.mark.parametrize("name", sorted(_AT_ALL_REPLIES))
def test_at_all_is_sent_as_plain_text_everywhere(name: str) -> None:
    for outlet, sent in _outlets(_AT_ALL_REPLIES[name]).items():
        assert not re.search(r"<at\b", sent), outlet
        assert "@所有人" in sent, outlet


def test_at_all_in_the_thinking_panel_is_plain_text() -> None:
    panel = json.dumps(thinking_panel(f"先提醒 {_AT_ALL}"), ensure_ascii=False)
    assert "先提醒 @所有人" in panel and "<at" not in panel


def test_at_all_inside_code_and_other_mentions_are_kept() -> None:
    kept = "示例 `<at id=all></at>`，<at id=ou_1></at> 请看"
    for outlet, sent in _outlets(kept).items():
        assert "`<at id=all></at>`" in sent, outlet
        assert "<at id=ou_1></at>" in sent, outlet
        assert "@所有人" not in sent, outlet
