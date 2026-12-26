"""模型写得不规范，或者降级器自己出错时：内容仍完整地显示出来，不丢、不改、不让整条回复失败。"""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from coreman.core.feishu_cards import compile as card_compiler
from coreman.core.feishu_cards.compile import (
    compile_reply,
    plain_text,
    simple_cards,
    streaming_text,
)
from coreman.core.richtext import degrade
from coreman.core.richtext.blocks import parse_json, split
from coreman.core.richtext.degrade import readable, to_markdown
from coreman.core.richtext.schema import MAX_CHART_POINTS, BlockError, validate_block
from coreman.core.wecom.stream_render import StreamView, render_wecom_stream


def block(kind: str, data: Any) -> str:
    return f"```card:{kind}\n{json.dumps(data, ensure_ascii=False)}\n```"


def body_text(cards: list[dict[str, Any]]) -> str:
    return "\n".join(
        str(e["content"]) for c in cards for e in c["body"]["elements"] if e["tag"] == "markdown"
    )


# ---------------------------------------------------------------- 修补 JSON 时的转义引号


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        # 单独一个转义引号：不能当成字符串结束，否则后面的引号全错位。
        (r'{"text": "屏幕 5\" 的",}', '屏幕 5" 的'),
        # 转义引号之间的网址、全角标点都是正文，不能当注释删掉、也不能改成半角。
        (r'{"text": "见 \"https://example.com/a\" 页",}', '见 "https://example.com/a" 页'),
        (r'{"text": "他说 \"可以，上线：今晚\"",}', '他说 "可以，上线：今晚"'),
        # 结尾是反斜杠本身，后面的引号才是真的结束。
        (r'{"text": "目录 C:\\",}', "目录 C:\\"),
        (r"{“text”: “一行\n二行 \"引\"”}", '一行\n二行 "引"'),
    ],
)
def test_escaped_quotes_survive_json_repair(raw: str, text: str) -> None:
    assert parse_json(raw) == {"text": text}
    [seg] = split(f"```card:callout\n{raw}\n```")
    assert seg.kind == "block"
    assert text in to_markdown(f"```card:callout\n{raw}\n```").replace("\n> ", "\n")


# ---------------------------------------------------------------- 图表数据形状

LINE = {"chart": "line", "x": ["一月", "二月"], "series": [{"name": "销量", "values": [1, 2]}]}


def cartesian(points: int, series: int = 1) -> dict[str, Any]:
    return {
        "chart": "bar",
        "x": [str(i) for i in range(points)],
        "series": [{"name": f"s{n}", "values": [1] * points} for n in range(series)],
    }


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        ({**LINE, "x": []}, "需要 x 和 series"),
        ({**LINE, "series": []}, "需要 x 和 series"),
        # 数据比类目多时最危险：不拒绝的话，多出来的会被悄悄截掉。
        ({**LINE, "x": ["一月"]}, "长度不一致"),
        ({**LINE, "x": ["一月", "二月", "三月"]}, "长度不一致"),
        # 每个系列都要查，不能只看第一个。
        (
            {**LINE, "series": [*LINE["series"], {"name": "退款", "values": [1, 2, 3]}]},
            "长度不一致",
        ),
        (cartesian(MAX_CHART_POINTS // 2 + 1, series=2), "数据点太多"),
        ({"chart": "funnel", "title": "漏斗"}, "需要 items"),
        ({"chart": "pie", "items": [["甲", 3], ["退款", -5]]}, "不能为负"),
        ({"chart": "donut", "items": [["甲", 3], ["退款", -5]]}, "不能为负"),
        ({"chart": "scatter", "title": "散点"}, "需要 points"),
        ({"chart": "hbar", "items": [["甲", 1]] * (MAX_CHART_POINTS + 1)}, "数据点太多"),
        ({"chart": "scatter", "points": [{"x": 1, "y": 2}] * (MAX_CHART_POINTS + 1)}, "数据点太多"),
    ],
    ids=[
        "no-x",
        "no-series",
        "more-values-than-x",
        "fewer-values-than-x",
        "second-series-too-long",
        "too-many-cartesian",
        "no-items",
        "negative-pie",
        "negative-donut",
        "no-points",
        "too-many-items",
        "too-many-points",
    ],
)
def test_misshapen_chart_is_shown_as_its_source(data: dict[str, Any], reason: str) -> None:
    with pytest.raises(BlockError, match=reason):
        validate_block("chart", data)
    compiled = compile_reply("前文\n\n" + block("chart", data) + "\n\n后文")
    text = body_text(compiled.cards)
    # 整块以原文出现，让人看得出数据不对；前后的正文照常。
    assert '"chart_spec"' not in json.dumps(compiled.cards)
    assert "前文" in text and "后文" in text
    assert text.count(json.dumps(data["chart"])) == 1
    if len(json.dumps(data, ensure_ascii=False)) < 200:
        assert json.dumps(data, ensure_ascii=False) in text


