"""业务系统目录给两边看的内容：AI 看到的接口参数说明，提问人看到的整批删除确认卡。"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from coreman.core.systems_catalog import batch
from coreman.core.systems_catalog.compiler import compile_spec
from tests.fakes.business_system import BASE_URL, SPEC_URL

# 接口参数说明 ------------------------------------------------------------------------------------


def body_fields(properties: dict[str, Any], **components: Any) -> dict[str, Any]:
    """一个写操作的请求体有这些字段时，AI 看到的各字段说明。"""
    spec = {
        "openapi": "3.1.0",
        "info": {"title": "库存", "version": "1"},
        "tags": [{"name": "documents", "description": "单据"}],
        "paths": {
            "/things": {
                "post": {
                    "operationId": "saveThing",
                    "tags": ["documents"],
                    "summary": "保存一个东西",
                    "x-permission": "none",
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {"type": "object", "properties": properties}
                            }
                        }
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
        "components": {"schemas": components},
    }
    detail = compile_spec(spec, spec_url=SPEC_URL, base_url=BASE_URL).compiled["operations"]
    return detail["saveThing"]["detail"]["body"]["schema"]["properties"]


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_a_field_that_may_be_one_of_several_types_lists_each_of_them(keyword: str) -> None:
    fields = body_fields(
        {
            "note": {keyword: [{"type": "string", "maxLength": 80}, {"type": "null"}]},
            "owner": {
                "description": "负责人",
                keyword: [{"$ref": "#/components/schemas/Person"}, {"type": "integer"}],
            },
        },
        Person={"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
    )
    assert fields["note"] == {keyword: [{"type": "string", "maxLength": 80}, {"type": "null"}]}
    assert fields["owner"] == {
        "description": "负责人",
        keyword: [
            {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
            {"type": "integer"},
        ],
    }


def test_too_many_alternatives_are_cut_and_the_total_is_told() -> None:
    kinds = [{"type": "string", "enum": [f"k{n}"]} for n in range(13)]
    fields = body_fields({"few": {"anyOf": kinds[:10]}, "many": {"anyOf": kinds}})
    assert len(fields["few"]["anyOf"]) == 10 and "anyOf_total" not in fields["few"]
    assert fields["many"]["anyOf"] == kinds[:10] and fields["many"]["anyOf_total"] == 13


def test_a_field_that_may_be_left_empty_keeps_its_type_and_says_so() -> None:
    fields = body_fields(
        {
            "listed": {"type": ["null", "integer"], "minimum": 1},
            "flagged": {"type": "string", "nullable": True},
            "plain": {"type": "string", "nullable": False},
            "mixed": {"type": ["string", "integer"]},
        }
    )
    assert fields["listed"] == {"type": "integer", "nullable": True, "minimum": 1}
    assert fields["flagged"] == {"type": "string", "nullable": True}
    assert fields["plain"] == {"type": "string"}
    assert fields["mixed"] == {"type": "string"}


def test_defaults_are_kept_including_false_and_zero() -> None:
    fields = body_fields(
        {
            "status": {"type": "string", "default": "draft"},
            "notify": {"type": "boolean", "default": False},
            "offset": {"type": "integer", "default": 0},
            "reason": {"type": "string", "default": None},
            "text": {"type": "string", "default": "x" * 500},
            "tags": {"type": "array", "items": {"type": "string"}, "default": ["a"]},
        }
    )
    assert fields["status"]["default"] == "draft"
    assert fields["notify"]["default"] is False
    assert fields["offset"]["default"] == 0 and fields["offset"]["default"] is not False
    # 没有可说的默认值：不写，不让 AI 误以为要填 null。
    assert "default" not in fields["reason"] and "default" not in fields["tags"]
    assert len(fields["text"]["default"]) == 200


def test_where_to_look_up_the_choices_is_kept_for_body_fields() -> None:
    fields = body_fields(
        {
            "brand": {"type": "string", "x-agent-options": "listBrands"},
            "color": {"type": "string", "x-agent-options": ["red"]},
        }
    )
    assert fields["brand"] == {"type": "string", "options": "listBrands"}
    assert fields["color"] == {"type": "string"}


def test_long_lists_of_choices_are_cut_and_the_total_is_told() -> None:
    fields = body_fields(
        {
            "few": {"type": "string", "enum": [f"b{n}" for n in range(20)]},
            "many": {"type": "string", "enum": [f"b{n}" for n in range(35)]},
        }
    )
    assert len(fields["few"]["enum"]) == 20 and "enum_total" not in fields["few"]
    assert fields["many"]["enum"] == [f"b{n}" for n in range(20)]
    assert fields["many"]["enum_total"] == 35


def test_list_items_and_free_form_fields_say_what_they_hold() -> None:
    fields = body_fields(
        {
            "lines": {
                "type": "array",
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "required": ["sku"],
                    "properties": {"sku": {"type": "string"}, "quantity": {"type": "integer"}},
                },
            },
            "labels": {"type": "object", "additionalProperties": {"type": "string"}},
            "extra": {"type": "object", "additionalProperties": True},
            "closed": {"type": "object", "additionalProperties": False},
        }
    )
    assert fields["lines"] == {
        "type": "array",
        "maxItems": 50,
        "items": {
            "type": "object",
            "required": ["sku"],
            "properties": {"sku": {"type": "string"}, "quantity": {"type": "integer"}},
        },
    }
    assert fields["labels"]["additionalProperties"] == {"type": "string"}
    assert fields["extra"]["additionalProperties"] is True
    assert "additionalProperties" not in fields["closed"]


def test_layered_models_are_merged_and_a_dangling_reference_only_loses_itself() -> None:
    fields = body_fields(
        {
            "order": {
                "allOf": [
                    {"$ref": "#/components/schemas/Order"},
                    {"$ref": "#/components/schemas/Removed"},
                    {"properties": {"memo": {"type": "string"}}},
                ]
            },
            "gone": {"$ref": "#/components/schemas/Removed"},
            "untyped": {"allOf": [{"properties": {"memo": {"type": "string"}}}]},
        },
        Base={"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}},
        Order={
            "allOf": [
                {"$ref": "#/components/schemas/Base"},
                {"required": ["sku"], "properties": {"sku": {"type": "string"}}},
            ]
        },
    )
    order = fields["order"]
    assert order["type"] == "object" and order["required"] == ["id", "sku"]
    assert set(order["properties"]) == {"id", "sku", "memo"}
    assert fields["gone"] == {"$ref": "#/components/schemas/Removed", "unresolved": True}
    # 哪一层都没写类型，但有字段：仍说明是对象。
    assert fields["untyped"] == {"type": "object", "properties": {"memo": {"type": "string"}}}


def test_models_layered_on_each_other_do_not_break_the_catalog() -> None:
    """两个模型互相引用成环：断在环上，其余字段照样说明。"""
    fields = body_fields(
        {
            "order": {"allOf": [{"$ref": "#/components/schemas/Order"}]},
            "memo": {"type": "string"},
        },
        Order={
            "allOf": [{"$ref": "#/components/schemas/Base"}],
            "properties": {"sku": {"type": "string"}},
        },
        Base={
            "allOf": [{"$ref": "#/components/schemas/Order"}],
            "properties": {"id": {"type": "string"}},
        },
    )
    assert set(fields["order"]["properties"]) == {"id", "sku"}
    assert fields["memo"] == {"type": "string"}


# 整批删除的确认卡 ---------------------------------------------------------------------------------

IRREVERSIBLE = "⚠️ 删除后无法恢复。"


def card(count: int, risk: str) -> dict[str, Any]:
    rows = [
        {"path_params": {"listingId": f"L{n}"}, "body": {"reason": "过季"}, "target": f"挂牌 {n}"}
        for n in range(count)
    ]
    meta = {
        "origin_task_id": 7,
        "count": count,
        "system_name": "商品后台",
        "operation_id": "deleteListing",
        "summary": "删除挂牌",
        "method": "DELETE",
        "path": "/api/listings/{listingId}",
        "risk": risk,
    }
    sealed = {
        "note": {},
        "summary": batch.summarize(rows),
        "preview": [[i + 1, rows[i]] for i in batch.pick(rows, seed=7)],
    }
    return batch.render(meta, uuid.UUID(int=1), sealed, None)


def buttons(rendered: dict[str, Any]) -> dict[str, str]:
    """卡上各按钮的文字和样式。"""
    [row] = [e for e in rendered["body"]["elements"] if e["tag"] == "column_set"]
    found = [column["elements"][0] for column in row["columns"]]
    return {button["text"]["content"]: button["type"] for button in found}


@pytest.mark.parametrize(("count", "confirm"), [(3, "确认执行 3 项"), (1, "确认执行")])
def test_deleting_is_announced_as_irreversible_before_anyone_confirms(
    count: int, confirm: str
) -> None:
    rendered = card(count, "destructive")
    # 写在卡片一打开就看得到的第一段里，不在折叠的详情里。
    assert IRREVERSIBLE in rendered["body"]["elements"][0]["text"]["content"].splitlines()
    assert rendered["header"]["template"] == "red"
    assert buttons(rendered) == {confirm: "danger", "取消": "default"}


@pytest.mark.parametrize(("count", "confirm"), [(3, "确认执行 3 项"), (1, "确认执行")])
def test_an_ordinary_change_is_not_dressed_up_as_a_deletion(count: int, confirm: str) -> None:
    rendered = card(count, "write")
    assert "无法恢复" not in json.dumps(rendered, ensure_ascii=False)
    assert rendered["header"]["template"] == "orange"
    assert buttons(rendered) == {confirm: "primary", "取消": "default"}
