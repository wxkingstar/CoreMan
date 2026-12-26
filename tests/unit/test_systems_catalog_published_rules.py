"""公开的 Spectral 规则和平台自己的接入检查，对同一份描述文件要给出同样的结论。

预期值都从公开的规则文件里取，两边任何一边单独改了长度、格式或允许的取值，这里就会失败。
"""

from __future__ import annotations

import re
import string
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

from coreman.core.systems_catalog.lint import lint
from tests.fakes.business_system import ROOT

PUBLISHED = yaml.safe_load(
    (ROOT / "web/public/integration/business-system-contract.spectral.yaml").read_text("utf-8")
)
RULES = PUBLISHED["rules"]
HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


def document(op: dict[str, Any] | None = None, method: str = "get", **root: Any) -> dict[str, Any]:
    """一份通过全部检查的最小描述文件，按需换掉其中一处。"""
    operation = {
        "operationId": "getThing",
        "tags": ["documents"],
        "summary": "取一个东西",
        "x-permission": "none",
        "responses": {"200": {"description": "OK"}},
        **(op or {}),
    }
    return {
        "openapi": "3.0.3",
        "info": {"title": "库存", "version": "1"},
        "x-agent": {"permissions": {"operationId": "getMe", "pointer": "/data"}},
        "tags": [{"name": "documents", "description": "单据"}],
        "paths": {"/things": {method: operation}},
        **root,
    }


def tagged(**extra: Any) -> dict[str, Any]:
    return document(tags=[{"name": "documents", "description": "单据", **extra}])


def with_schema(schema: dict[str, Any], *, method: str = "get", code: str = "200") -> Any:
    content = {"application/json": {"schema": schema}}
    return document({"responses": {code: {"description": "OK", "content": content}}}, method)


def grouped(**extra: Any) -> dict[str, Any]:
    return document(**{"x-tagGroups": [{"name": "仓库", "tags": ["documents"], **extra}]})


def reported(doc: dict[str, Any]) -> set[str]:
    return {finding["rule"] for finding in lint(doc)}


def steps(rule: str) -> list[dict[str, Any]]:
    """规则的 `then`，统一成列表；直接沿用 Spectral 内置规则的只写了级别，没有 `then`。"""
    if isinstance(RULES[rule], str):
        return []
    then = RULES[rule]["then"]
    return then if isinstance(then, list) else [then]


def option(rule: str, name: str) -> Any:
    """规则里某个函数选项的值，例如 `pattern` 的 `match`。"""
    options = [step.get("functionOptions", {}) for step in steps(rule)]
    [value] = [each[name] for each in options if name in each]
    return value


def test_the_base_document_is_clean() -> None:
    assert lint(document()) == []


# 长度与个数上限 --------------------------------------------------------------

LIMITS: dict[tuple[str, str], Callable[[int], dict[str, Any]]] = {
    ("contract-summary", "max"): lambda n: document({"summary": "字" * n}),
    ("contract-tag-description", "max"): lambda n: tagged(description="字" * n),
    ("contract-enum-size", "max"): lambda n: with_schema(
        {"type": "string", "enum": [f"v{i}" for i in range(n)]}
    ),
    ("contract-operation-x-agent", "properties.hint.maxLength"): lambda n: document(
        {"x-agent": {"hint": "字" * n}}
    ),
    ("contract-operation-x-agent", "properties.aliases.maxItems"): lambda n: document(
        {"x-agent": {"aliases": ["别名"] * n}}
    ),
    ("contract-operation-x-agent", "properties.aliases.items.maxLength"): lambda n: document(
        {"x-agent": {"aliases": ["字" * n]}}
    ),
    ("contract-root-x-agent", "properties.guide.maxLength"): lambda n: document(
        **{"x-agent": {**document()["x-agent"], "guide": "字" * n}}
    ),
    ("contract-tag-extensions", "properties.x-displayName.maxLength"): lambda n: tagged(
        **{"x-displayName": "字" * n}
    ),
    (
        "contract-tag-extensions",
        "properties.x-agent.properties.aliases.maxItems",
    ): lambda n: tagged(**{"x-agent": {"aliases": ["别名"] * n}}),
    (
        "contract-tag-extensions",
        "properties.x-agent.properties.aliases.items.maxLength",
    ): lambda n: tagged(**{"x-agent": {"aliases": ["字" * n]}}),
    (
        "contract-tag-extensions",
        "properties.x-agent.properties.limits.maxLength",
    ): lambda n: tagged(**{"x-agent": {"limits": "字" * n}}),
    ("contract-tag-groups", "items.properties.name.maxLength"): lambda n: grouped(name="字" * n),
    ("contract-tag-groups", "items.properties.description.maxLength"): lambda n: grouped(
        description="字" * n
    ),
}


