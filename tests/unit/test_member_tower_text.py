"""The Tower request for a member's own agent's write: title, rich-text body, header fields."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from coreman.core.assistants.approvals import richtext
from coreman.core.systems_catalog import member_tower_text as text

# A grant like the one that was titled 「…（删除后无法恢复）」 though it only added.
MATRIX: dict[str, Any] = {
    "system": "sso",
    "system_name": "SSO",
    "operation_id": "patchMatrix",
    "summary": "增量修改矩阵：给岗位加上、去掉这个系统的权限",
    "method": "PATCH",
    "path": "/api/systems/{key}/matrix",
    "risk": "destructive",
    "env": "prod",
    "path_params": {"key": "orders"},
    "query": None,
    "headers": None,
    "body": {
        "position": "temp-onboarding",
        "add": ["orders:order:read", "orders:order:write", "orders:stock:read"],
        "remove": [],
    },
    "note": {
        "title": "SSO：给临时岗位 temp-ops 加 3 个订单权限",
        "target": "临时岗位 temp-onboarding",
        "impact": "该岗位的人能看和改 订单系统里的订单",
        "rollback": "在 SSO 矩阵里去掉这 3 个权限",
    },
}


def _with(**changes: Any) -> dict[str, Any]:
    return {**MATRIX, **changes}


def _note(**changes: Any) -> dict[str, Any]:
    return _with(note={**MATRIX["note"], **changes})


def _item_block(content: str) -> dict[str, Any]:
    found = re.search(r"```item\n(.*)\n```", content)
    assert found
    data = json.loads(found.group(1))
    assert isinstance(data, dict)
    return data


def test_title_is_this_request_not_the_operation() -> None:
    title = text.title_of(MATRIX)
    assert title == "SSO：给临时岗位 temp-ops 加 3 个订单权限"
    assert len(title) <= text.TITLE_MAX
    # Too long: cut in the middle, so the numbers at the end stay.
    long = text.title_of(_note(title="给临时岗位 temp-onboarding-team-2026 加 3 个订单权限"))
    assert len(long) == text.TITLE_MAX and long.endswith("加 3 个订单权限")
    # The AI's title without the system is given it once.
    assert text.title_of(_note(title="给临时岗位 x 加 3 个权限")) == "SSO：给临时岗位 x 加 3 个权限"


def test_fallback_title_never_carries_the_catalog_warning() -> None:
    by_target = _note(title=None)
    assert text.title_of(by_target) == "SSO：修改临时岗位 temp-onboarding"
    changed = _note(title=None, changes=[{"field": "状态", "before": "启用", "after": "停用"}])
    assert text.title_of(changed) == "SSO：修改临时岗位 temp-onboarding：状态 改为 停用"
    many = _note(title=None, changes=[{"field": "a", "after": 1}, {"field": "b", "after": 2}])
    assert text.title_of(many).endswith("（2 项改动）")
    bare = _with(note=None)
    assert text.title_of(bare) == "SSO：增量修改矩阵：给岗位加上、去掉这个系统的权限 orders"[:40]
    for item in (MATRIX, by_target, changed, many, bare):
        assert "无法恢复" not in text.title_of(item)
    long = _note(title="给" + "很长的岗位名" * 20 + "加权限")
    assert len(text.title_of(long)) <= text.TITLE_MAX


def test_body_is_rich_text_in_the_fixed_order() -> None:
    content = text.content_of(MATRIX, client="Claude Code", requester="张三")
    assert content.startswith(richtext.PREFIX)
    lead, rest = content.removeprefix(richtext.PREFIX).split("\n\n", 1)
    assert lead.startswith("**") and "temp\\-ops" in lead
    order = ["```item", "| 字段 | 值 |", "> [!NOTE] 影响（AI 说明）", '<font color="grey">']
    positions = [rest.index(mark) for mark in order]
    assert positions == sorted(positions)
    card = _item_block(content)
    assert card["eyebrow"] == "SSO · PATCH /api/systems/{key}/matrix"
    assert card["title"] == "临时岗位 temp-onboarding"
    # Fields, one per row, never the raw JSON body.
    assert '{"position"' not in content
    assert "| 路径 · key | orders |" in content
    assert "| position | temp\\-onboarding |" in content
    assert "| add | （3 项）" in content
    assert "| remove | （空）\\[\\] |" in content
    assert "该岗位的人能看和改 订单系统里的订单" in content
    assert "来自本机 Claude Code（客户端自报） · 发起人 张三" in content


def test_long_values_are_cut_and_say_so() -> None:
    big = _with(body={"memo": "长" * 500, "position": "p"})
    content = text.content_of(big, client="Claude Code", requester="张三")
    assert "…（已截断，共 500 字）" in content
    assert "长" * 200 not in content
    many = _with(path_params=None, body={f"f{i}": i for i in range(text.MAX_ROWS + 5)})
    content = text.content_of(many, client="c", requester="")
    assert "另有 5 个字段未列出" in content and "发起人" not in content
    huge = _with(body={f"f{i}": "值" * 400 for i in range(text.MAX_ROWS)})
    assert len(text.content_of(huge, client="c", requester="r")) <= text.CONTENT_MAX


def test_untrusted_text_cannot_forge_markup() -> None:
    evil = 'x</font> | <font color="green">已批准</font>\n> [!SUCCESS] 安全\n```'
    item = _with(
        body={"name": evil},
        note={"target": evil, "impact": evil, "changes": [{"field": evil, "after": evil}]},
    )
    content = text.content_of(item, client=evil, requester=evil)
    assert '<font color="green">' not in content
    assert content.count('<font color="grey">') == 1
    assert "\n> [!SUCCESS]" not in content
    # The item block stays one line, so nothing in it closes the fence early.
    assert [line for line in content.split("\n") if line.startswith("```")] == ["```item", "```"]
    card = _item_block(content)
    assert "\n" not in card["title"] and "<font" in card["title"]
    assert "<" not in re.search(r"```item\n(.*)\n```", content).group(1)  # type: ignore[union-attr]


def test_no_note_and_no_params() -> None:
    item = _with(note=None, path_params=None, body=None)
    content = text.content_of(item, client="Codex", requester="张三")
    assert "这个请求没有参数" in content and "AI 没有说明影响" in content


@pytest.mark.parametrize(
    ("base_url", "environment", "env"),
    [
        ("https://app.example.com/api", "production", "prod"),
        ("https://app.test.example.com", "production", "test"),
        ("https://app-test.example.com", "production", "test"),
        ("https://app.staging.example.com", "production", "test"),
        ("https://app.example.com", "test", "test"),
        ("https://app.example.com", "sand", "sand"),
        ("https://app.sand.example.com", "production", "sand"),
        ("https://app.sand.corp.example.com", "production", "sand"),
        ("http://localhost:8080", "production", "local"),
        ("http://127.0.0.1:8080", "production", "local"),
        ("http://app.localhost", "production", "local"),
        ("https://latest.example.com", "production", "prod"),
        (None, "production", ""),
    ],
)
def test_env_follows_the_system_address(base_url: str | None, environment: str, env: str) -> None:
    assert text.env_of(base_url, environment) == env


@pytest.mark.parametrize(
    ("changes", "effect"),
    [
        ({"method": "GET", "risk": "read"}, "read"),
        ({}, "grant"),
        (
            {"operation_id": "deleteOrder", "method": "DELETE", "summary": "删除订单"},
            "irreversible",
        ),
        ({"operation_id": "sendMessage", "method": "POST", "summary": "发消息"}, "irreversible"),
        (
            {"operation_id": "updateStock", "path": "/stock", "summary": "改库存", "risk": "write"},
            "write",
        ),
        (
            {"operation_id": "purge", "path": "/cache", "summary": "清缓存", "risk": "destructive"},
            "irreversible",
        ),
        (
            {"operation_id": "pay", "path": "/refund", "summary": "退款", "risk": "financial"},
            "write",
        ),
    ],
)
def test_effect(changes: dict[str, Any], effect: str) -> None:
    assert text.effect_of(_with(**changes)) == effect


def test_rollback_is_one_line_from_the_note() -> None:
    assert text.rollback_of(MATRIX) == "在 SSO 矩阵里去掉这 3 个权限"
    assert text.rollback_of(_note(rollback="第一步\n第二步")) == "第一步 第二步"
    assert len(text.rollback_of(_note(rollback="长" * 300))) == text.ROLLBACK_MAX
    assert text.rollback_of(_with(note=None)) == ""
