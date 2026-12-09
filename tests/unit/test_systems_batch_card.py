"""The batch confirmation card: field counts, a sample that keeps rare values, one card's size."""

from __future__ import annotations

import json
import uuid
from typing import Any

from coreman.core.db.models import InteractionState
from coreman.core.systems_catalog import batch, confirm


def item(n: int, price: str) -> dict[str, Any]:
    return {
        "path_params": {"listingId": f"L{n:05d}"},
        "body": {"price": price, "title": f"商品标题 {n} " + "很长的描述" * 10},
        "target": f"挂牌 L{n:05d} 的商品" + "名" * 40,
        "before": {"price": "299.00"},
    }


def items() -> list[dict[str, Any]]:
    out = [item(n, "199.00") for n in range(997)]
    out += [item(997, "0.01"), item(998, "1.00")]
    out.append(item(5, "199.00"))  # 同一对象出现两次
    return out


def state(count: int) -> InteractionState:
    return InteractionState(
        id=uuid.uuid4(),
        kind=batch.KIND,
        state={
            "origin_task_id": 7,
            "count": count,
            "system_name": "商品后台",
            "operation_id": "updateListing",
            "summary": "修改挂牌（PUT）",
            "method": "PUT",
            "path": "/api/listings/{listingId}",
            "risk": "write",
        },
    )


def test_summary_counts_values_and_repeated_objects() -> None:
    summary = batch.summarize(items())
    price = next(f for f in summary["fields"] if f["field"] == "price")
    assert price["top"][0] == ["199.00", 998]
    assert summary["repeats"] == [[{"listingId": "L00005"}, 2]]
    lines = batch.stats_lines(summary)
    assert any(line.startswith("price：199.00（998 项）") for line in lines)
    assert any("同一对象出现多次" in line for line in lines)


def test_the_sample_keeps_rare_values_and_repeats_and_is_stable() -> None:
    rows = items()
    picked = batch.pick(rows, seed=7)
    assert len(picked) == batch.PREVIEW_MAX and picked == sorted(picked)
    prices = {rows[i]["body"]["price"] for i in picked}
    assert {"0.01", "1.00"} <= prices
    assert 5 in picked and 999 in picked
    assert batch.pick(rows, seed=7) == picked


def test_a_thousand_items_fit_one_card() -> None:
    rows = items()
    sealed = {
        "note": {"impact": "影响" * 100, "rollback": "恢复" * 100},
        "summary": batch.summarize(rows),
        "preview": [[i + 1, rows[i]] for i in batch.pick(rows, seed=7)],
    }
    staged = state(len(rows))
    assert batch.fits(staged.state, sealed)
    card = batch.render(staged.state, staged.id, sealed, "https://example.com/csv?signature=x")
    size = len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode())
    assert size <= confirm.CARD_BYTES_MAX
    text = card["body"]["elements"][0]["text"]["content"]
    assert text.startswith("共 1000 项") and "【预览" in text
    assert card["header"]["title"]["content"] == "请确认 1000 项操作"


def test_csv_cells_cannot_start_a_formula() -> None:
    assert batch._cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert batch._cell("-1") == "'-1"
    assert batch._cell({"a": 1}) == '{"a": 1}'
    assert batch._cell(None) == ""
    assert batch._cell("\t=1") == "'\t=1"


def test_the_preview_shows_the_real_parameters_beside_the_ai_name() -> None:
    row = {
        "path_params": {"listingId": "REAL-999"},
        "query": {"dryRun": False},
        "body": {"price": "1.00"},
        "target": "挂牌 L1001",
    }
    other = {"path_params": {"listingId": "L2"}, "body": {"price": "2.00"}}
    staged = state(2)
    sealed = {"note": {}, "summary": batch.summarize([row, other]), "preview": [[1, row]]}
    text = batch.render(staged.state, staged.id, sealed, None)["body"]["elements"][0]["text"][
        "content"
    ]
    assert "1. 挂牌 L1001［listingId=REAL-999，dryRun=false］  price：1.00" in text