def published_limits() -> dict[tuple[str, str], int]:
    """规则文件里出现的全部上限：（规则名，在选项里的位置）→ 数值。"""

    def walk(node: Any, where: tuple[str, ...]) -> Iterator[tuple[tuple[str, ...], int]]:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("max", "maxLength", "maxItems"):
                    yield (*where, key), value
                else:
                    yield from walk(value, (*where, key))

    found: dict[tuple[str, str], int] = {}
    for name in RULES:
        for step in steps(name):
            options = step.get("functionOptions", {})
            for where, value in walk(options.get("schema", options), ()):
                found[(name, ".".join(where))] = value
    return found


def test_every_published_limit_has_a_boundary_case() -> None:
    assert set(published_limits()) == set(LIMITS)


@pytest.mark.parametrize("key", list(LIMITS), ids=lambda key: ":".join(key))
def test_limits_have_the_same_value_on_both_sides(key: tuple[str, str]) -> None:
    rule, build, limit = key[0], LIMITS[key], published_limits()[key]
    assert reported(build(limit)) == set()
    assert reported(build(limit + 1)) == {rule}


# 必填项 --------------------------------------------------------------


def without(doc: dict[str, Any], *path: str | int) -> dict[str, Any]:
    """去掉文档里的一个字段。"""
    node: Any = doc
    for part in path[:-1]:
        node = node[part]
    del node[path[-1]]
    return doc


OPERATION = ("paths", "/things", "get")
JSON_BODY = (*OPERATION, "responses", "200", "content", "application/json")
UNDESCRIBED = {"name": "page", "in": "query", "schema": {"type": "integer"}}

MISSING: dict[tuple[str, str], Callable[[], dict[str, Any]]] = {
    ("contract-summary", "summary"): lambda: without(document(), *OPERATION, "summary"),
    ("contract-permission", "x-permission"): lambda: without(
        document(), *OPERATION, "x-permission"
    ),
    ("contract-root-permissions", "x-agent.permissions"): lambda: without(
        document(), "x-agent", "permissions"
    ),
    ("contract-tag-description", "description"): lambda: without(
        document(), "tags", 0, "description"
    ),
    ("contract-parameter-description", "description"): lambda: document(
        {"parameters": [UNDESCRIBED]}
    ),
    ("contract-success-schema", "schema"): lambda: without(
        with_schema({"type": "string"}), *JSON_BODY, "schema"
    ),
}


def test_the_same_fields_are_required() -> None:
    required = {
        (name, step["field"])
        for name in RULES
        for step in steps(name)
        if step["function"] == "truthy"
    }
    assert required == set(MISSING)
    for (rule, field), build in MISSING.items():
        assert reported(build()) == {rule}, field


# 名字与文字的格式 --------------------------------------------------------------


def test_operation_names_follow_the_published_pattern() -> None:
    pattern = re.compile(option("contract-operation-id-pattern", "match"))
    characters = string.printable + "操é"
    names = [*characters, *("a" + c + "a" for c in characters)]
    names += ["a" * length for length in range(1, 300)]
    for name in names:
        rejected = "contract-operation-id-pattern" in reported(document({"operationId": name}))
        assert rejected == (pattern.search(name) is None), name


