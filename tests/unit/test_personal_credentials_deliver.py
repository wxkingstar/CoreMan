"""直接投递的纯函数部分：请求形状、结果脱敏、文案，以及目录对 `secret_fields` 的编译与检查。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from coreman.core.personal_credentials import cards, deliver, policy
from coreman.core.personal_credentials.policy import CredentialError
from coreman.core.systems_catalog import lint as contract
from coreman.core.systems_catalog.compiler import COMPILER_VERSION, compile_spec
from tests.fakes.business_system import BASE_URL, SPEC_URL

FIELD = {"key": "DEMO_SECRET", "label": "Demo 密码", "secret": True}
DELIVER = {"system": "demo", "operation_id": "setDemoSecret", "field": "secret"}


def body(**change: Any) -> dict[str, Any]:
    return {"fields": [FIELD], "purpose": "设置 Demo 密码", "deliver": DELIVER, **change}


def test_a_delivery_request_parses() -> None:
    parsed = policy.parse_request(body())
    assert parsed.deliver is not None and parsed.deliver.field == "secret"
    assert parsed.save is False


@pytest.mark.parametrize(
    "change",
    [
        {"save": True},
        {"fields": [FIELD, {**FIELD, "key": "DEMO_OTHER"}]},
        {"fields": [{**FIELD, "secret": False}]},
        {"deliver": {**DELIVER, "body": {"secret": "x"}}},
        {"deliver": {**DELIVER, "headers": {"X": "1"}}},
        {"deliver": {**DELIVER, "field": ""}},
    ],
)
def test_delivery_shape_is_enforced(change: dict[str, Any]) -> None:
    with pytest.raises(CredentialError):
        policy.parse_request(body(**change))


def test_outcome_replaces_the_value_in_every_form() -> None:
    value = 'p"w\\x-123456'
    result = {
        "system": "demo",
        "operation_id": "setDemoSecret",
        "status": 400,
        "ok": False,
        "data": {"echo": value, "nested": [value]},
        "content_trust": "system_returned_data",
    }
    got = deliver.outcome(result, value)
    assert got["status"] == 400 and got["ok"] is False
    assert value not in got["brief"] and json.dumps(value)[1:-1] not in got["brief"]
    assert got["brief"].count(deliver.REDACTED) == 2
    long = deliver.outcome({"ok": True, "status": 200, "text": "x" * 5000}, value)
    assert len(long["brief"]) <= deliver.BRIEF_MAX + 1


def test_delivery_texts_name_the_target_and_never_the_value() -> None:
    target = deliver.label({"system": "demo", "system_name": "Demo", "summary": "设置密码"})
    assert target == "「Demo」的「设置密码」"
    note = cards.security_note("小助手", save=False, target=target)
    assert "直接提交给「Demo」的「设置密码」" in note and "不发送给 AI 模型" in note
    assert "请勿在此填写" not in note
    assert "请勿在此填写" in cards.security_note("小助手", save=False)
    stored = {
        "system": "demo",
        "operation_id": "setDemoSecret",
        "outcome": {"status": 200, "ok": True, "brief": '{"status": 200}'},
    }
    resumed = cards.delivered_resume_text(stored, "帮我设置一下")
    assert "demo.setDemoSecret" in resumed and "HTTP 200" in resumed and "帮我设置一下" in resumed
    assert "成功" in cards.result_line(target, {"ok": True, "status": 200})
    assert "核对" in cards.result_line(target, {"ok": False, "maybe_sent": True})


def spec_with(agent: Any) -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Demo", "version": "1"},
        "tags": [{"name": "secrets", "description": "密码"}],
        "paths": {
            "/secrets/{id}": {
                "put": {
                    "operationId": "setDemoSecret",
                    "tags": ["secrets"],
                    "summary": "设置密码",
                    "x-permission": "demo:secret:write",
                    "x-agent": agent,
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "description": "编号",
                            "schema": {"type": "string"},
                        }
                    ],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"secret": {"type": "string"}},
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }


def test_compiler_keeps_secret_fields_and_lint_checks_them() -> None:
    assert COMPILER_VERSION >= 6
    good = spec_with({"secret_fields": ["secret"]})
    out = compile_spec(good, spec_url=SPEC_URL, base_url=BASE_URL)
    assert out.compiled["operations"]["setDemoSecret"]["secret_fields"] == ["secret"]
    assert not [f for f in contract.lint(good) if f["rule"] == "contract-operation-x-agent"]
    for bad in ([], [""], "secret", [1]):
        found = contract.lint(spec_with({"secret_fields": bad}))
        assert any(f["rule"] == "contract-operation-x-agent" for f in found), bad
    plain = compile_spec(spec_with({"risk": "write"}), spec_url=SPEC_URL, base_url=BASE_URL)
    assert plain.compiled["operations"]["setDemoSecret"]["secret_fields"] == []
