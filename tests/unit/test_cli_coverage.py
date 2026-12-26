"""管理接口都要有 coreman 命令：新接口、写接口的新字段没有对应命令时这里失败。

按命令行源码里的字符串比对：接口路径的资源前缀（/api/admin/bots、/api/me）和其后每个字面段
（switch-relay、followups）都要出现在 coreman/admin_cli 的字符串里；写接口请求体的每个字段
名也要出现。确实不该做成命令的，写进下面的豁免表并写明原因。只比对字符串，挡得住「忘了做」，
挡不住故意绕过；参数是否真的传对由各命令自己的测试保证。
"""

from __future__ import annotations

import ast
import base64
from functools import cache
from pathlib import Path
from typing import Any

from coreman.api.main import create_app
from coreman.core.config import Settings

CLI_DIR = Path(__file__).resolve().parents[2] / "coreman" / "admin_cli"
PREFIXES = ("/api/admin/", "/api/me/", "/api/self-reminders")
WRITE_METHODS = ("post", "put", "patch")

# 路径前缀 → 不做成命令的原因。
ROUTE_EXEMPT = {
    "/api/me/advice": "使用建议只对本人在管理台里的登录开放（in_person、interactive_user）",
    "/api/me/assistant": "个人助理的内容只对本人在管理台里的登录开放，命令行一律拒绝（in_person）",
    "/api/me/credential-items": "只对管理台本人的登录开放（interactive_user），远程命令行会被拒绝",
    "/api/me/credential-bots": "管理台凭证页的候选员工列表，只对本人登录开放",
    "/api/me/api-token-bots": "管理台建令牌时的候选员工列表；命令行直接写员工名",
    "/api/admin/auth/logout": "管理台网页登录的退出；命令行用 coreman logout 吊销本机令牌",
    "/api/admin/work-tasks/{code}/attachments/{attachment_id}/thumbnail": (
        "任务页显示图片附件用的小图；命令行取附件用 download"
    ),
    "/api/admin/model-providers": "外部模型供应商只在管理台维护，命令行暂不提供",
    "/api/admin/relay-servers/{relay_id}/provider-bindings": (
        "外部供应商绑定只在管理台维护，命令行暂不提供"
    ),
    "/api/admin/relay-servers/{relay_id}/subscription-models": (
        "订阅模型开关随管理台实例页维护，命令行暂不提供"
    ),
}
# 「方法 路径」→ {字段: 原因}；"*" 表示整个请求体都不逐项对应参数。
FIELD_EXEMPT = {
    "PUT /api/admin/settings": {"*": "settings set 用通用的 KEY=VALUE，设置项不逐个做参数"},
    "POST /api/admin/systems": {"sitemap_url": "openapi_url 的旧名字，只为兼容旧调用方"},
    "PUT /api/admin/systems/{key}": {"sitemap_url": "openapi_url 的旧名字，只为兼容旧调用方"},
    "POST /api/admin/systems/test-access": {
        "email_prefix": "旧基础设施调用方自报身份用；命令行总是以登录的本人测试",
        "user_name": "旧基础设施调用方自报身份用；命令行总是以登录的本人测试",
    },
}


@cache
def cli_strings() -> frozenset[str]:
    """命令行源码里的全部字符串（f-string 取字面部分）。"""
    out: set[str] = set()
    for path in CLI_DIR.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                out.add(node.value)
    return frozenset(out)


def mentioned(word: str) -> bool:
    return any(word in text for text in cli_strings())


@cache
def spec() -> dict[str, Any]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        DATABASE_URL="postgresql+asyncpg://u@db.example.com/coreman",
        PUBLIC_BASE_URL="https://coreman.example.com",
        MASTER_KEY=base64.b64encode(b"k" * 32).decode(),
        SESSION_SECRET="s" * 32,
        COREMAN_ENV="prod",
    )
    return create_app(settings).openapi()


def managed_paths() -> dict[str, dict[str, Any]]:
    return {p: ops for p, ops in spec()["paths"].items() if p.startswith(PREFIXES)}


def route_exempt(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in ROUTE_EXEMPT)


def body_fields(op: dict[str, Any]) -> list[str]:
    content = op.get("requestBody", {}).get("content", {})
    schema = content.get("application/json", {}).get("schema", {})
    ref = schema.get("$ref")
    if not ref:
        return []
    return list(spec()["components"]["schemas"][ref.rsplit("/", 1)[-1]].get("properties", {}))


def test_every_management_route_has_a_command() -> None:
    missing = []
    for path in managed_paths():
        if route_exempt(path):
            continue
        parts = path.split("/")
        # 命令行按资源定常量：/api/admin/<资源>；/api/me 与 /api/self-reminders 各一个。
        head = 4 if path.startswith("/api/admin/") else 3
        literals = ["/".join(parts[:head])] + [
            s for s in parts[head:] if s and not s.startswith("{")
        ]
        if absent := [s for s in literals if not mentioned(s)]:
            missing.append(f"{path}（命令行里找不到：{'、'.join(absent)}）")
    assert not missing, (
        "这些管理接口还没有 coreman 命令：在 coreman/admin_cli 里补上命令"
        "（同时更新 docs/admin-cli.md），或在 ROUTE_EXEMPT 里写明不做的原因：\n"
        + "\n".join(missing)
    )


def test_every_write_field_has_an_option() -> None:
    missing = []
    for path, ops in managed_paths().items():
        if route_exempt(path):
            continue
        for method, op in ops.items():
            if method not in WRITE_METHODS:
                continue
            exempt = FIELD_EXEMPT.get(f"{method.upper()} {path}", {})
            if "*" in exempt:
                continue
            # 字段名要整串出现（请求体的键），免得 use 被 user 顶替。
            fields = [f for f in body_fields(op) if f not in exempt and f not in cli_strings()]
            if fields:
                missing.append(f"{method.upper()} {path}：{'、'.join(fields)}")
    assert not missing, (
        "这些写接口的字段命令行里还设不了：给对应命令加参数，或在 FIELD_EXEMPT 里写明原因：\n"
        + "\n".join(missing)
    )


def test_exemptions_are_still_needed() -> None:
    paths = managed_paths()
    stale = [prefix for prefix in ROUTE_EXEMPT if not any(route_exempt(p) for p in paths)]
    for key, fields in FIELD_EXEMPT.items():
        method, path = key.split(" ", 1)
        op = paths.get(path, {}).get(method.lower())
        if op is None:
            stale.append(key)
            continue
        known = body_fields(op)
        stale += [f"{key} {f}" for f in fields if f != "*" and f not in known]
    assert not stale, "这些豁免已经没有对应的接口或字段，删掉：\n" + "\n".join(stale)