def test_ticket_numbers_in_summaries_follow_the_published_pattern() -> None:
    pattern = re.compile(option("contract-summary-plain", "notMatch"))
    samples = ["REQ-2231 作废单据", "作废单据（D-17）", "作废 A1-2 单据", "作废单据", "req-12 作废"]
    samples += ["UTF-8 导出", "X-ray 检查", "1-2 天内的单据", "REQ 12 作废", "REQ- 作废", "2A-1 区"]
    verdicts = {text: pattern.search(text) is not None for text in samples}
    assert set(verdicts.values()) == {True, False}
    for text, flagged in verdicts.items():
        assert ("contract-summary-plain" in reported(document({"summary": text}))) == flagged, text


def test_references_follow_the_published_pattern() -> None:
    pattern = re.compile(option("contract-local-refs", "match"))
    samples = ["#/components/schemas/A", "#/tags/0", "#A", "#", "a.yaml#/A", "/#/a", " #/a"]
    samples += ["https://example.com/a.json", "https://example.com/a.json#/A"]
    for ref in samples:
        doc = with_schema({"type": "array", "items": {"$ref": ref}})
        rejected = "contract-local-refs" in reported(doc)
        assert rejected == (pattern.search(ref) is None), ref


# 允许的键、取值和类型 --------------------------------------------------------------

# 每个位置都换着放这些值；公开规则说行的平台也要放行，说不行的平台也要报。
VALUES: list[Any] = ["", " ", "a:b", "/data", "none", "system", 0, 1, True, False, {}, {"a": "b"}]
VALUES += [[], [""], [" "], ["a:b"], ["a:b", "none"], ["a:b", ""], ["a:b", 1], ["documents"]]
WORDS = ["read", "write", "destructive", "financial", "system", "platform", "admin", "delete"]


def agent_samples() -> list[Any]:
    keys = [*option("contract-operation-x-agent", "schema")["properties"], "guide", "note"]
    return [*VALUES, *({key: value} for key in keys for value in [*VALUES, *WORDS, None])]


def root_samples() -> list[Any]:
    good = {"operationId": "getMe", "pointer": "/data"}
    broken = [{"operationId": "getMe"}, {"pointer": "/data"}, {**good, "method": "GET"}]
    broken += [{**good, "operationId": value} for value in VALUES]
    broken += [{**good, "pointer": value} for value in [*VALUES, "data", "#/data"]]
    samples: list[Any] = [{}, {"permissions": good}, {"permissions": good, "hint": "x"}, *VALUES]
    samples += [{"permissions": value} for value in [*broken, *VALUES]]
    return samples + [{"permissions": good, "guide": value} for value in VALUES]


def tag_samples() -> list[Any]:
    extra: list[dict[str, Any]] = [{}, {"externalDocs": {"url": "https://example.com"}}]
    extra += [{"x-displayName": value} for value in [*VALUES, None]]
    extra += [{"x-agent": value} for value in [*VALUES, None]]
    for key in ("aliases", "limits", "hint"):
        extra += [{"x-agent": {key: value}} for value in [*VALUES, None]]
    return [{"name": "documents", "description": "单据", **item} for item in extra]


def group_samples() -> list[Any]:
    good = {"name": "仓库", "tags": ["documents"]}
    groups: list[Any] = [good, {"name": "仓库"}, {"tags": ["documents"]}, {**good, "note": "x"}]
    for key in ("name", "tags", "description"):
        groups += [{**good, key: value} for value in [*VALUES, None]]
    return [*VALUES, None, *([group] for group in groups)]