def test_a_batch_of_one_reads_like_a_single_write() -> None:
    """The case a business user found unreadable: one item, a nested body, raw field names."""
    row = {
        "path_params": {"collectionId": 318},
        "body": {
            "collection_version": 1,
            "filter_config": {
                "version": 1,
                "visual_filter": {"enabled": False, "items": []},
                "common_filter": {"enabled": True},
            },
        },
        "target": "夏季新品 Collection",
        "before": {"filter_config": {"visual_filter": {"enabled": True}}},
    }
    staged = state(1)
    sealed = {
        "note": {"title": "发布 Collection 318，关闭可视化筛选", "impact": "前台不再显示筛选栏"},
        "labels": {
            "filter_config": "筛选配置",
            "filter_config.visual_filter": "可视化筛选",
            "filter_config.visual_filter.enabled": "启用",
        },
        "summary": batch.summarize([row]),
        "preview": [[1, row]],
    }
    card = batch.render(staged.state, staged.id, sealed, "https://example.com/csv")
    assert card["header"]["title"]["content"] == "请确认：发布 Collection 318，关闭可视化筛选"
    assert card["header"]["subtitle"]["content"] == "商品后台 · 修改挂牌"
    elements = card["body"]["elements"]
    assert elements[0]["text"]["content"] == "对象：夏季新品 Collection［collectionId=318］"
    table = elements[1]
    assert table["tag"] == "table" and table["page_size"] == len(table["rows"])
    assert {"field": "筛选配置 · 可视化筛选 · 启用", "before": "true", "after": "false"} in table[
        "rows"
    ]
    assert {"field": "筛选配置 · 可视化筛选 · items", "before": "—", "after": "（空列表）"} in (
        table["rows"]
    )
    assert {"field": "collection_version", "before": "—", "after": "1"} in table["rows"]
    assert elements[2]["text"]["content"] == "影响（AI 说明）：前台不再显示筛选栏"
    text = json.dumps(card, ensure_ascii=False)
    assert "【字段统计】" not in text and "下载全部明细" not in text and "【预览" not in text
    assert '"确认执行"' in text


def test_nested_fields_are_counted_by_their_last_level() -> None:
    rows = [
        {"body": {"config": {"enabled": n % 2 == 0, "name": "x"}}, "before": {"config": {}}}
        for n in range(4)
    ]
    summary = batch.summarize(rows)
    assert [f["field"] for f in summary["fields"]] == ["config.enabled", "config.name"]
    lines = batch.stats_lines(summary, {"config": "配置", "config.enabled": "启用"})
    assert lines[0] == "配置 · 启用：true（2 项）、false（2 项）"
    assert lines[1] == "配置 · name：x（4 项）"


def test_a_wide_batch_lists_some_fields_and_one_too_wide_does_not_fit() -> None:
    wide = [{"body": {f"字段{i}": f"值{n}" for i in range(60)}} for n in range(4)]
    staged = state(len(wide))
    sealed = {"note": {}, "summary": batch.summarize(wide), "preview": [[1, wide[0]]]}
    assert batch.fits(staged.state, sealed)
    lines = batch.stats_lines(sealed["summary"])
    assert len(lines) == batch.STATS_FIELDS_MAX + 1 and "另有 40 个字段没有列出" in lines[-1]

    huge = {"impact": "x"}
    staged.state["system_name"] = "名" * 20000
    assert not batch.fits(staged.state, {**sealed, "note": huge})


def test_lines_split_only_at_newlines_and_nan_is_refused() -> None:
    sep = "\u2028"
    data = (
        '{"body": {"a": "x' + sep + 'y"}}\r\n\n{"body": {"a": NaN}}\n{"body": {"a": " z "}}'
    ).encode()
    rows, problems, total = batch.parse(data, 10)
    assert total == 3 and [n for n, _ in rows] == [1, 4]
    assert rows[0][1].body == {"a": "x" + sep + "y"}
    assert problems == ["第 3 行：不是合法的 JSON（NaN、Infinity 也不行）"]


def test_the_progress_bar_and_the_time_left() -> None:
    assert batch.bar(0, 40) == "░" * 20 + " 0%"
    assert batch.bar(10, 40) == "█" * 5 + "░" * 15 + " 25%"
    assert batch.bar(40, 40) == "█" * 20 + " 100%"
    now = batch.utcnow()
    started = (now - batch.timedelta(seconds=120)).isoformat()
    assert batch.remaining({"started_at": started}, 100, 400, now) == "预计还需约 6 分钟。"
    assert batch.remaining({"started_at": started}, 0, 400, now) == ""
    assert batch.remaining({}, 5, 10, now) == ""