@pytest.mark.parametrize(
    "data",
    [
        LINE,
        cartesian(MAX_CHART_POINTS // 2, series=2),
        {"chart": "hbar", "items": [["甲", -1]] * MAX_CHART_POINTS},
        {"chart": "scatter", "points": [{"x": 1, "y": 2}] * MAX_CHART_POINTS},
        {"chart": "pie", "items": [["甲", 3], ["乙", 0]]},
    ],
    ids=["line", "cartesian-limit", "negative-hbar-limit", "scatter-limit", "zero-slice"],
)
def test_charts_at_the_limits_are_still_drawn(data: dict[str, Any]) -> None:
    compiled = compile_reply(block("chart", data))
    assert compiled.problems == [] and '"chart_spec"' in json.dumps(compiled.cards)


# ---------------------------------------------------------------- 推荐块的降级文字


def test_recommend_text_keeps_the_reason_and_the_alternatives() -> None:
    full = {
        "title": "先暂停手袋退货",
        "reason": "退款里 62% 来自手袋",
        "alternatives": ["给手袋加验货视频", "只对新客户收运费"],
    }
    assert to_markdown(block("recommend", full)) == (
        "⭐ 推荐：**先暂停手袋退货**\n退款里 62% 来自手袋\n\n"
        "其他办法：\n- 给手袋加验货视频\n- 只对新客户收运费"
    )
    assert to_markdown(block("recommend", {"title": "先暂停手袋退货"})) == (
        "⭐ 推荐：**先暂停手袋退货**"
    )


# ---------------------------------------------------------------- 降级器自己出错

KPI = "结论。\n\n" + block("kpi", {"items": [{"label": "订单", "value": 97}]}) + "\n\n后文"


def broken(*_args: Any, **_kwargs: Any) -> Any:
    raise TypeError("degrader bug")


def test_a_degrader_bug_shows_the_original_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(degrade, "_kpi", broken)
    # 管理台对话日志、企业微信主动消息。
    assert readable(KPI) == KPI
    # 企业微信流式回复。
    now = datetime(2026, 9, 27, tzinfo=UTC)
    view = StreamView(
        thinking_md="",
        pending_text="",
        final_text=KPI,
        is_complete=True,
        running_since=now,
        session_url=None,
    )
    out = render_wecom_stream(view, now)
    assert "结论。" in out and '"订单"' in out and "后文" in out
    # 飞书卡片被拒后改发的普通消息，和只有文字的简化卡。
    assert plain_text(KPI) == KPI
    assert '"订单"' in body_text(simple_cards(KPI))
    # 飞书流式正文：只有这一块显示原文。
    assert streaming_text(KPI) == KPI.replace("```card:kpi", "```json")


def test_a_block_that_can_neither_render_nor_degrade_shows_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(card_compiler, "render_kpi", broken)
    monkeypatch.setattr(degrade, "_kpi", broken)
    compiled = compile_reply(KPI)
    assert compiled.problems == []
    text = body_text(compiled.cards)
    assert "结论。" in text and "后文" in text
    assert '```json\n{"items": [{"label": "订单", "value": 97}]}\n```' in text


def test_a_splitter_bug_still_delivers_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(card_compiler, "split", broken)
    assert streaming_text(KPI) == KPI
    compiled = compile_reply(KPI)
    # 退成简化卡：预览文案算不出来就不写，内容照发。
    assert compiled.problems == ["compile_failed: TypeError"]
    assert "**订单**" in body_text(compiled.cards) and "后文" in body_text(compiled.cards)
    assert "summary" not in compiled.cards[0]["config"]
