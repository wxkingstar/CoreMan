"""调用参数按接口描述逐条检查：固定值、上下限、组合结构、附加字段，每条规则单独能拦下来。"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from coreman.core.systems_catalog.compiler import compile_spec
from coreman.core.systems_catalog.proxy import Call, build_request
from coreman.core.systems_catalog.validate import Validator
from tests.fakes.business_system import BASE_URL, SPEC_URL, extended_spec


def errors(value: Any, schema: dict[str, Any]) -> list[str]:
    return Validator({}).errors(value, schema)


def test_a_fixed_value_must_match_exactly() -> None:
    schema = {"type": "string", "const": "CNY"}
    assert errors("CNY", schema) == []
    assert errors("USD", schema) == ["$: must be 'CNY'"]


NUMBERS: list[tuple[dict[str, Any], list[float], dict[float, str]]] = [
    # 含端点：端点本身合格。
    ({"minimum": 1}, [1, 2], {0: "must be ≥ 1"}),
    ({"maximum": 10}, [10, 9], {11: "must be ≤ 10"}),
    # OpenAPI 3.0：布尔值说明端点不算在内。
    ({"minimum": 0, "exclusiveMinimum": True}, [0.01], {0: "must be > 0", -1: "must be > 0"}),
    ({"maximum": 1, "exclusiveMaximum": True}, [0.99], {1: "must be < 1", 2: "must be < 1"}),
    ({"minimum": 0, "exclusiveMinimum": False}, [0], {-1: "must be ≥ 0"}),
    ({"maximum": 1, "exclusiveMaximum": False}, [1], {2: "must be ≤ 1"}),
    # OpenAPI 3.1：直接写不含的那个端点。
    ({"exclusiveMinimum": 0}, [0.01], {0: "must be > 0"}),
    ({"exclusiveMaximum": 1}, [0.99], {1: "must be < 1"}),
]


@pytest.mark.parametrize(("bounds", "good", "bad"), NUMBERS)
def test_number_bounds_include_or_exclude_their_ends_as_declared(
    bounds: dict[str, Any], good: list[float], bad: dict[float, str]
) -> None:
    schema = {"type": "number", **bounds}
    for value in good:
        assert errors(value, schema) == [], value
    for value, said in bad.items():
        assert errors(value, schema) == [f"$: {said}"], value


def test_every_part_of_an_all_of_applies() -> None:
    schema = {
        "allOf": [
            {"type": "object", "required": ["sku"]},
            {"type": "object", "required": ["quantity"]},
        ]
    }
    assert errors({"sku": "A", "quantity": 1}, schema) == []
    assert errors({"sku": "A"}, schema) == ["$.quantity: required"]
    assert errors({"quantity": 1}, schema) == ["$.sku: required"]


@pytest.mark.parametrize("key", ["anyOf", "oneOf"])
def test_a_value_must_fit_one_of_the_shapes(key: str) -> None:
    schema = {key: [{"type": "integer"}, {"type": "object", "required": ["id"]}]}
    for good in (3, {"id": "D1"}):
        assert errors(good, schema) == []
    for bad in ("three", {"name": "D1"}):
        assert errors(bad, schema) == ["$: does not match any allowed shape"]


def test_undeclared_fields_must_fit_the_declared_extra_shape() -> None:
    schema = {
        "type": "object",
        "properties": {"note": {"type": "string"}},
        "additionalProperties": {"type": "integer", "minimum": 0},
    }
    assert errors({"note": "x", "east": 3}, schema) == []
    assert errors({"note": "x", "east": "3", "west": -1}, schema) == [
        "$.east: expected integer",
        "$.west: must be ≥ 0",
    ]


def test_the_rules_declared_in_a_description_reach_the_check() -> None:
    """从接口描述编译到检查参数走一遍：规则没在编译时丢掉，每个不合规的字段都点名。"""
    spec = copy.deepcopy(extended_spec())
    media = spec["paths"]["/api/stock/documents"]["post"]["requestBody"]["content"]
    media["application/json"]["schema"] = {
        "allOf": [
            {"type": "object", "required": ["unit"]},
            {
                "type": "object",
                "properties": {
                    "currency": {"const": "CNY"},
                    "unit": {"oneOf": [{"enum": ["box"]}, {"enum": ["piece"]}]},
                    "price": {"type": "number", "minimum": 0, "exclusiveMinimum": True},
                    "discount": {"type": "number", "exclusiveMaximum": 1},
                },
                "additionalProperties": {"type": "string"},
            },
        ]
    }
    catalog = compile_spec(spec, spec_url=SPEC_URL, base_url=BASE_URL).compiled

    def problems(body: dict[str, Any]) -> list[str]:
        args = Call(system="stock", operation_id="createDraft", body=body)
        return build_request(catalog["operations"]["createDraft"], catalog["defs"], args)[3]

    good = {"currency": "CNY", "unit": "box", "price": 0.5, "discount": 0.9, "memo": "加急"}
    assert problems(good) == []
    assert problems({"memo": "加急"}) == ["body.unit: required"]
    assert problems({"currency": "USD", "unit": "kg", "price": 0, "discount": 1, "memo": 7}) == [
        "body.currency: must be 'CNY'",
        "body.unit: does not match any allowed shape",
        "body.price: must be > 0",
        "body.discount: must be < 1",
        "body.memo: expected string",
    ]
