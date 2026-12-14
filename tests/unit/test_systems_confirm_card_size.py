"""The systems write confirmation card stays under Feishu's card size limit."""

from __future__ import annotations

import json
import uuid
from typing import Any

from coreman.core.systems_catalog import confirm


def item(n: int, *, note: str = "改动说明" * 20) -> dict[str, Any]:
    return {
        "system": "ops",
        "system_name": "运营后台",
        "operation_id": "upsertSeries",
        "summary": "新建或更新商品系列映射（按品牌）",
        "method": "PUT",
        "path": "/api/series/{seriesId}",
        "risk": "write",
        "path_params": {"seriesId": f"S-{n}"},
        "query": {},
        "body": {"brand": "品牌", "name": f"系列 {n}", "aliases": ["别名一", "别名二"] * 10},
        "note": {
            "target": f"商品 {n} 的系列",
            "changes": [{"field": "系列", "before": None, "after": f"系列 {n}"}] * 3,
            "impact": note,
            "rollback": note,
        },
        "files": [],
        "key": str(uuid.uuid4()),
        "digest": str(n),
    }


def size(card: dict[str, Any]) -> int:
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode())


def test_a_full_batch_is_shortened_to_fit_one_card() -> None:
    items = [item(n) for n in range(confirm.MAX_ITEMS)]
    card = confirm.card(1, uuid.uuid4(), items)
    assert size(card) <= confirm.CARD_BYTES_MAX
    text = json.dumps(card, ensure_ascii=False)
    # Every item keeps its operation, object and endpoint, even when shortened.
    assert f"{confirm.MAX_ITEMS}. 新建或更新商品系列映射" in text
    assert f"商品 {confirm.MAX_ITEMS - 1} 的系列" in text
    assert f"S-{confirm.MAX_ITEMS - 1}" in text
    assert confirm.fits(items)


def test_a_small_batch_keeps_its_details() -> None:
    card = json.dumps(confirm.card(1, uuid.uuid4(), [item(1)]), ensure_ascii=False)
    assert "请求体" in card and "系列：系列 1" in card


def test_a_batch_that_cannot_fit_is_reported() -> None:
    # Path parameters are always shown in full (up to 500 characters each).
    items = [item(n) for n in range(confirm.MAX_ITEMS)]
    for entry in items:
        entry["path_params"] = {f"p{k}": "很长的路径参数" * 80 for k in range(3)}
    assert not confirm.fits(items)


def lone(body: dict[str, Any], **note: Any) -> dict[str, Any]:
    return {
        **item(1),
        "operation_id": "saveFilter",
        "summary": "保存筛选配置并发布（PUT）",
        "path_params": {"collectionId": 318},
        "body": body,
        "note": note,
        "labels": {"filter": "筛选", "filter.enabled": "启用"},
    }


def test_a_single_write_leads_with_its_sentence_and_a_field_table() -> None:
    entry = lone(
        {"filter": {"enabled": False}, "tags": ["a", "b"]},
        title="关闭 Collection 318 的筛选",
        target="夏季新品",
        changes=[{"field": "筛选开关", "key": "filter.enabled", "before": True}],
        impact="前台不再显示筛选栏",
    )
    card = confirm.card(1, uuid.uuid4(), [entry])
    assert card["header"]["title"]["content"] == "请确认：关闭 Collection 318 的筛选"
    # The AI wrote the title: the operation really called stays in the subtitle.
    assert card["header"]["subtitle"]["content"] == "运营后台 · 保存筛选配置并发布"
    elements = card["body"]["elements"]
    assert elements[0]["text"]["content"] == "对象：夏季新品［collectionId=318］"
    assert elements[1]["tag"] == "table"
    assert elements[1]["rows"] == [
        {"field": "筛选 · 启用", "before": "true", "after": "false"},
        {"field": "tags", "before": "—", "after": '2 项：["a", "b"]'},
    ]
    assert elements[2]["text"]["content"] == "影响（AI 说明）：前台不再显示筛选栏"
    assert elements[3]["tag"] == "collapsible_panel"


def test_many_fields_are_lines_and_unmatched_changes_are_the_ais_words() -> None:
    body = {f"f{n}": n for n in range(confirm.TABLE_ROWS_MAX + 2)}
    entry = lone(body, target="夏季新品", changes=[{"field": "价格", "before": 1, "after": 2}])
    card = confirm.card(1, uuid.uuid4(), [entry])
    # No title from the AI: the operation's own name.
    assert card["header"]["title"]["content"] == "请确认：保存筛选配置并发布"
    assert card["header"]["subtitle"]["content"] == "运营后台"
    divs = [e for e in card["body"]["elements"] if e["tag"] == "div"]
    text = "\n".join(e["text"]["content"] for e in divs)
    assert all(e["tag"] != "table" for e in card["body"]["elements"])
    assert "f0：0" in text and "…另有 2 个字段，见详情" in text
    assert "改动（AI 说明）：价格：1 → 2" in text


def test_note_missing_names_the_fields() -> None:
    from coreman.core.systems_catalog.proxy import Note

    assert confirm.note_missing(None, ("title", "target")) == ["note.title", "note.target"]
    assert confirm.note_missing(Note(title="改价"), ("title", "target")) == ["note.target"]
