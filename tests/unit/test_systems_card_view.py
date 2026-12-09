"""How a write's request reads on its confirmation card: opened nested fields, API names."""

from __future__ import annotations

from coreman.core.systems_catalog import card_view


def test_nested_objects_are_opened_and_lists_kept_whole() -> None:
    value = {"a": {"b": {"c": 1}, "d": []}, "e": {}, "f": [1, 2]}
    assert card_view.flatten(value) == [("a.b.c", 1), ("a.d", []), ("e", {}), ("f", [1, 2])]


def test_names_come_from_the_api_description() -> None:
    op = {
        "detail": {
            "parameters": [{"name": "dryRun", "in": "query", "description": "只试算，不保存"}],
            "body": {
                "schema": {
                    "properties": {
                        "filter_config": {
                            "description": "筛选配置。保存后立即生效",
                            "properties": {
                                "visual_filter": {
                                    "properties": {"enabled": {"description": "是否启用可视化筛选"}}
                                }
                            },
                        },
                        "unused": {"description": "没用到的字段"},
                    }
                }
            },
        }
    }
    names = card_view.labels(op, {"dryRun", "filter_config.visual_filter.enabled"})
    assert names == {
        "dryRun": "只试算",
        "filter_config": "筛选配置",
        "filter_config.visual_filter.enabled": "是否启用可视化筛选",
    }
    assert (
        card_view.name("filter_config.visual_filter.enabled", names)
        == "筛选配置 · visual_filter · 是否启用可视化筛选"
    )
    assert card_view.name("other.path", names) == "other.path"


def test_rows_put_the_value_before_beside_the_real_one() -> None:
    item = {
        "query": {"dryRun": False},
        "body": {"price": "1.00", "note": "", "extra": None},
        "before": {"price": "2.00"},
        "note": {"changes": [{"field": "备注", "key": "note", "before": "旧"}]},
    }
    assert card_view.rows(item, {}) == [
        ("dryRun", "—", "false"),
        ("price", "2.00", "1.00"),
        ("note", "旧", "（空字符串）"),
        ("extra", "—", "null"),
    ]
    assert card_view.unmatched(item) == []


def test_uploaded_files_are_not_rows() -> None:
    files = [{"field": "photo", "filename": "a.jpg", "bytes": 1, "sha256": "0"}]
    item = {"body": {"photo": {"upload_id": "u1"}, "title": "x"}, "files": files}
    assert card_view.fields(item) == [("title", "x")]