SHAPES: dict[str, tuple[list[Any], Callable[[Any], dict[str, Any]]]] = {
    "contract-permission": (
        [*VALUES, None],
        lambda value: document({"x-permission": value}),
    ),
    # 平台另外要求列表里包含 x-permission 的那个码，规则文件里写明了，所以样本都带上它。
    "contract-permission-any": (
        [value for value in [*VALUES, None] if not isinstance(value, list) or "a:b" in value]
        + [[], ["a:b", "c:d"], ["a:b", " "]],
        lambda value: document({"x-permission": "a:b", "x-permission-any": value}),
    ),
    "contract-operation-x-agent": (
        [*agent_samples(), None],
        lambda value: document({"x-agent": value}),
    ),
    "contract-root-x-agent": (root_samples(), lambda value: document(**{"x-agent": value})),
    "contract-tag-extensions": (tag_samples(), lambda value: document(tags=[value])),
    "contract-tag-groups": (group_samples(), lambda value: document(**{"x-tagGroups": value})),
    "contract-success-schema": ([{}, True, {"type": "string"}, {"type": "object"}], with_schema),
    "contract-success-not-free-form": (
        [
            {"type": "object"},
            {"type": "object", "additionalProperties": True},
            {"type": "object", "properties": {"a": {"type": "string"}}},
            *({"type": "object", key: [{"type": "object"}]} for key in ("allOf", "oneOf", "anyOf")),
            {"type": "object", "required": ["a"]},
            {"type": "array", "items": {"type": "object"}},
            {"type": "string"},
            {"allOf": [{"type": "object"}]},
        ],
        with_schema,
    ),
}


@pytest.mark.parametrize("rule", list(SHAPES))
def test_shapes_get_the_same_verdict_on_both_sides(rule: str) -> None:
    samples, build = SHAPES[rule]
    validator = Draft202012Validator(option(rule, "schema"))
    verdicts = [validator.is_valid(value) for value in samples]
    assert set(verdicts) == {True, False}
    for value, valid in zip(samples, verdicts, strict=True):
        assert (rule not in reported(build(value))) == valid, value


def test_every_published_schema_rule_is_compared() -> None:
    by_schema = {name for name in RULES if any(s["function"] == "schema" for s in steps(name))}
    assert by_schema == set(SHAPES)


# 检查范围 --------------------------------------------------------------


def methods_in(alias: str) -> set[str]:
    [path] = PUBLISHED["aliases"][alias]
    found = re.search(r"\$\.paths\[\*\]\[([a-z,]+)\]", path)
    assert found is not None
    return set(found.group(1).split(","))


@pytest.mark.parametrize("method", HTTP_METHODS)
def test_the_same_http_methods_are_checked(method: str) -> None:
    unsummarized = reported(document({"summary": ""}, method))
    assert ("contract-summary" in unsummarized) == (method in methods_in("Operation"))
    loose = reported(with_schema({"type": "object"}, method=method))
    assert ("contract-success-not-free-form" in loose) == (method in methods_in("JsonSuccess"))


def test_the_same_status_codes_count_as_success() -> None:
    [path] = PUBLISHED["aliases"]["JsonSuccess"]
    found = re.search(r"match\(/(.+?)/\)", path)
    assert found is not None
    success = re.compile(found.group(1))
    for code in ("200", "201", "204", "299", "2XX", "20", "2000", "302", "400", "500", "default"):
        flagged = "contract-success-not-free-form" in reported(
            with_schema({"type": "object"}, code=code)
        )
        assert flagged == (success.search(code) is not None), code


@pytest.mark.parametrize("place", ["components", "parameters", "responses"])
def test_enums_and_references_are_checked_anywhere_in_the_document(place: str) -> None:
    assert RULES["contract-enum-size"]["given"] == "$..enum"
    assert RULES["contract-local-refs"]["given"] == "$..$ref"
    size = option("contract-enum-size", "max") + 1
    schema = {
        "type": "object",
        "properties": {
            "state": {"type": "string", "enum": [f"v{i}" for i in range(size)]},
            "owner": {"$ref": "a.yaml#/A"},
        },
    }
    if place == "components":
        doc = document(components={"schemas": {"Thing": schema}})
    elif place == "parameters":
        page = {**UNDESCRIBED, "description": "筛选条件", "schema": schema}
        doc = document({"parameters": [page]})
    else:
        doc = with_schema(schema)
    assert reported(doc) == {"contract-enum-size", "contract-local-refs"}
