"""平台管理：平台设置、模型目录与价格、外部模型供应商、平台应用、接口调用方、审计日志、统计、对话记录、任务平台、仓库放行与个人助理。"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from coreman.admin_cli import output
from coreman.admin_cli.base import (
    add_yes,
    changed,
    group,
    leaf,
    on_off,
    pairs,
    read_text,
    require_yes,
)
from coreman.admin_cli.client import PAGE_SIZE, AdminClient, CliError, one, parse
from coreman.core.db.models import (
    CAPABILITIES,
    REPO_GATE_KINDS,
    WORK_TASK_PRIORITIES,
    WORK_TASK_STATUSES,
)
from coreman.core.relay.models import backend_of
from coreman.core.settings_schema import SettingsPatch
from coreman.core.work_tasks import gate

SETTINGS = "/api/admin/settings"
ALERTS = "/api/admin/alert-settings"
SMTP = "/api/admin/notification-settings"
CATALOG = "/api/admin/model-catalog"
PRICES = "/api/admin/model-prices"
MODEL_PROVIDERS = "/api/admin/model-providers"
APPS = "/api/admin/platform-apps"
CLIENTS = "/api/admin/api-clients"
JWT_KEYS = "/api/admin/jwt-keys"
AUDIT = "/api/admin/audit-logs"
CHATS = "/api/admin/chat-logs"
TASKS = "/api/admin/work-tasks"
REPO_GATES = "/api/admin/repo-gates"
ASSISTANTS = "/api/admin/assistants"
EXTENSIONS = f"{ASSISTANTS}/extensions"
ONBOARDING = "/api/admin/onboarding"
# 设置页里篇幅很长的提示词段落：show 只显示字数，全文用 get 看。
LONG_TEXT = 80


def register(sub: Any) -> None:
    register_settings(sub)
    register_models(sub)
    register_model_providers(sub)
    register_apps(sub)
    register_clients(sub)
    register_audit(sub)
    register_stats(sub)
    register_chats(sub)
    register_tasks(sub)
    register_repo_gates(sub)
    register_assistants(sub)
    register_onboarding(sub)


# ---- 平台设置 ----


def register_settings(sub: Any) -> None:
    ops = group(sub, "settings", "平台设置、告警接收人与通知邮箱（平台管理员）")
    leaf(ops, "show", "查看全部平台设置（长文本只显示字数）", settings_show)
    leaf(ops, "get", "查看一项设置的完整值", settings_get).add_argument("key", help="设置项")
    p = leaf(ops, "set", "修改平台设置（只改给出的项）", settings_set)
    p.add_argument(
        "items",
        nargs="*",
        metavar="KEY=VALUE",
        help="文本项原样保存；其余按 JSON 解析（true、3、0.5）；null 表示清空",
    )
    p.add_argument("--file", action="append", metavar="KEY=文件", help="从文件读取文本值，可重复")
    leaf(ops, "defaults", "查看新建 AI 员工的默认值（所有成员可看）", settings_defaults)
    leaf(ops, "alerts", "查看告警接收渠道", alerts_show)
    p = leaf(ops, "alerts-set", "替换全部告警接收渠道", alerts_set)
    p.add_argument(
        "--channel",
        action="append",
        metavar="应用=成员",
        help="通知应用（名称或 id）与接收人（登录名），可重复",
    )
    p.add_argument("--clear", action="store_true", help="清空所有渠道")
    leaf(ops, "notifications", "查看通知邮箱（SMTP）设置", smtp_show)
    p = leaf(ops, "notifications-set", "修改通知邮箱设置（只改给出的字段）", smtp_set)
    p.add_argument("--enabled", type=on_off, metavar="on|off")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--security", choices=("tls", "starttls"))
    p.add_argument("--username")
    p.add_argument("--sender", help="发件地址")
    p.add_argument("--password-file", metavar="文件", help="SMTP 密码；- 表示从标准输入读")


def setting_types(key: str) -> set[str]:
    props = SettingsPatch.model_json_schema()["properties"]
    if key not in props:
        raise CliError(f"没有可修改的设置项 {key}；可修改的有：{'、'.join(props)}")
    prop = props[key]
    return {item.get("type") for item in prop.get("anyOf", [prop])}


def setting_value(key: str, raw: str) -> Any:
    """按接口 schema 解析：文本项原样保存，其余按 JSON 解析。"""
    if raw == "null":
        return None
    if "string" in setting_types(key):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise CliError(f"{key} 的值不是合法的 JSON：{raw}") from None


def short(value: Any) -> Any:
    if isinstance(value, str) and (len(value) > LONG_TEXT or "\n" in value):
        return f"（{len(value)} 字，用 settings get 查看）"
    return value


async def settings_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(SETTINGS)
    if args.json:
        output.dump(data)
    else:
        output.fields({key: short(value) for key, value in data.items()}, [(k, k) for k in data])
    return 0


async def settings_get(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(SETTINGS)
    if args.key not in data:
        raise CliError(f"没有设置项 {args.key}")
    value = data[args.key]
    if args.json or not isinstance(value, str):
        output.dump(value)
    else:
        print(value)
    return 0


async def settings_set(c: AdminClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {}
    for item in args.items:
        key, sep, raw = item.partition("=")
        if not sep or not key:
            raise CliError(f"参数应为 KEY=VALUE：{item}")
        body[key] = setting_value(key, raw)
    for item in args.file or []:
        key, sep, path = item.partition("=")
        if not sep or not key:
            raise CliError(f"--file 应为 KEY=文件：{item}")
        setting_types(key)
        body[key] = read_text(path)
    if not body:
        raise CliError("没有要修改的设置，见 --help")
    data = await c.request("PUT", SETTINGS, body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已更新设置：{'、'.join(body)}")
    return 0


async def settings_defaults(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{SETTINGS}/defaults")
    if args.json:
        output.dump(data)
    else:
        output.fields(data, [(key, key) for key in data])
    return 0


async def alerts_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(ALERTS)
    if args.json:
        output.dump(data)
        return 0
    apps = {a["id"]: a for a in await c.collect(APPS)}
    rows = []
    for ch in data["channels"]:
        app = apps.get(ch["platform_app_id"])
        try:
            user = await c.user(ch["user_id"])
            person = f"{user['login_name']}（{user['display_name']}）"
        except CliError:
            person = ch["user_id"]
        rows.append({"app": app["name"] if app else ch["platform_app_id"], "user": person})
    output.table(rows, [("通知应用", "app"), ("接收人", "user")], empty="（没有告警接收渠道）")
    return 0


async def alerts_set(c: AdminClient, args: argparse.Namespace) -> int:
    if not args.channel and not args.clear:
        raise CliError("用 --channel 应用=成员 给出全部渠道，或用 --clear 清空")
    if args.channel and args.clear:
        raise CliError("--channel 与 --clear 不能同时使用")
    channels = []
    for item in args.channel or []:
        app_ref, sep, user_ref = item.partition("=")
        if not sep or not app_ref or not user_ref:
            raise CliError(f"--channel 应为 应用=成员：{item}")
        app = await find_app(c, app_ref)
        user = await c.user(user_ref)
        channels.append({"platform_app_id": app["id"], "user_id": user["id"]})
    current = await c.get(ALERTS)
    data = await c.request("PUT", ALERTS, body={"channels": channels}, version=current["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"告警接收渠道已更新：共 {len(data['channels'])} 个")
    return 0


SMTP_FIELDS = ("enabled", "host", "port", "security", "username", "sender")


async def smtp_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(SMTP)
    if args.json:
        output.dump(data)
    else:
        output.fields(
            data,
            [
                ("启用", "enabled"),
                ("服务器", "host"),
                ("端口", "port"),
                ("加密方式", "security"),
                ("用户名", "username"),
                ("已设密码", "has_password"),
                ("发件地址", "sender"),
                ("版本", "version"),
            ],
        )
    return 0


async def smtp_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = changed(args, {name: name for name in SMTP_FIELDS})
    if args.password_file is not None:
        updates["password"] = read_text(args.password_file).strip()
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    current = await c.get(SMTP)
    # 整份替换：没给密码时不传，服务端保留原密码。
    body = {key: current[key] for key in SMTP_FIELDS} | updates
    data = await c.request("PUT", SMTP, body=body, version=current["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"已更新通知邮箱设置：{'、'.join(updates)}")
    return 0


# ---- 模型目录与价格 ----


WORK_TIERS = ("fast", "standard", "deep")


def register_models(sub: Any) -> None:
    ops = group(sub, "models", "模型目录与模型价格")
    p = leaf(ops, "list", "列出模型目录", models_list)
    p.add_argument("--provider", help="只看这个提供方")
    p = leaf(ops, "add", "往目录里加一个模型", models_add)
    p.add_argument("provider", help="提供方，如 claude、codex")
    p.add_argument("model", help="模型名")
    p.add_argument("--display-name", help="显示名称")
    p.add_argument("--default", action="store_true", help="设为该提供方的默认模型")
    p.add_argument("--retired", action="store_true", help="登记为已退役")
    p.add_argument("--xhigh", action="store_true", help="支持 xhigh 推理强度")
    p.add_argument("--max", action="store_true", help="支持 max 推理强度")
    p.add_argument("--sort", type=int, default=0, help="排序，大的在前")
    p.add_argument("--tier", choices=WORK_TIERS, help="调度员派活时哪一档用它")
    p = leaf(ops, "set", "修改目录里的模型（只改给出的字段）", models_set)
    p.add_argument("provider")
    p.add_argument("model")
    p.add_argument("--display-name", help="显示名称；传空串清除")
    p.add_argument("--default", type=on_off, metavar="on|off", help="是否为默认模型")
    p.add_argument("--retired", type=on_off, metavar="on|off", help="是否退役")
    p.add_argument("--xhigh", type=on_off, metavar="on|off")
    p.add_argument("--max", type=on_off, metavar="on|off")
    p.add_argument("--sort", type=int)
    p.add_argument(
        "--tier", choices=(*WORK_TIERS, "none"), help="调度员派活时哪一档用它；none 清除"
    )
    p = leaf(ops, "delete", "从目录删除模型（仍有 AI 员工在用时会被拒绝）", models_delete)
    p.add_argument("provider")
    p.add_argument("model")
    add_yes(p)
    p = leaf(
        ops,
        "replace",
        "用新版本替换旧模型：旧模型退役，在用的 AI 员工与白名单一起换到新模型（不加 --yes 只预览）",
        models_replace,
    )
    p.add_argument("provider")
    p.add_argument("new", help="新模型；目录里没有会自动新增")
    p.add_argument(
        "--from",
        dest="old",
        action="append",
        required=True,
        metavar="旧模型",
        help="被替换的模型，可重复给多个",
    )
    p.add_argument("--display-name", help="新模型的显示名称")
    p.add_argument("--default", action="store_true", help="设为默认（旧模型里有默认时自动设）")
    p.add_argument("--xhigh", type=on_off, metavar="on|off", help="新模型是否支持 xhigh")
    p.add_argument("--max", type=on_off, metavar="on|off", help="新模型是否支持 max")
    add_yes(p)
    p = leaf(ops, "prices", "列出模型价格（美元 / 百万 Token）", prices_list)
    p.add_argument("--model", help="只看这个模型")
    p = leaf(ops, "price-set", "新增或修改某个生效日的模型价格", price_set)
    p.add_argument("model")
    p.add_argument("--from", dest="effective_from", required=True, metavar="日期", help="生效日")
    p.add_argument("--provider", help="后端；默认按模型名判断")
    for flag, text in (
        ("--input", "输入"),
        ("--output", "输出"),
        ("--cache-read", "缓存读取"),
        ("--cache-write", "缓存写入"),
    ):
        p.add_argument(flag, metavar="美元", help=f"{text}单价（新增时必填）")


async def models_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(CATALOG, provider=args.provider)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("提供方", "provider"),
                ("模型", "model"),
                ("显示名称", "display_name"),
                ("默认", "is_default"),
                ("退役", "retired"),
                ("xhigh", "supports_xhigh"),
                ("max", "supports_max"),
                ("排序", "sort_order"),
                ("派活档位", "work_tier"),
                ("后端", "backend"),
            ],
        )
    return 0


CATALOG_OPTIONS = {
    "display_name": "display_name",
    "default": "is_default",
    "retired": "retired",
    "xhigh": "supports_xhigh",
    "max": "supports_max",
    "sort": "sort_order",
    "tier": "work_tier",
}


async def models_add(c: AdminClient, args: argparse.Namespace) -> int:
    body = {"provider": args.provider, "model": args.model, **changed(args, CATALOG_OPTIONS)}
    data = await c.request("POST", CATALOG, body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已添加模型 {args.provider}/{args.model}")
    return 0


async def models_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = changed(args, CATALOG_OPTIONS)
    if updates.get("display_name") == "":
        updates["display_name"] = None
    if updates.get("work_tier") == "none":
        updates["work_tier"] = None
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    data = await c.request("PATCH", f"{CATALOG}/{args.provider}/{args.model}", body=updates)
    if args.json:
        output.dump(data)
    else:
        print(f"已更新模型 {args.provider}/{args.model}：{'、'.join(updates)}")
    return 0


async def models_delete(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"从目录删除模型 {args.provider}/{args.model}")
    await c.request("DELETE", f"{CATALOG}/{args.provider}/{args.model}")
    print(f"已从目录删除模型 {args.provider}/{args.model}")
    return 0


def report_replace(plan: dict[str, Any], *, applied: bool) -> None:
    old = "、".join(plan["old"])
    verb = "已" if applied else "将"
    added = "（新增到目录）" if plan["created"] else ""
    print(f"{verb}用 {plan['new']}{added} 替换 {old}，旧模型退役")
    if plan["default_before"] != plan["default_after"]:
        print(f"默认模型：{plan['default_before']} → {plan['default_after']}")
    print(f"AI 员工：{len(plan['bots'])} 个")
    for bot in plan["bots"]:
        effort = ""
        if bot["effort_level"] != bot["new_effort_level"]:
            effort = f"，思考档位 {bot['effort_level']} → {bot['new_effort_level']}"
        print(f"  {bot['name']}：{bot['model']}{effort}")
    if plan.get("tiers_dropped"):
        print(
            f"派活档位：旧模型分属 {'、'.join(plan['tiers_dropped'])}，新模型没有接过来，请自己标"
        )
    print(f"白名单运行时：{len(plan['relays'])} 个")
    for relay in plan["relays"]:
        print(f"  {relay['name']}：{', '.join(relay['after'])}")


async def models_replace(c: AdminClient, args: argparse.Namespace) -> int:
    body = {
        "provider": args.provider,
        "new": args.new,
        "old": args.old,
        "make_default": args.default,
        "dry_run": not args.yes,
        **changed(
            args, {"display_name": "display_name", "xhigh": "supports_xhigh", "max": "supports_max"}
        ),
    }
    plan = await c.request("POST", f"{CATALOG}/replace", body=body)
    if args.json:
        output.dump(plan)
    else:
        report_replace(plan, applied=args.yes)
        if not args.yes:
            print("以上为预览，确认无误后加 --yes 执行")
    return 0


PRICE_FIELDS = {
    "input": "input_usd",
    "output": "output_usd",
    "cache_read": "cache_read_usd",
    "cache_write": "cache_write_usd",
}


async def prices_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(PRICES)
    if args.model:
        rows = [r for r in rows if r["model"] == args.model]
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("后端", "provider"),
                ("模型", "model"),
                ("生效日", "effective_from"),
                ("输入", "input_usd"),
                ("输出", "output_usd"),
                ("缓存读取", "cache_read_usd"),
                ("缓存写入", "cache_write_usd"),
            ],
        )
    return 0


async def price_set(c: AdminClient, args: argparse.Namespace) -> int:
    provider = args.provider or backend_of(args.model)
    key = (provider, args.model, args.effective_from)
    current = next(
        (r for r in await c.get(PRICES) if (r["provider"], r["model"], r["effective_from"]) == key),
        None,
    )
    updates = changed(args, PRICE_FIELDS)
    if current is None:
        missing = [f"--{k.replace('_', '-')}" for k, f in PRICE_FIELDS.items() if f not in updates]
        if missing:
            raise CliError(f"新增价格需要 {'、'.join(missing)}")
    elif not updates:
        raise CliError("没有要修改的价格，见 --help")
    base = {f: current[f] for f in PRICE_FIELDS.values()} if current else {}
    body = {
        "provider": provider,
        "model": args.model,
        "effective_from": args.effective_from,
        **base,
        **updates,
    }
    data = await c.request("PUT", PRICES, body=body, version=current["version"] if current else 0)
    if args.json:
        output.dump(data)
    else:
        print(f"已保存 {provider}/{args.model} 自 {args.effective_from} 起的价格")
    return 0


# ---- 外部模型供应商 ----


PROTOCOLS = ("openai_chat", "openai_responses", "anthropic")


def register_model_providers(sub: Any) -> None:
    ops = group(sub, "model-providers", "外部模型供应商：企业自建网关或第三方模型 API")
    leaf(ops, "list", "列出外部模型供应商", model_providers_list)
    p = leaf(ops, "show", "查看供应商（密钥与请求头已脱敏）", model_providers_show)
    p.add_argument("slug", metavar="供应商", help="标识或 id")
    p = leaf(
        ops, "create", "新建供应商（之后用 runtimes provider-bind 绑定）", model_providers_create
    )
    p.add_argument("slug", metavar="标识", help="小写字母、数字、下划线与连字符，最长 50 位")
    provider_options(p, required=True)
    p = leaf(ops, "set", "修改供应商（只改给出的字段）", model_providers_set)
    p.add_argument("provider", metavar="供应商", help="标识或 id")
    p.add_argument("--slug", help="新标识（已有实例绑定时不能改）")
    provider_options(p, required=False)
    p = leaf(ops, "delete", "删除供应商（仍有实例绑定时拒绝）", model_providers_delete)
    p.add_argument("provider", metavar="供应商", help="标识或 id")
    add_yes(p)
    p = leaf(ops, "test", "发一次最小请求测试连通性（未通过时退出码为 1）", model_providers_test)
    p.add_argument("provider", metavar="供应商", help="标识或 id")
    p.add_argument("--protocol", choices=PROTOCOLS, help="默认用第一个已配置的协议")
    p.add_argument("--model", help="模型 ID，默认用登记的第一个")


def provider_options(p: argparse.ArgumentParser, *, required: bool) -> None:
    p.add_argument("--name", required=required, help="显示名称")
    p.add_argument(
        "--endpoint",
        action="append",
        required=required,
        metavar="协议=地址",
        help="协议为 openai_chat、openai_responses 或 anthropic，可重复；set 时替换全部地址",
    )
    p.add_argument(
        "--api-key-file", required=required, metavar="文件", help="API Key；- 表示从标准输入读"
    )
    p.add_argument(
        "--headers-file",
        metavar="文件",
        help='自定义请求头，JSON 对象，如 {"X-Tenant": "a"}；替换全部，{} 清空',
    )
    p.add_argument(
        "--model",
        action="append",
        metavar="ID[=显示名称]",
        help="提供的模型，可重复；set 时替换全部",
    )
    p.add_argument("--active", type=on_off, metavar="on|off", help="启用或停用")


def provider_changes(args: argparse.Namespace) -> dict[str, Any]:
    updates = changed(args, {"name": "display_name", "slug": "slug", "active": "is_active"})
    if args.endpoint is not None:
        updates["endpoints"] = pairs(args.endpoint)
    if args.api_key_file is not None:
        updates["api_key"] = read_text(args.api_key_file).strip()
    if args.headers_file is not None:
        try:
            headers = json.loads(read_text(args.headers_file))
        except json.JSONDecodeError:
            raise CliError("--headers-file 的内容不是合法的 JSON") from None
        if not isinstance(headers, dict):
            raise CliError("--headers-file 应为 JSON 对象")
        updates["extra_headers"] = headers
    if args.model is not None:
        updates["models"] = [
            {"id": model_id, "display_name": name or None}
            for model_id, _, name in (item.partition("=") for item in args.model)
        ]
    return updates


async def find_model_provider(c: AdminClient, ref: str) -> dict[str, Any]:
    rows = await c.get(MODEL_PROVIDERS)
    found = [r for r in rows if ref in (r["slug"], r["id"])]
    return one(found, ref, "外部模型供应商", lambda r: r["slug"])


async def model_providers_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(MODEL_PROVIDERS)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("标识", "slug"),
                ("名称", "display_name"),
                ("协议", lambda r: list(r["endpoints"])),
                ("模型", lambda r: [m["id"] for m in r["models"]]),
                ("启用", "is_active"),
            ],
            empty="（没有外部模型供应商）",
        )
    return 0


async def model_providers_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await find_model_provider(c, args.slug)
    if args.json:
        output.dump(data)
        return 0
    output.fields(
        data,
        [
            ("标识", "slug"),
            ("名称", "display_name"),
            ("启用", "is_active"),
            ("API Key", "api_key_masked"),
            ("请求头", "extra_headers"),
            ("地址", "endpoints"),
        ],
    )
    for model in data["models"]:
        name = f"（{model['display_name']}）" if model.get("display_name") else ""
        print(f"  - {model['id']}{name}")
    return 0


async def model_providers_create(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", MODEL_PROVIDERS, body=provider_changes(args))
    if args.json:
        output.dump(data)
    else:
        print(f"已新建外部模型供应商 {data['slug']}")
    return 0


async def model_providers_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = provider_changes(args)
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    current = await find_model_provider(c, args.provider)
    if "endpoints" in updates and "extra_headers" not in updates:
        # 换地址时接口要求重新给出请求头；本来就没有的，替人写明没有。
        if current["has_extra_headers"]:
            raise CliError("改地址须用 --headers-file 重新给出自定义请求头（不要了就给 {}）")
        updates["extra_headers"] = {}
    body = {**updates, "version": current["version"]}
    data = await c.request("PATCH", f"{MODEL_PROVIDERS}/{current['id']}", body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已更新外部模型供应商 {data['slug']}：{'、'.join(updates)}")
    return 0


async def model_providers_delete(c: AdminClient, args: argparse.Namespace) -> int:
    row = await find_model_provider(c, args.provider)
    require_yes(args, f"删除外部模型供应商 {row['slug']}")
    await c.request("DELETE", f"{MODEL_PROVIDERS}/{row['id']}")
    print(f"已删除外部模型供应商 {row['slug']}")
    return 0


async def model_providers_test(c: AdminClient, args: argparse.Namespace) -> int:
    row = await find_model_provider(c, args.provider)
    body = changed(args, {"protocol": "protocol", "model": "model_id"})
    data = await c.request("POST", f"{MODEL_PROVIDERS}/{row['id']}/test", body=body)
    if args.json:
        output.dump(data)
    else:
        print(
            f"{row['slug']}（{data['protocol']}，{data['model_id']}）："
            f"{'通过' if data['ok'] else '未通过'}，{data['message']}"
        )
    return 0 if data["ok"] else 1


# ---- 平台应用 ----


def register_apps(sub: Any) -> None:
    ops = group(sub, "apps", "平台应用：企业微信与飞书应用（平台管理员）")
    p = leaf(ops, "list", "列出平台应用", apps_list)
    p.add_argument("--platform", choices=("wecom", "feishu"))
    leaf(ops, "show", "查看平台应用（密钥已脱敏）", apps_show).add_argument(
        "app", help="应用名称或 id（可只写开头几位）"
    )
    p = leaf(ops, "create", "新建平台应用；密钥从文件或标准输入读", apps_create)
    p.add_argument("--platform", choices=("wecom", "feishu"), required=True)
    app_options(p, create=True)
    p.add_argument("--disabled", action="store_true", help="新建为停用")
    p = leaf(ops, "set", "修改平台应用（只改给出的字段）", apps_set)
    p.add_argument("app")
    app_options(p, create=False)
    p.add_argument("--enabled", type=on_off, metavar="on|off")
    p = leaf(ops, "delete", "删除平台应用", apps_delete)
    p.add_argument("app")
    add_yes(p)
    leaf(ops, "test", "用应用凭证换一次 access_token，检验配置", apps_test).add_argument("app")
    leaf(ops, "sync", "触发一次通讯录同步（后台执行）", apps_sync).add_argument("app")
    p = leaf(ops, "runs", "查看通讯录同步记录", apps_runs)
    p.add_argument("app")
    p.add_argument("--limit", type=int, default=20, help="最多显示几条（1-100）")
    leaf(ops, "run-show", "查看一次通讯录同步", apps_run_show).add_argument(
        "run_id", type=int, help="同步记录 id"
    )


def app_options(p: argparse.ArgumentParser, *, create: bool) -> None:
    p.add_argument("--name", required=create, help="应用名称")
    p.add_argument(
        "--capability",
        action="append",
        required=create,
        choices=CAPABILITIES,
        help="应用能力，可重复；修改时替换全部能力",
    )
    p.add_argument("--corp-id", help="企业微信 corp_id")
    p.add_argument("--app-id", help="飞书 app_id")
    p.add_argument(
        "--secret-file", required=create, metavar="文件", help="应用 Secret；- 表示从标准输入读"
    )
    p.add_argument("--callback-token-file", metavar="文件", help="回调 Token")
    p.add_argument("--callback-aes-key-file", metavar="文件", help="回调 EncodingAESKey")


APP_OPTIONS = {
    "name": "name",
    "capability": "capabilities",
    "corp_id": "corp_id",
    "app_id": "app_id",
}
SECRET_OPTIONS = {
    "secret_file": "secret",
    "callback_token_file": "callback_token",
    "callback_aes_key_file": "callback_aes_key",
}
APP_FIELDS = (
    "platform",
    "name",
    "capabilities",
    "corp_id",
    "app_id",
    "secret",
    "callback_token",
    "callback_aes_key",
    "extra",
    "enabled",
)


def app_changes(args: argparse.Namespace) -> dict[str, Any]:
    updates = changed(args, APP_OPTIONS)
    for dest, field in SECRET_OPTIONS.items():
        path = getattr(args, dest)
        if path is not None:
            updates[field] = read_text(path).strip()
    return updates


async def find_app(c: AdminClient, ref: str) -> dict[str, Any]:
    rows = await c.collect(APPS)
    found = (
        [a for a in rows if a["id"] == ref]
        or [a for a in rows if a["name"] == ref]
        or [a for a in rows if a["id"].startswith(ref)]
    )
    if not found:
        raise CliError(f"找不到平台应用：{ref}")
    if len(found) > 1:
        labels = "、".join(f"{a['name']}（{a['id'][:8]}）" for a in found)
        raise CliError(f"平台应用「{ref}」匹配到多个：{labels}，请写得更精确")
    return found[0]


async def apps_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.collect(APPS, platform=args.platform)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("id", lambda r: r["id"][:8]),
                ("名称", "name"),
                ("平台", "platform"),
                ("状态", output.enabled),
                ("能力", "capabilities"),
                ("corp_id / app_id", lambda r: r["corp_id"] or r["app_id"]),
            ],
        )
    return 0


async def apps_show(c: AdminClient, args: argparse.Namespace) -> int:
    app = await find_app(c, args.app)
    if args.json:
        output.dump(app)
    else:
        output.fields(
            app,
            [
                ("名称", "name"),
                ("id", "id"),
                ("平台", "platform"),
                ("状态", output.enabled),
                ("能力", "capabilities"),
                ("corp_id", "corp_id"),
                ("app_id", "app_id"),
                ("Secret", "secret"),
                ("回调 Token", "callback_token"),
                ("回调 AESKey", "callback_aes_key"),
                ("回调地址", "callback_url"),
                ("更新时间", "updated_at"),
            ],
        )
    return 0


async def apps_create(c: AdminClient, args: argparse.Namespace) -> int:
    body = {"platform": args.platform, **app_changes(args), "enabled": not args.disabled}
    data = await c.request("POST", APPS, body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已新建平台应用 {data['name']}（{data['id']}）")
        if data["callback_url"]:
            print(f"回调地址：{data['callback_url']}")
    return 0


async def apps_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = app_changes(args) | changed(args, {"enabled": "enabled"})
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    app = await find_app(c, args.app)
    # 整份替换：未改的密钥回传脱敏值，服务端按「脱敏 = 不变」保留原值。
    body = {key: app[key] for key in APP_FIELDS} | updates
    data = await c.request("PUT", f"{APPS}/{app['id']}", body=body, version=app["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"已更新平台应用 {data['name']}：{'、'.join(updates)}")
    return 0


async def apps_delete(c: AdminClient, args: argparse.Namespace) -> int:
    app = await find_app(c, args.app)
    require_yes(args, f"删除平台应用 {app['name']}")
    await c.request("DELETE", f"{APPS}/{app['id']}")
    print(f"已删除平台应用 {app['name']}")
    return 0


async def apps_test(c: AdminClient, args: argparse.Namespace) -> int:
    app = await find_app(c, args.app)
    data = await c.request("POST", f"{APPS}/{app['id']}/test")
    if args.json:
        output.dump(data)
    else:
        print(f"{app['name']}：{'通过' if data['ok'] else '未通过'}，{data['message']}")
    return 0 if data["ok"] else 1


async def apps_sync(c: AdminClient, args: argparse.Namespace) -> int:
    app = await find_app(c, args.app)
    data = await c.request("POST", f"{APPS}/{app['id']}/sync")
    if args.json:
        output.dump(data)
    else:
        print(
            f"已开始同步 {app['name']} 的通讯录，记录 {data['run_id']}；用 apps run-show 查看进度"
        )
    return 0


RUN_COLUMNS: list[output.Column] = [
    ("记录", "id"),
    ("状态", "status"),
    ("开始", "started_at"),
    ("结束", "finished_at"),
    ("统计", "stats"),
    ("错误", "error"),
]


async def apps_runs(c: AdminClient, args: argparse.Namespace) -> int:
    app = await find_app(c, args.app)
    rows = await c.get(f"{APPS}/{app['id']}/sync-runs", limit=args.limit)
    if args.json:
        output.dump(rows)
    else:
        output.table(rows, RUN_COLUMNS, empty="（还没有同步记录）")
    return 0


async def apps_run_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"/api/admin/sync-runs/{args.run_id}")
    if args.json:
        output.dump(data)
    else:
        output.fields(data, [*RUN_COLUMNS, ("触发人", "triggered_by")])
    return 0


# ---- 接口调用方与签名密钥 ----


def register_clients(sub: Any) -> None:
    ops = group(sub, "clients", "接口调用方、JWT 签名密钥与令牌签发方")
    leaf(ops, "list", "列出接口调用方（平台管理员）", clients_list)
    p = leaf(ops, "create", "新建接口调用方；密钥只显示这一次", clients_create)
    p.add_argument("app_key", help="调用方标识：字母数字下划线连字符")
    p.add_argument("--name", required=True, help="显示名称")
    p.add_argument("--scope", action="append", metavar="接口组", help="开放的接口组，可重复")
    p.add_argument("--secret-file", metavar="文件", help="指定密钥（至少 32 位）；默认随机生成")
    p.add_argument("--disabled", action="store_true", help="新建为停用")
    p.add_argument(
        "--bot", action="append", metavar="AI员工", help="tasks 接口组能驱动的 AI 员工，可重复"
    )
    p.add_argument(
        "--silent-write",
        action="append",
        metavar="系统.operationId",
        help="允许静默执行（不发确认卡）的写操作，可重复",
    )
    p.add_argument(
        "--task-creator",
        action="append",
        metavar="成员",
        help="work_tasks 接口组能以谁的名义建任务，可重复",
    )
    p = leaf(ops, "set", "修改接口调用方（只改给出的字段）", clients_set)
    p.add_argument("app_key")
    p.add_argument("--name")
    p.add_argument("--scope", action="append", metavar="接口组", help="替换全部接口组，可重复")
    p.add_argument("--no-scope", action="store_true", help="清空接口组")
    p.add_argument(
        "--bot", action="append", metavar="AI员工", help="替换 tasks 能驱动的 AI 员工，可重复"
    )
    p.add_argument("--no-bot", action="store_true", help="清空 tasks 能驱动的 AI 员工")
    p.add_argument(
        "--silent-write",
        action="append",
        metavar="系统.operationId",
        help="替换允许静默执行的写操作，可重复",
    )
    p.add_argument("--no-silent-write", action="store_true", help="清空允许静默执行的写操作")
    p.add_argument(
        "--task-creator",
        action="append",
        metavar="成员",
        help="替换 work_tasks 能以谁的名义建任务，可重复",
    )
    p.add_argument("--no-task-creator", action="store_true", help="清空能以谁的名义建任务")
    p.add_argument("--enabled", type=on_off, metavar="on|off")
    leaf(
        ops,
        "silent-write-options",
        "登记静默清单时可选的写操作（经平台代理的业务系统目录里的写操作）",
        clients_silent_write_options,
    )
    p = leaf(ops, "rotate-secret", "重新生成调用方密钥（旧密钥立即失效）", clients_rotate)
    p.add_argument("app_key")
    add_yes(p)
    p = leaf(ops, "groups", "列出调用方的服务账号承接配置（群、仅静默）", clients_groups)
    p.add_argument("app_key")
    p = leaf(
        ops,
        "group-options",
        "建承接配置时可选的群与服务账号（AI 员工告警来源里的 + 所有在用服务账号）",
        clients_group_options,
    )
    p.add_argument("--bot", metavar="AI员工", help="列出它告警来源里的群和服务账号")
    p = leaf(
        ops,
        "group-add",
        "新增承接：调用方以服务账号驱动该 AI 员工，在群里跑（请求不能再指定员工）或仅静默执行",
        clients_group_add,
    )
    p.add_argument("app_key")
    p.add_argument("--bot", required=True, metavar="AI员工", help="须已在调用方可驱动的 AI 员工里")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--chat", metavar="chat_id", help="飞书群 chat_id")
    where.add_argument(
        "--silent-only", action="store_true", help="不要群，只接受静默任务，飞书里什么都不发"
    )
    p.add_argument(
        "--service-user", required=True, metavar="服务账号", help="服务账号的 id 或登录名"
    )
    p = leaf(ops, "group-remove", "删除一条承接配置", clients_group_remove)
    p.add_argument("app_key")
    p.add_argument("route_id", help="配置 id（见 clients groups）")
    add_yes(p)
    leaf(ops, "jwt-keys", "列出 JWT 签名密钥（平台管理员）", jwt_keys)
    add_yes(leaf(ops, "jwt-rotate", "轮换平台 JWT 签名密钥", jwt_rotate))
    leaf(ops, "token-providers", "列出业务令牌签发方", token_providers)


async def find_client(c: AdminClient, key: str) -> dict[str, Any]:
    found = [r for r in await c.collect(CLIENTS) if r["app_key"] == key]
    if not found:
        raise CliError(f"找不到接口调用方：{key}")
    return found[0]


async def clients_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.collect(CLIENTS)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("标识", "app_key"),
                ("名称", "name"),
                ("状态", output.enabled),
                ("接口组", "scopes"),
                ("可驱动 AI 员工", lambda r: len(r.get("bot_ids") or [])),
                ("静默写操作", lambda r: "、".join(r.get("silent_writes") or []) or "-"),
                ("任务创建人", lambda r: len(r.get("task_creator_ids") or [])),
                ("服务账号承接", lambda r: r.get("group_routes") or 0),
                ("最近调用", "last_used_at"),
            ],
        )
    return 0


def print_secret(data: dict[str, Any]) -> None:
    print(f"密钥（只显示这一次，请立即妥善保存）：{data['secret']}")


async def clients_create(c: AdminClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "app_key": args.app_key,
        "name": args.name,
        "scopes": args.scope or [],
        "bot_ids": [(await c.bot(ref))["id"] for ref in args.bot or []],
        "silent_writes": args.silent_write or [],
        "task_creator_ids": [(await c.user(ref))["id"] for ref in args.task_creator or []],
        "enabled": not args.disabled,
    }
    if args.secret_file is not None:
        body["secret"] = read_text(args.secret_file).strip()
    data = await c.request("POST", CLIENTS, body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已新建接口调用方 {data['app_key']}")
        print_secret(data)
    return 0


async def clients_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = changed(args, {"name": "name", "scope": "scopes", "enabled": "enabled"})
    if args.no_scope:
        updates["scopes"] = []
    if args.bot:
        updates["bot_ids"] = [(await c.bot(ref))["id"] for ref in args.bot]
    if args.no_bot:
        updates["bot_ids"] = []
    if args.silent_write:
        updates["silent_writes"] = args.silent_write
    if args.no_silent_write:
        updates["silent_writes"] = []
    if args.task_creator:
        updates["task_creator_ids"] = [(await c.user(ref))["id"] for ref in args.task_creator]
    if args.no_task_creator:
        updates["task_creator_ids"] = []
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    row = await find_client(c, args.app_key)
    keep = ("name", "scopes", "bot_ids", "silent_writes", "task_creator_ids", "enabled")
    body = {key: row[key] for key in keep if key in row} | updates
    data = await c.request("PUT", f"{CLIENTS}/{args.app_key}", body=body, version=row["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"已更新接口调用方 {args.app_key}：{'、'.join(updates)}")
    return 0


async def clients_silent_write_options(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(f"{CLIENTS}/silent-write-options")
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("写法", "ref"),
                ("系统", "system_name"),
                ("操作", "summary"),
                ("风险", "risk"),
                ("请求", lambda r: f"{r.get('method')} {r.get('path')}"),
            ],
        )
    return 0


async def clients_rotate(c: AdminClient, args: argparse.Namespace) -> int:
    row = await find_client(c, args.app_key)
    require_yes(args, f"重新生成 {args.app_key} 的密钥（旧密钥立即失效）")
    data = await c.request(
        "POST", f"{CLIENTS}/{args.app_key}/rotate-secret", version=row["version"]
    )
    if args.json:
        output.dump(data)
    else:
        print(f"已重新生成 {args.app_key} 的密钥")
        print_secret(data)
    return 0


GROUP_COLUMNS: list[tuple[str, Any]] = [
    ("id", "id"),
    ("AI 员工", "bot_key"),
    ("群 chat_id", lambda r: r["chat_id"] or "（仅静默）"),
    ("服务账号", "service_user"),
    ("创建时间", "created_at"),
]


async def clients_groups(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(f"{CLIENTS}/{args.app_key}/group-routes")
    if args.json:
        output.dump(rows)
    else:
        output.table(rows, GROUP_COLUMNS)
    return 0


async def group_options(c: AdminClient, bot_ref: str | None) -> dict[str, Any]:
    params = {"bot_id": (await c.bot(bot_ref))["id"]} if bot_ref else {}
    return await c.get(f"{CLIENTS}/group-route-options", **params)  # type: ignore[no-any-return]


async def clients_group_options(c: AdminClient, args: argparse.Namespace) -> int:
    data = await group_options(c, args.bot)
    if args.json:
        output.dump(data)
        return 0
    names = {u["id"]: u["login_name"] for u in data["service_users"]}
    if args.bot:
        print("告警来源里的群：")
        output.table(
            data["alert_sources"],
            [
                ("群 chat_id", "chat_id"),
                ("服务账号", lambda r: names.get(r["service_user_id"], r["service_user_id"])),
            ],
        )
    print("在用的服务账号：")
    output.table(
        data["service_users"], [("id", "id"), ("登录名", "login_name"), ("名称", "display_name")]
    )
    return 0


async def clients_group_add(c: AdminClient, args: argparse.Namespace) -> int:
    data = await group_options(c, None)
    found = [u for u in data["service_users"] if args.service_user in (u["id"], u["login_name"])]
    if not found:
        raise CliError(f"找不到在用的服务账号：{args.service_user}")
    body = {
        "bot_id": (await c.bot(args.bot))["id"],
        **({} if args.silent_only else {"chat_id": args.chat}),
        "service_user_id": found[0]["id"],
    }
    row = await c.request("POST", f"{CLIENTS}/{args.app_key}/group-routes", body=body)
    if args.json:
        output.dump(row)
    else:
        print(
            f"已新增承接 {row['id']}：{row['bot_key']} "
            f"{'在 ' + row['chat_id'] if row['chat_id'] else '仅静默执行'}，"
            f"身份 {row['service_user']}"
        )
    return 0


async def clients_group_remove(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"删除 {args.app_key} 的承接配置 {args.route_id}")
    await c.request("DELETE", f"{CLIENTS}/{args.app_key}/group-routes/{args.route_id}")
    if not args.json:
        print(f"已删除承接配置 {args.route_id}")
    return 0


async def jwt_keys(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(JWT_KEYS)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("kid", "kid"),
                ("当前使用", "is_active"),
                ("外部签发方", "external"),
                ("创建时间", "created_at"),
                ("退役时间", "retired_at"),
            ],
        )
    return 0


async def jwt_rotate(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, "轮换平台 JWT 签名密钥")
    data = await c.request("POST", f"{JWT_KEYS}/rotate")
    if args.json:
        output.dump(data)
    else:
        print(f"已轮换 JWT 签名密钥，新 kid：{data['kid']}")
    return 0


async def token_providers(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get("/api/admin/token-providers")
    if args.json:
        output.dump(rows)
    else:
        output.table(rows, [("签发方", "id"), ("令牌最长有效秒数", "max_token_ttl_seconds")])
    return 0


# ---- 审计日志 ----


async def take_page(
    c: AdminClient, path: str, limit: int, **params: Any
) -> tuple[list[Any], dict[str, Any]]:
    """分页接口取前 limit 条，返回（记录，最后一页的应答）：应答里除了总数还有别的说明时用。"""
    items: list[Any] = []
    page = 1
    while True:
        size = min(PAGE_SIZE, limit)
        data = await c.get(path, **params, page=page, per_page=size)
        items.extend(data["items"])
        if len(items) >= limit or len(data["items"]) < size:
            return items[:limit], data
        page += 1


async def take(c: AdminClient, path: str, limit: int, **params: Any) -> tuple[list[Any], int]:
    """分页接口取前 limit 条，返回（记录，总数）。"""
    items, data = await take_page(c, path, limit, **params)
    return items, data["total"]


def footer(shown: int, total: int) -> None:
    if total > shown:
        print(f"\n共 {total} 条，显示最新 {shown} 条；用 --limit 看更多")


def register_audit(sub: Any) -> None:
    ops = group(sub, "audit", "审计日志（AI 委员会与平台管理员）")
    p = leaf(ops, "list", "查询审计日志，最新的在前", audit_list)
    p.add_argument("--actor", dest="who", help="操作人登录名（模糊匹配）或 id")
    p.add_argument("--action", help="动作前缀，如 bot. 或 settings.update")
    p.add_argument("--target-type", help="资源类型，如 bot、skill_config")
    p.add_argument("--target-id", help="资源 id")
    p.add_argument("--since", metavar="时间", help="起始时间（ISO 8601，如 2026-01-01T00:00:00Z）")
    p.add_argument("--until", metavar="时间", help="截止时间")
    p.add_argument("--limit", type=int, default=50, help="最多显示几条，默认 50")


async def audit_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows, total = await take(
        c,
        AUDIT,
        args.limit,
        actor=args.who,
        action=args.action,
        target_type=args.target_type,
        target_id=args.target_id,
        since=args.since,
        until=args.until,
    )
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("时间", "created_at"),
            ("操作人", "actor_login"),
            ("动作", "action"),
            ("资源", lambda r: f"{r['target_type']}:{r['target_id']}"),
            ("变更", "diff"),
            ("IP", "ip"),
        ],
        empty="（没有符合条件的审计日志）",
    )
    footer(len(rows), total)
    return 0


# ---- 统计 ----


def register_stats(sub: Any) -> None:
    p = leaf(sub, "stats", "全平台用量统计（所有成员可看）", stats)
    p.add_argument("--start", metavar="日期", help="起始日，默认截止日前 29 天")
    p.add_argument("--end", metavar="日期", help="截止日，默认今天")
    p.add_argument(
        "--timezone",
        choices=("UTC", "Asia/Shanghai", "America/New_York"),
        help="按哪个时区分日",
    )


USAGE_COLUMNS: list[output.Column] = [
    ("消息", "messages"),
    ("输入", "input_tokens"),
    ("输出", "output_tokens"),
    ("缓存读取", "cache_read_tokens"),
    ("缓存写入", "cache_creation_tokens"),
    ("估算费用 $", "cost_usd"),
]


async def stats(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(
        "/api/admin/statistics", start=args.start, end=args.end, timezone=args.timezone
    )
    if args.json:
        output.dump(data)
        return 0
    print(f"{data['start']} 至 {data['end']}（{data['timezone']}，费用为估算）")
    output.fields(data["total"], [("人数", "users"), ("AI 员工数", "bots"), *USAGE_COLUMNS])
    print("\n按日：")
    output.table(data["daily"], [("日期", "day"), *USAGE_COLUMNS])
    print(f"\nAI 员工前 {data['ranking_limit']}：")
    output.table(data["by_bot"], [("AI 员工", "name"), ("人数", "users"), *USAGE_COLUMNS])
    print(f"\n成员前 {data['ranking_limit']}（按 Token 合计）：")
    output.table(data["by_user"], [("成员", "name"), ("Token 合计", "tokens"), *USAGE_COLUMNS])
    return 0


# ---- 对话记录 ----


def chat_filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--bot", metavar="AI员工", help="标识、名称或 id")
    p.add_argument("--user", help="发言人登录名（模糊匹配）或 id")
    p.add_argument("--status", help="状态，如 success、error、timeout")
    p.add_argument("--chat-type", help="会话类型，如 single、group、cron")
    p.add_argument("--keyword", help="在消息与回复里搜索；没给 --since、--until 时只查最近 30 天")
    p.add_argument("--token-id", help="业务系统日志里的令牌 id（jti）")
    p.add_argument("--since", metavar="时间", help="起始时间（ISO 8601）")
    p.add_argument("--until", metavar="时间", help="截止时间")
    p.add_argument(
        "--all-time", action="store_true", help="按 --keyword 搜索时查全部时间（记录多时较慢）"
    )


def register_chats(sub: Any) -> None:
    ops = group(sub, "chats", "对话记录（只看得到自己有份的部分）")
    p = leaf(ops, "list", "列出对话记录摘要，最新的在前", chats_list)
    chat_filters(p)
    p.add_argument("--limit", type=int, default=50, help="最多显示几条，默认 50")
    leaf(ops, "show", "查看一条对话的全文", chats_show).add_argument(
        "id", type=int, help="对话记录 id"
    )
    chat_filters(leaf(ops, "stats", "对话概览：总量、状态分布、Token 与按员工排行", chats_stats))


async def chat_params(c: AdminClient, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "bot_id": (await c.bot(args.bot))["id"] if args.bot else None,
        "user": args.user,
        "status": args.status,
        "chat_type": args.chat_type,
        "keyword": args.keyword,
        "token_id": args.token_id,
        "since": args.since,
        "until": args.until,
        "all_time": True if args.all_time else None,
    }


def keyword_window_note(data: dict[str, Any], args: argparse.Namespace) -> None:
    """接口把这次关键词搜索限在最近若干天时如实说出来；--json 时写到标准错误，不混进数据。"""
    days = data.get("keyword_window_days")
    if days is None:
        return
    print(
        f"\n只搜索了最近 {days} 天的对话；要查更早的，用 --since、--until 指定时间范围，"
        "或加 --all-time 搜索全部时间",
        file=sys.stderr if args.json else sys.stdout,
    )


async def chats_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows, data = await take_page(c, CHATS, args.limit, **await chat_params(c, args))
    if args.json:
        output.dump(rows)
        keyword_window_note(data, args)
        return 0
    output.table(
        rows,
        [
            ("id", "id"),
            ("时间", "request_at"),
            ("AI 员工", lambda r: r["bot_name"] or r["bot_key"]),
            ("发言人", lambda r: r["user_name"] or r["user_login"]),
            ("类型", "chat_type"),
            ("状态", "status"),
            ("耗时 ms", "latency_ms"),
            ("消息", lambda r: (r["message_preview"] or "")[:40]),
        ],
        empty="（没有符合条件的对话）",
    )
    footer(len(rows), data["total"])
    keyword_window_note(data, args)
    return 0


async def chats_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{CHATS}/{args.id}")
    if args.json:
        output.dump(data)
        return 0
    output.fields(
        data,
        [
            ("id", "id"),
            ("AI 员工", lambda d: f"{d['bot_key']}（{d['bot_name']}）"),
            ("平台", "platform"),
            ("发言人", lambda d: f"{d['user_login']}（{d['user_name']}）"),
            ("会话类型", "chat_type"),
            ("会话", "chat_id"),
            ("模型", "model"),
            ("状态", "status"),
            ("错误码", "error_code"),
            ("错误信息", "error_message"),
            ("请求时间", "request_at"),
            ("回复时间", "response_at"),
            ("耗时 ms", "latency_ms"),
            ("输入 / 输出 Token", lambda d: f"{d['input_tokens']} / {d['output_tokens']}"),
            ("估算费用 $", "cost_usd"),
            ("工具", "tools_used"),
            ("任务", "task_id"),
        ],
    )
    for title, key in (("引用", "quoted_content"), ("消息", "message_content")):
        if data[key]:
            print(f"\n{title}：\n{data[key]}")
    print(f"\n回复：\n{data['response_content'] or '-'}")
    if data["business_tokens"]:
        print("\n这一轮签发的业务令牌：")
        output.table(
            data["business_tokens"],
            [
                ("系统", "system_key"),
                ("令牌 id", "token_id"),
                ("主体", "subject"),
                ("签发", "issued_at"),
            ],
        )
    return 0


async def chats_stats(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{CHATS}/stats", **await chat_params(c, args))
    if args.json:
        output.dump(data)
        keyword_window_note(data, args)
        return 0
    tokens = data["tokens"]
    output.fields(
        data,
        [
            ("对话总数", "total"),
            ("按状态", "by_status"),
            ("平均耗时 ms", "avg_latency_ms"),
            ("输入 Token", lambda _: tokens["input"]),
            ("输出 Token", lambda _: tokens["output"]),
            ("缓存读取", lambda _: tokens["cache_read"]),
            ("缓存写入", lambda _: tokens["cache_creation"]),
        ],
    )
    print()
    output.table(
        data["by_bot"],
        [
            ("AI 员工", lambda r: r["bot_name"] or r["bot_key"]),
            ("总数", "total"),
            ("成功", "success"),
            ("失败", "error"),
            ("平均耗时 ms", "avg_latency_ms"),
        ],
    )
    keyword_window_note(data, args)
    return 0


# ---- 任务平台 ----


def register_tasks(sub: Any) -> None:
    ops = group(sub, "tasks", "任务平台：查看、新建、指派、回答、评论、完成任务（同网页任务页）")
    p = leaf(ops, "list", "列出任务，最新的在前", tasks_list)
    p.add_argument(
        "--view",
        choices=("all", "needs_me", "created", "watching", "local"),
        default="all",
        help="all 全部（默认）、needs_me 待我处理、created 我发起的、watching 我关注的、"
        "local 我接到本地开发的",
    )
    p.add_argument("--status", choices=WORK_TASK_STATUSES)
    p.add_argument("--assignee", metavar="执行人", help=ASSIGNEE_HELP)
    p.add_argument("--bot", metavar="AI员工", help="承接任务的 AI 员工（同 --assignee bot:…）")
    p.add_argument("--chat-id", help="群聊 id")
    p.add_argument("--keyword", help="在编号、标题与摘要里搜索")
    p.add_argument("--include-shadow", action="store_true", help="包含调度员旁听（shadow）时的记录")
    p.add_argument(
        "--all",
        action="store_true",
        help="把拆出来的步骤和问人的决策点也逐条列出（默认只列顶层的事）",
    )
    p.add_argument(
        "--records",
        action="store_true",
        help="把自动记下的接口任务、求助记录也列出来（默认不列）",
    )
    p.add_argument("--unfinished", action="store_true", help="只看还没结束的")
    p.add_argument("--limit", type=int, default=50, help="最多显示几条（1-200）")
    p.add_argument("--before-id", type=int, metavar="id", help="只看 id 小于它的（翻页用）")
    leaf(ops, "show", "查看任务详情、待回答的问题、事件与运行记录", tasks_show).add_argument(
        "code", help="任务编号"
    )

    p = leaf(
        ops, "create", "新建任务（指派给 AI 员工时加 --start 建好就开工，否则等人叫）", tasks_create
    )
    p.add_argument("title", help="标题")
    p.add_argument("--summary", help="一句话说明")
    add_brief(p)
    p.add_argument("--assignee", metavar="执行人", help=ASSIGNEE_HELP)
    p.add_argument("--start", action="store_true", help=START_HELP)
    add_task_fields(p)

    p = leaf(
        ops,
        "assign",
        "指派或改派（交给成员或 AI 员工）；AI 员工牵头的转给成员时，默认只换个人点这张卡",
        tasks_assign,
    )
    p.add_argument("code", help="任务编号")
    p.add_argument("assignee", metavar="执行人", help=ASSIGNEE_HELP)
    p.add_argument("--note", default="", help="交接说明")
    p.add_argument("--review", type=on_off, metavar="on|off", help="交付后是否要验收")
    p.add_argument("--start", action="store_true", help=START_HELP)
    p.add_argument(
        "--mode",
        choices=("card", "whole"),
        help="AI 员工牵头的事转给成员：card 只换个人点这张卡，AI 继续牵头（有卡在等人时的默认）；"
        "whole 整件事由他负责，AI 停下",
    )
    p.add_argument(
        "--children",
        choices=("stop", "keep"),
        help="配合 --mode whole：没结束的子任务和没答的问题，停掉还是继续（有结果私聊告诉他）",
    )
    p.add_argument(
        "--card", metavar="任务编号", help="配合 --mode card：有几张卡在等人时，换哪件任务上的那张"
    )

    leaf(ops, "start", "叫任务上的 AI 员工开工或接着做（以你的身份做）", tasks_start).add_argument(
        "code", help="任务编号"
    )

    p = leaf(
        ops,
        "take",
        "接手在本地开发：AI 员工不再派人改代码，继续管验收和复测；打印背景和分支名",
        tasks_take,
    )
    p.add_argument("codes", nargs="+", metavar="编号", help="任务编号，可以一次接几件")
    p = leaf(ops, "ready", "本地这一轮改好了：叫 AI 员工安排复测、验收", tasks_ready)
    p.add_argument("codes", nargs="+", metavar="编号", help="任务编号，可以一次报几件")
    p.add_argument("-m", "--message", default="", help="改了什么、在哪测、怎么验收")
    p.add_argument(
        "--pr",
        action="append",
        default=[],
        metavar="链接",
        help="标题和分支名都没写任务编号的 PR，可写多次（写了编号的平台已经自动关联）",
    )
    p = leaf(ops, "return", "不在本地做了，开发交回 AI 员工", tasks_return)
    p.add_argument("code", help="任务编号")
    p.add_argument("-m", "--message", default="", help="做到哪了、还剩什么")

    leaf(
        ops,
        "start-follow-ups",
        "交付后安排给 AI 员工、还没开工的一起开工（清单上的都算选「做」）",
        tasks_start_follow_ups,
    ).add_argument("code", help="交付了的那件任务的编号")

    p = leaf(
        ops,
        "answer",
        "回答任务上待回答的问题（已完成/收到/交给 AI 试试/转给别人/不该我做/不用做、"
        "验收通过/退回、其他）",
        tasks_answer,
    )
    p.add_argument("code", help="任务编号")
    p.add_argument(
        "option",
        help="选项 key：done（已完成）、received（收到，只是回执）、try_ai（交给 AI 试试）、"
        "decline（不该我做 / 不同意）、unneeded（不用做，由提出人定关不关）、"
        "accept（写了方案的：我自己做）、pass、reject、other 或问题给出的其他选项",
    )
    p.add_argument("--to", metavar="执行人", help="转给别人（transfer）、改派（reassign）时交给谁")
    p.add_argument(
        "text",
        nargs="?",
        default="",
        help="补充说明（decline、unneeded、reject、other、again 必填）",
    )
    p.add_argument("--ask-id", help="问题 id（默认取任务当前的问题）")
    p.add_argument(
        "--pick",
        action="append",
        metavar="条目=选项",
        help="逐条答复（选项 items）时每条选哪个，如 q1=a；可写多次，没写的按推荐",
    )
    p.add_argument(
        "--note", action="append", metavar="条目=备注", help="逐条答复时某条的备注，可写多次"
    )

    for name, help_text in (
        ("comment", "评论；AI 员工停下来等人时，能管这件事的人评论会交回它接着做"),
        ("complete", "你手上的事做完了：标记已完成，结果说明可以不写"),
        ("reopen", "重新打开已完成或已取消的任务，可附原因"),
        ("cancel", "取消任务，可附原因"),
    ):
        p = leaf(ops, name, help_text, tasks_text)
        p.add_argument("code", help="任务编号")
        p.add_argument("text", nargs="?" if name != "comment" else None, default="", help="内容")
        if name in ("cancel", "complete"):
            add_yes(p)

    p = leaf(ops, "update", "修改任务（只改给出的字段）", tasks_update)
    p.add_argument("code", help="任务编号")
    p.add_argument("--title", help="标题")
    p.add_argument("--summary", help="一句话说明")
    add_brief(p)
    add_task_fields(p)
    p.add_argument("--no-due", action="store_true", help="清掉截止时间")
    p.add_argument("--no-reviewer", action="store_true", help="清掉验收人（改由代表人验收）")

    p = leaf(ops, "watch", "关注或取消关注任务", tasks_watch)
    p.add_argument("code", help="任务编号")
    switch = p.add_mutually_exclusive_group(required=True)
    switch.add_argument("--on", dest="on", action="store_true", help="关注")
    switch.add_argument("--off", dest="on", action="store_false", help="取消关注")

    p = leaf(ops, "attachments", "列出任务附件（群里发的、任务页上传的）", tasks_attachments)
    p.add_argument("code", help="任务编号")

    p = leaf(ops, "attachments-download", "下载一个任务附件", tasks_attachments_download)
    p.add_argument("code", help="任务编号")
    p.add_argument("id", type=int, help="附件 id（见 attachments）")
    p.add_argument("-o", "--output", help="保存到的文件；不写时原样输出到标准输出")

    p = leaf(ops, "attachments-upload", "给任务上传一个附件", tasks_attachments_upload)
    p.add_argument("code", help="任务编号")
    p.add_argument("file", help="本机文件路径")

    p = leaf(ops, "stats", "运营统计：积压、各来源处理时长、交接次数、一次验收通过率", tasks_stats)
    p.add_argument("--days", type=int, default=30, help="统计最近几天（1-365）")

    p = leaf(ops, "signals", "叫醒快慢、没人管的事、判断模型新旧问法的差别", tasks_signals)
    p.add_argument("--days", type=int, default=1, help="看最近几天（1-30）")

    p = leaf(
        ops, "asks", "提问体检：推荐采纳率、先定了又被改的比例、答复耗时（平台管理员）", tasks_asks
    )
    p.add_argument("--days", type=int, default=30, help="看最近几天问的（1-365）")

    p = leaf(ops, "tiers", "派活时选的模型档位：各档成本、返工，和逐件的选择与理由", tasks_tiers)
    p.add_argument("--days", type=int, default=7, help="看最近几天派的（1-90）")


ASSIGNEE_HELP = (
    "AI 员工（标识、名称或 id）或成员（登录名、邮箱或姓名）；两边都匹配时写 bot:标识 或 user:登录名"
)
START_HELP = "交给 AI 员工时马上开工，以你的身份做；开不了时任务照样留着，原因写到标准错误"


def add_brief(p: argparse.ArgumentParser) -> None:
    brief = p.add_mutually_exclusive_group()
    brief.add_argument("--brief", help="背景与要求")
    brief.add_argument("--brief-file", metavar="文件", help="从文件读背景与要求，- 表示标准输入")


def add_task_fields(p: argparse.ArgumentParser) -> None:
    p.add_argument("--reviewer", metavar="成员", help="验收人（默认代表人）")
    p.add_argument("--review", type=on_off, metavar="on|off", help="交付后是否要验收")
    p.add_argument("--priority", choices=WORK_TASK_PRIORITIES)
    p.add_argument(
        "--due",
        type=due_time,
        metavar="时间",
        help="截止时间，ISO 格式（2026-12-01 或 2026-12-01T18:00）；不带时区按本机时区",
    )


def due_time(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("时间格式应为 2026-12-01 或 2026-12-01T18:00") from None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.isoformat()


async def task_assignee(c: AdminClient, ref: str) -> dict[str, str]:
    """执行人：bot:/user: 前缀指定类型；不带前缀时两边都找，只能匹配上一边。"""
    kind, sep, rest = ref.partition(":")
    if sep and kind in ("bot", "user"):
        if kind == "bot":
            return {"type": "bot", "id": str((await c.bot(rest))["id"])}
        return {"type": "human", "id": str((await c.user(rest))["id"])}
    found: list[dict[str, str]] = []
    errors: list[str] = []
    for kind, lookup in (("bot", c.bot), ("human", c.user)):
        try:
            found.append({"type": kind, "id": str((await lookup(ref))["id"])})
        except CliError as exc:
            errors.append(str(exc))
    if len(found) > 1:
        raise CliError(f"「{ref}」既是 AI 员工又是成员，请写 bot:{ref} 或 user:{ref}")
    if not found:
        # 优先给「匹配到多个」这类更具体的提示。
        raise CliError(next((e for e in errors if "多个" in e), f"找不到 AI 员工或成员：{ref}"))
    return found[0]


def actor_name(value: dict[str, Any] | None) -> str | None:
    return value["name"] if value else None


def start_mode(row: dict[str, Any]) -> str | None:
    if row.get("needs_drive"):
        return "待叫开工"
    return row.get("start_mode")


async def tasks_list(c: AdminClient, args: argparse.Namespace) -> int:
    target = None
    if args.assignee:
        target = await task_assignee(c, args.assignee)
    elif args.bot:
        target = {"type": "bot", "id": str((await c.bot(args.bot))["id"])}
    data = await c.get(
        TASKS,
        view=None if args.view == "local" else args.view,
        local=True if args.view == "local" else None,
        status=args.status,
        assignee_bot_id=target["id"] if target and target["type"] == "bot" else None,
        assignee_user_id=target["id"] if target and target["type"] == "human" else None,
        chat_id=args.chat_id,
        include_shadow=args.include_shadow,
        scope="all" if args.all else None,
        records=True if args.records else None,
        unfinished=True if args.unfinished else None,
        q=args.keyword,
        limit=args.limit,
        before_id=args.before_id,
    )
    if args.json:
        output.dump(data)
        return 0
    output.table(
        data["items"],
        [
            ("编号", "code"),
            ("状态", "status"),
            ("优先级", "priority"),
            ("标题", "title"),
            ("承接", lambda r: actor_name(r["assignee"])),
            ("开工方式", start_mode),
            ("截止", "due_at"),
            ("提出人", "requester_name"),
            ("更新时间", "updated_at"),
        ],
        empty="（没有任务）",
    )
    if data["counts"]:
        counts = "，".join(f"{k} {v}" for k, v in sorted(data["counts"].items()))
        print(f"\n按状态：{counts}")
    if data.get("needs_me"):
        print(f"待我处理：{data['needs_me']}（--view needs_me 查看）")
    for held in data.get("same_cause") or []:
        codes = "、".join(task["code"] for task in held["tasks"])
        todo = f"补上 {held['repo']} 的权限" if held["repo"] else "填一次"
        print(f"GitHub 令牌{todo}，这 {len(held['tasks'])} 件接着走（算一件）：{codes}")
    return 0


async def tasks_show(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{TASKS}/{args.code}")
    if args.json:
        output.dump(data)
        return 0
    print_task(data)
    return 0


def parent_line(data: dict[str, Any]) -> str | None:
    parent = data.get("parent")
    return f"{parent['code']} {parent['title']}" if parent else None


def print_task(data: dict[str, Any]) -> None:
    output.fields(
        data,
        [
            ("编号", "code"),
            ("标题", "title"),
            ("状态", "status"),
            ("现在", "now"),
            ("优先级", "priority"),
            ("截止", "due_at"),
            ("承接", lambda d: actor_name(d["assignee"])),
            ("本地开发", _local),
            ("开工方式", start_mode),
            ("代表人", lambda d: actor_name(d["principal"])),
            ("验收人", lambda d: actor_name(d["reviewer"])),
            ("要验收", "review_required"),
            ("调度员", lambda d: actor_name(d["dispatcher"])),
            ("提出人", lambda d: d["requester_name"] or actor_name(d["requester"])),
            ("来源", "source"),
            ("平台", "platform"),
            ("群聊", "chat_id"),
            ("父任务", parent_line),
            ("相关任务", "related_codes"),
            ("关注的人", lambda d: [w["name"] for w in d.get("watchers") or []]),
            ("我在关注", "watching"),
            ("我能管理", "can_manage"),
            ("创建时间", "created_at"),
            ("关闭时间", "closed_at"),
            ("摘要", "summary"),
        ],
    )
    ask = data.get("ask")
    if ask:
        print(f"\n待回答（{ask['kind']}，问 {actor_name(ask['to']) or '-'}）：{ask['question']}")
        if ask.get("why"):
            print(f"原因：{ask['why']}")
        if plan := ask.get("proposal"):
            print(f"做什么：{plan['action']}")
            print(f"谁执行：{plan['bot_name']}（以点同意的人的身份）")
            print(f"影响范围：{plan['impact']}")
            print(f"怎么核对：{plan['verify']}")
            print(f"怎么回滚：{plan['rollback']}")
            for line in plan.get("writes") or []:
                print(line)
        if doing := ask.get("doing"):
            print(
                f"照这个做：{doing['action']}（影响范围：{doing['impact']}；核对：{doing['verify']}）"
            )
            print(f"怎么回滚：{doing['rollback']}")
            for line in doing.get("writes") or []:
                print(line)
        if steps := ask.get("steps"):
            print(f"要做什么：{steps.get('todo') or '-'}")
            print(f"去哪做：{steps.get('where') or '-'}")
        if ask.get("human_only"):
            print(f"目前只能由人执行：{ask['human_only']}")
        for item in ask.get("items") or []:
            print(f"{item['key']}：{item['question']}")
            picks = [
                f"{o['key']}={o['label']}" + ("（推荐）" if o["key"] == item["recommended"] else "")
                for o in item["options"]
            ]
            print(f"  选项：{'，'.join(picks)}")
        keys = [f"{o['key']}={o['label']}" for o in ask["options"]]
        if ask.get("other"):
            keys.append("other=其他")
        print(f"选项：{'，'.join(keys)}（{'、'.join(ask['needs_text'])} 要写说明）")
        print(f"问题 id：{ask['id']}；能回答：{output.text(ask['can_answer'])}")
    after = (data.get("overview") or {}).get("aftercare")
    if after:
        print("\n交付后的安排：")
        for item in after:
            print(aftercare_line(item))
    if data.get("children"):
        print("\n子任务：")
        output.table(
            data["children"],
            [
                ("编号", "code"),
                ("状态", "status"),
                ("标题", "title"),
                ("承接", lambda r: actor_name(r["assignee"])),
            ],
        )
    if data.get("artifacts"):
        print("\n产出：")
        for item in data["artifacts"]:
            print(f"- {output.text(item)}")
    if "events" in data:
        print("\n事件：")
        output.table(
            data["events"],
            [
                ("时间", "created_at"),
                ("类型", "kind"),
                ("由谁", lambda e: e["actor_name"] or e["actor_type"]),
                ("内容", "human_text"),
            ],
        )
    agent = data.get("agent") or {}
    if agent.get("runs"):
        print("\n运行记录：")
        output.table(
            agent["runs"],
            [
                ("id", "id"),
                ("AI 员工", lambda r: actor_name(r["bot"])),
                ("触发", "trigger"),
                ("状态", "status"),
                ("模型", run_model),
                ("结果", "outcome"),
                ("开始", "started_at"),
                ("结束", "ended_at"),
            ],
        )
    if agent.get("tier"):
        print(f"\n模型档位：{agent['tier']}（{agent.get('tier_reason') or '没写理由'}）")
    for title, key in (
        ("交接说明（brief）", "brief"),
        ("记要（digest）", "digest"),
        ("完整汇报（report）", "report"),
    ):
        if agent.get(key):
            print(f"\n{title}：\n{agent[key]}")


def echo(args: argparse.Namespace, data: dict[str, Any]) -> int:
    """写操作的回显：--json 打全部，否则一行编号、状态和现在在等什么。"""
    if args.json:
        output.dump(data)
    else:
        print(f"{data['code']}  {data['status']}  {data['now']}")
    return 0


def brief_of(args: argparse.Namespace) -> str | None:
    if args.brief_file:
        return read_text(args.brief_file)
    return args.brief  # type: ignore[no-any-return]


async def task_fields(c: AdminClient, args: argparse.Namespace) -> dict[str, Any]:
    body = changed(
        args,
        {
            "summary": "summary",
            "review": "review_required",
            "priority": "priority",
            "due": "due_at",
        },
    )
    brief = brief_of(args)
    if brief is not None:
        body["brief"] = brief
    if args.reviewer:
        body["reviewer_user_id"] = str((await c.user(args.reviewer))["id"])
    return body


def started_or_why(result: Any) -> Any:
    """带 --start 但没开成：把原因写到标准错误，任务本身照样建好、派好了。"""
    if isinstance(result, dict) and result.get("start_error"):
        print(f"没能直接开工：{result['start_error']}", file=sys.stderr)
    return result


async def tasks_create(c: AdminClient, args: argparse.Namespace) -> int:
    body = {"title": args.title, **await task_fields(c, args)}
    if args.assignee:
        body["assignee"] = await task_assignee(c, args.assignee)
    if args.start:
        body["start"] = True
    return echo(args, started_or_why(await c.request("POST", TASKS, body=body)))


async def tasks_assign(c: AdminClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"assignee": await task_assignee(c, args.assignee), "note": args.note}
    if args.review is not None:
        body["review_required"] = args.review
    if args.start:
        body["start"] = True
    for key in ("mode", "children", "card"):
        if value := getattr(args, key):
            body[key] = value
    result = await c.request("POST", f"{TASKS}/{args.code}/assign", body=body)
    return echo(args, started_or_why(result))


async def tasks_start(c: AdminClient, args: argparse.Namespace) -> int:
    return echo(args, await c.request("POST", f"{TASKS}/{args.code}/start", body={}))


def _local(data: dict[str, Any]) -> str | None:
    held = data.get("local_dev")
    if not held:
        return None
    doing = "在本地开发" if held["state"] == "working" else "在本地改好了一轮，等测试和验收"
    return f"{held['name']}{doing}（{held['at']}）"


async def tasks_take(c: AdminClient, args: argparse.Namespace) -> int:
    found = []
    for wanted in args.codes:
        # 一件一件接、接好就打印：后面的接不了时，看得出前面的已经接手了。
        data = await c.request("POST", f"{TASKS}/{wanted}/take", body={})
        found.append(data)
        if args.json:
            continue
        code = data["code"]
        print(f"\n{code} {data['title']}：已接手，{data['now']}")
        if data.get("summary"):
            print(f"一句话说明：{data['summary']}")
        if brief := (data.get("agent") or {}).get("brief"):
            print(f"背景与要求：\n{brief}")
        history = (data.get("delivery") or {}).get("history") or []
        prs = dict.fromkeys(one["url"] for one in history if one.get("stage") == "pr_open")
        for url in prs:
            print(f"已有的 PR：{url}")
        said = [e for e in data.get("events") or [] if e["actor_type"] == "human"]
        if said:
            print("最近大家说的：")
            for event in said[-10:]:
                print(f"- {event['created_at']} {event['human_text']}")
        print(f"全部经过：coreman tasks show {code}")
    if args.json:
        output.dump(found)
        return 0
    codes = " ".join(data["code"] for data in found)
    branch = "-".join(data["code"].replace("-", "").lower() for data in found)
    print(f"\n分支名建议：{branch}-<简短说明>；PR 标题写上 {codes}，合并和部署会自动记到任务上")
    print(f"改好了：coreman tasks ready {codes} -m 改了什么、在哪测")
    return 0


async def tasks_ready(c: AdminClient, args: argparse.Namespace) -> int:
    body = {"text": args.message, "prs": args.pr}
    found = []
    for code in args.codes:
        data = await c.request("POST", f"{TASKS}/{code}/ready", body=body)
        found.append(data)
        if not args.json:
            echo(args, data)
    if args.json:
        output.dump(found)
    return 0


async def tasks_return(c: AdminClient, args: argparse.Namespace) -> int:
    body = {"text": args.message}
    return echo(args, await c.request("POST", f"{TASKS}/{args.code}/return", body=body))


async def tasks_start_follow_ups(c: AdminClient, args: argparse.Namespace) -> int:
    return echo(args, await c.request("POST", f"{TASKS}/{args.code}/start-follow-ups"))


async def tasks_answer(c: AdminClient, args: argparse.Namespace) -> int:
    ask_id = args.ask_id
    if ask_id is None:
        ask = (await c.get(f"{TASKS}/{args.code}"))["ask"]
        if not ask:
            raise CliError(f"{args.code} 现在没有待回答的问题")
        if args.option in ask["needs_text"] and not args.text.strip():
            raise CliError(f"选 {args.option} 要写一句说明")
        ask_id = ask["id"]
    body: dict[str, Any] = {"ask_id": ask_id, "option": args.option, "text": args.text}
    if args.to:
        body["assignee"] = await task_assignee(c, args.to)
    # 逐条答复（选项 items）：--pick q1=a、--note q1=备注，按条目 key。
    for flag, key in (("pick", "picks"), ("note", "notes")):
        pairs = {}
        for raw in getattr(args, flag) or []:
            name, sep, value = raw.partition("=")
            if not sep or not name.strip():
                raise CliError(f"--{flag} 要写成 条目=值，例如 q1=a")
            pairs[name.strip()] = value
        if pairs:
            body[key] = pairs
    return echo(args, await c.request("POST", f"{TASKS}/{args.code}/answer", body=body))


async def tasks_text(c: AdminClient, args: argparse.Namespace) -> int:
    if args.operation == "cancel" and not args.yes:
        raise CliError(f"取消 {args.code} 会通知相关的人，确认无误后加 --yes 再执行")
    if args.operation == "complete" and not args.yes:
        # 关这件会把下面没结束的子任务一并取消：还在执行的先提示，确认后加 --yes。
        running = (await c.get(f"{TASKS}/{args.code}")).get("running_descendants") or []
        if running:
            codes = "、".join(f"{r['code']} {r['title']}" for r in running[:5])
            raise CliError(
                f"{args.code} 下面有 {len(running)} 件子任务正在执行（{codes}），"
                "完成这件会一并叫停并取消它们；确认后加 --yes 再执行"
            )
    path = f"{TASKS}/{args.code}/{args.operation}"
    return echo(args, await c.request("POST", path, body={"text": args.text}))


async def tasks_update(c: AdminClient, args: argparse.Namespace) -> int:
    body = await task_fields(c, args)
    if args.title is not None:
        body["title"] = args.title
    if args.no_due:
        if args.due is not None:
            raise CliError("--due 和 --no-due 只能给一个")
        body["due_at"] = None
    if args.no_reviewer:
        if args.reviewer:
            raise CliError("--reviewer 和 --no-reviewer 只能给一个")
        body["reviewer_user_id"] = None
    if not body:
        raise CliError("没有要改的字段")
    return echo(args, await c.request("PATCH", f"{TASKS}/{args.code}", body=body))


def _load(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CliError(f"读不了文件 {path}：{exc.strerror}") from None


def _save(target: str, content: bytes) -> None:
    try:
        Path(target).write_bytes(content)
    except OSError as exc:
        raise CliError(f"写不了文件 {target}：{exc.strerror}") from None


async def tasks_attachments(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.request("GET", f"{TASKS}/{args.code}/attachments")
    if args.json:
        output.dump(rows)
    elif not rows:
        print("还没有附件")
    else:
        for row in rows:
            print(f"{row['id']}\t{row['filename']}\t{row['size']}\t{row['from']}")
    return 0


async def tasks_attachments_download(c: AdminClient, args: argparse.Namespace) -> int:
    resp = await c.http.get(f"{TASKS}/{args.code}/attachments/{args.id}/download")
    if resp.status_code >= 400:
        payload = parse(resp)
        message = payload.get("message") if isinstance(payload, dict) else None
        raise CliError(message or f"HTTP {resp.status_code}")
    if args.output:
        _save(args.output, resp.content)
        print(f"已保存到 {args.output}（{len(resp.content)} 字节）")
        return 0
    sys.stdout.flush()
    sys.stdout.buffer.write(resp.content)
    sys.stdout.buffer.flush()
    return 0


async def tasks_attachments_upload(c: AdminClient, args: argparse.Namespace) -> int:
    path = Path(args.file)
    content = _load(path)
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    resp = await c.http.post(
        f"{TASKS}/{args.code}/attachments", files={"file": (path.name, content, media)}
    )
    payload = parse(resp)
    if resp.status_code >= 400 or (isinstance(payload, dict) and payload.get("code", 0) != 0):
        message = payload.get("message") if isinstance(payload, dict) else None
        raise CliError(message or f"HTTP {resp.status_code}")
    row = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(row, dict):
        raise CliError("上传结果读不出来")
    if args.json:
        output.dump(row)
    else:
        print(f"已上传：{row['id']}\t{row['filename']}")
    return 0


async def tasks_watch(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", f"{TASKS}/{args.code}/watch", body={"on": args.on})
    if args.json:
        output.dump(data)
    else:
        print(f"{data['code']}  {'已关注' if data['watching'] else '已取消关注'}")
    return 0


AFTERCARE_KINDS = {
    "check": "验收",
    "decide": "拍板",
    "todo": "待办",
    "ai": "AI 接着做",
    "notice": "知会",
}


AFTERCARE_CHOICES = {
    "open": "还没选",
    "skip": "不做",
    "later": "以后再说",
    "archived": "没人选，已归档",
}


def aftercare_line(item: dict[str, Any]) -> str:
    line = f"- {AFTERCARE_KINDS.get(item['kind'], item['kind'])}：{item['to_name']} {item['text']}"
    if item["code"]:
        line += f"（{item['code']} {item['status'] or '-'}）"
    elif choice := item.get("choice"):
        line += f"（{AFTERCARE_CHOICES.get(choice, choice)}）"
    return line


async def tasks_stats(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{TASKS}/stats", days=args.days)
    if args.json:
        output.dump(data)
        return 0
    output.fields(
        data,
        [
            ("统计天数", "days"),
            ("平均交接次数", "handoffs_per_task"),
            ("AI 员工一次验收通过率", "agent_first_pass_rate"),
            ("AI 员工验收过的任务", "agent_reviewed"),
        ],
    )
    print("\n积压（未关闭）：")
    output.table(
        data["backlog"],
        [
            ("执行人", lambda r: actor_name(r["assignee"]) or "未指派"),
            ("未关闭", "open"),
            ("已逾期", "overdue"),
        ],
    )
    print("\n按来源：")
    output.table(
        data["by_source"],
        [
            ("来源", "source"),
            ("新建", "created"),
            ("完成", "done"),
            ("平均处理小时", "avg_hours"),
        ],
    )
    return 0


def _lasted(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    minutes = seconds / 60
    return f"{minutes:.1f} 分钟" if minutes < 60 else f"{minutes / 60:.1f} 小时"


def _percent(rate: float | None) -> str:
    return "-" if rate is None else f"{rate:.1%}"


def run_model(run: dict[str, Any]) -> str:
    """这一轮用的模型；和按档位算的不一样时把应该用的也写上。"""
    used = " ".join(x for x in (run.get("model"), run.get("effort")) if x)
    planned = " ".join(x for x in (run.get("planned_model"), run.get("planned_effort")) if x)
    return f"{used}（{run.get('model_note')}：{planned}）" if planned not in ("", used) else used


ASK_KINDS = {
    "choice": "选一项（没写理由）",
    "risky": "动正式环境、花钱",
    "his_call": "他说过要自己定",
    "only_he": "只有他知道",
    "unsure": "判断不出推荐哪个",
    "cleanup": "要不要清理",
    "settled": "先定了发给他看",
    "acceptance": "验收",
    "plan": "确认讨论结论",
    "merge": "合并",
    "release": "发布",
    "approval": "请他批准",
}


async def tasks_asks(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{TASKS}/asks", days=args.days)
    if args.json:
        output.dump(data)
        return 0
    columns: list[Any] = [
        ("AI 员工", lambda r: r["bot"] or "（合计）"),
        ("类型", lambda r: ASK_KINDS.get(r["kind"], r["kind"])),
        ("条数", "asked"),
        ("已答", "answered"),
        ("别处答了", "elsewhere"),
        ("有推荐且已答", "recommended"),
        ("推荐采纳率", lambda r: _percent(r["adoption_rate"])),
        ("采纳但写了备注", "adopted_with_note"),
        ("被改/先定", lambda r: _percent(r["changed_rate"])),
        ("被改/回应过", lambda r: _percent(r["changed_rate_of_responded"])),
        ("同意率", lambda r: _percent(r["agreed_rate"])),
        ("答复中位（小时）", "median_hours"),
        ("九成在（小时）内", "p90_hours"),
    ]
    print(f"最近 {data['days']} 天问的，一条问题算一条：")
    output.table(data["ordinary"], columns, empty="（没有）")
    print("\n合并、发布、动钱、动正式环境（采纳率再高也照样要问）：")
    output.table(data["sensitive"], columns, empty="（没有）")
    print("\n看数时留意：")
    for note in data["notes"]:
        print(f"- {note}")
    return 0


async def tasks_tiers(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{TASKS}/tiers", days=args.days)
    if args.json:
        output.dump(data)
        return 0
    print(f"最近 {data['days']} 天派的，当前设置 {data['mode']}：")
    output.table(
        data["tiers"],
        [
            ("档位", "tier"),
            ("件数", "tasks"),
            ("轮数", "runs"),
            ("成本（美元）", "cost_usd"),
            ("缓存读", "cache_read_tokens"),
            ("缓存写", "cache_creation_tokens"),
            ("升过档", "raised"),
            ("叫起重做", "restarted"),
            ("取消", "cancelled"),
        ],
    )
    print("\n逐件：")
    output.table(
        data["tasks"],
        [
            ("编号", "code"),
            ("标题", "title"),
            ("AI 员工", "bot"),
            ("档位", "tier"),
            ("理由", "reason"),
            ("用的模型", "models"),
            ("应该用", "planned"),
        ],
    )
    return 0


async def tasks_signals(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{TASKS}/signals", days=args.days)
    if args.json:
        output.dump(data)
        return 0
    print(f"最近 {data['days']} 天，从事情发生到那一轮开始：")
    output.table(
        data["wakes"],
        [
            ("来源", "source"),
            ("次数", "count"),
            ("中位", lambda r: _lasted(r["median"])),
            ("p90", lambda r: _lasted(r["p90"])),
            ("最长", lambda r: _lasted(r["longest"])),
            ("还没开始", "not_started"),
            ("没开始就撤了", "never_started"),
        ],
    )
    print("\n最慢的：")
    output.table(
        data["slowest"],
        [
            ("编号", "code"),
            ("来源", "source"),
            ("时长", lambda r: _lasted(r["seconds"]) + ("" if r["started"] else "，还没开始")),
        ],
    )
    print("\n没人管的，按原因：")
    output.table(data["nobody"]["by_reason"], [("原因", "text"), ("次数", "count")])
    print("\n此刻没人管的：")
    output.table(
        data["nobody"]["current"],
        [("编号", "code"), ("状态", "status"), ("原因", "text"), ("上次有变化", "since")],
    )
    judge, idle = data["judge"], data["idle"]
    print("\n判断模型：")
    output.table(
        [{"way": "原来的问法", **judge["live"]}, {"way": "新问法（只记录）", **judge["shadow"]}],
        [
            ("", "way"),
            ("问了", "asked"),
            ("说叫", "yes"),
            ("失败", "failed"),
            ("失败率", lambda r: _percent(r["failure_rate"])),
        ],
    )
    print(
        f"没问就叫的：没配模型 {judge['live']['unset']} 次，"
        f"看着卡住了 {judge['live']['stalled']} 次"
    )
    print(
        f"两边都有答案的 {judge['compared']} 次里不一致 "
        f"{judge['only_live_yes'] + judge['only_shadow_yes']} 次："
        f"只有原来的说叫 {judge['only_live_yes']}，只有新的说叫 {judge['only_shadow_yes']}"
    )
    print(
        f"\n叫起来之后什么都没做的：{idle['turns']} 轮里 {idle['idle']} 轮"
        f"（{_percent(idle['rate'])}）"
    )
    return 0


# ---- 仓库放行 ----


def register_repo_gates(sub: Any) -> None:
    ops = group(sub, "repo-gates", "仓库放行：这个仓库的合并、上线由谁点同意")
    leaf(ops, "list", "列出登记的仓库", repo_gates_list)
    p = leaf(ops, "set", "登记或修改一个仓库（整条覆盖）", repo_gates_set)
    p.add_argument("repo", help="<组织>/<仓库>，也可以写仓库链接")
    p.add_argument(
        "--kind",
        required=True,
        choices=REPO_GATE_KINDS,
        help="external 面向外部用户，internal 内部系统",
    )
    p.add_argument(
        "--approver",
        action="append",
        required=True,
        metavar="成员",
        help="放行人（登录名、邮箱、姓名或 id），可重复；先后就是询问的顺序",
    )
    p.add_argument("--note", default="", help="备注")
    p.add_argument(
        "--release",
        action="append",
        metavar="环境=流程文件[,输入=值…][,migrate:输入=值…]",
        help="点同意后平台自己发布：发到这个环境跑哪个 workflow 文件，可重复，先后就是发布的先后；"
        "输入的值里 {tag} 是要发的版本。例 sand=promote.yml,tag={tag}。migrate: 开头的是带表结构"
        "改动时才加上的输入，不登记的平台发布时不执行表结构改动。不写保持原来登记的",
    )
    p.add_argument(
        "--no-verify",
        action="store_true",
        help="和 --release 一起用：这个仓库没有测试环境，合并后不先派 AI 复测、直接上线"
        "（只登记一个环境的仓库默认先复测）",
    )
    p.add_argument("--no-releases", action="store_true", help="清掉登记的发布步骤")
    p.add_argument(
        "--watch-live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="上线后要不要做线上验收：盯正式环境的日志和数据，看够了调度员再收尾。"
        "面向外部用户、有真实流量的仓库打开；不写保持原来登记的",
    )
    p.add_argument(
        "--by-hand",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="这个仓库没有发布流程，合并后由有权限的人手工生效（例如集群配置）：不发发布卡，"
        "核对生效后直接算上线。不能和 --release 一起登记；不写保持原来登记的",
    )
    leaf(ops, "remove", "删除一个仓库的登记", repo_gates_remove).add_argument("repo")


def repo_gate_path(raw: str) -> str:
    """接口按路径收仓库名；链接先在这边化成 <组织>/<仓库>，认不出的原样交给接口报错。"""
    return f"{REPO_GATES}/{gate.normalize(raw) or raw}"


def repo_gate_approvers(row: dict[str, Any]) -> str:
    return "、".join(
        u["name"] + ("" if u["active"] else "（已停用）") for u in row.get("approvers") or []
    )


# `--release` 里带这个开头的输入：带表结构改动时才加上。
MIGRATE = "migrate:"


def repo_release(raw: str) -> dict[str, Any]:
    """`环境=流程文件[,输入=值…][,migrate:输入=值…]` 拆成接口要的样子；写法不对原因写明。"""
    pairs = [part.partition("=") for part in raw.split(",")]
    if any(not eq or not key.strip() or not value.strip() for key, eq, value in pairs):
        raise CliError(f"--release 要写成 环境=流程文件[,输入=值…]：{raw}")
    (env, _, workflow), *rest = pairs
    inputs = {key.strip(): value.strip() for key, _, value in rest}
    migrate = {k.removeprefix(MIGRATE): v for k, v in inputs.items() if k.startswith(MIGRATE)}
    return {
        "env": env.strip(),
        "workflow": workflow.strip(),
        "inputs": {k: v for k, v in inputs.items() if not k.startswith(MIGRATE)},
        **({"migrate_inputs": migrate} if migrate else {}),
    }


def repo_gate_releases(row: dict[str, Any]) -> str:
    """`sand（a.yml） → prod（b.yml，执行表结构改动：migrate=true）`"""
    if row.get("by_hand"):
        return "合并后手工生效"
    steps = []
    for item in row.get("releases") or []:
        extra = ",".join(f"{k}={v}" for k, v in (item.get("migrate_inputs") or {}).items())
        steps.append(
            f"{item['env']}（{item['workflow']}"
            + (f"，执行表结构改动：{extra}）" if extra else "）")
        )
    off = any(item.get("verify") is False for item in row.get("releases") or [])
    return " → ".join(steps) + ("（合并后不复测）" if off else "")


async def repo_gates_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(REPO_GATES)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("仓库", "repo"),
                ("类型", "kind"),
                ("放行人", repo_gate_approvers),
                ("发布步骤", repo_gate_releases),
                ("线上验收", lambda row: "做" if row.get("watch_live") else ""),
                ("备注", "note"),
                ("更新时间", "updated_at"),
            ],
        )
    return 0


async def repo_gates_set(c: AdminClient, args: argparse.Namespace) -> int:
    if args.release and args.no_releases:
        raise CliError("--release 和 --no-releases 不能一起用")
    if args.no_verify and not args.release:
        raise CliError("--no-verify 要和 --release 一起用")
    releases = [
        {**repo_release(raw), **({"verify": False} if args.no_verify else {})}
        for raw in args.release or []
    ]
    approvers = [(await c.user(ref))["id"] for ref in args.approver]
    body: dict[str, Any] = {"kind": args.kind, "approvers": approvers, "note": args.note}
    if releases or args.no_releases:
        body["releases"] = releases
    if args.watch_live is not None:
        body["watch_live"] = args.watch_live
    if args.by_hand is not None:
        body["by_hand"] = args.by_hand
    data = await c.request("PUT", repo_gate_path(args.repo), body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已登记 {data['repo']}（{data['kind']}），放行人：{repo_gate_approvers(data)}")
        if data.get("by_hand"):
            print("合并后手工生效，不发发布卡")
        elif steps := repo_gate_releases(data):
            print(f"点同意后平台发布：{steps}")
        if data.get("watch_live"):
            print("上线后要做线上验收")
    return 0


async def repo_gates_remove(c: AdminClient, args: argparse.Namespace) -> int:
    await c.request("DELETE", repo_gate_path(args.repo))
    print(f"已删除 {gate.normalize(args.repo) or args.repo} 的登记")
    return 0


# ---- 个人助理（平台管理员） ----


def register_assistants(sub: Any) -> None:
    ops = group(sub, "assistants", "个人助理运行状况、停用与全局扩展（AI 委员会与平台管理员）")
    leaf(ops, "list", "列出所有个人助理（只有元数据，不含任何内容）", assistants_list)
    ref = "所有者的登录名或姓名，或助理 id（可只写开头几位）"
    p = leaf(ops, "deprovision", "停用某人的个人助理（不可撤销）", assistants_deprovision)
    p.add_argument("assistant", metavar="助理", help=ref)
    add_yes(p)
    ext = group(ops, "extensions", "查看个人身份 MCP，统一发布 Git 技能与账号池 MCP")
    leaf(ext, "list", "列出全局目录、当前版本与开放状态", extensions_list)
    p = leaf(ext, "prepare", "生成候选，替换同一项的旧候选", extensions_prepare)
    p.add_argument("--skill-id", type=UUID, required=True, help="Git 或账号池 MCP 技能 id")
    p.add_argument("--revision", type=int, required=True, help="list 中的目录版本")
    p.add_argument(
        "--tool",
        action="append",
        metavar="NAME:ACCESS",
        help=(
            "账号池 MCP 工具名:read（直接调用）或工具名:write（每次经 Tower 由所有者审批）。"
            "最多 32 项。上游声明会修改数据的工具只能发布为写。"
        ),
    )
    p.add_argument("--background", action="store_true", help="允许后台任务使用")
    p.add_argument("--env-group", action="append", help="Git 技能的可选环境组名，可重复")
    p.add_argument("--data-source", help="Git 技能的数据源名，省略时采用目录默认值")
    add_yes(p)
    p = leaf(ext, "archive", "下载本人生成的 Git 候选包并校验摘要", extensions_archive)
    p.add_argument("release_id", type=UUID, help="候选 id")
    p.add_argument("--digest", required=True, help="prepare 返回的 SHA-256")
    p.add_argument("-o", "--output", required=True, help="保存为新的 tar.gz 文件")
    p = leaf(ext, "publish", "全局发布本人核对过的候选，替换当前发布", extensions_publish)
    p.add_argument("release_id", type=UUID, help="候选 id")
    p.add_argument("--digest", required=True, help="核对过的完整 SHA-256")
    p.add_argument("--entrypoint", action="append", help="批准执行候选包中的 tools/*.py，可重复")
    p.add_argument(
        "--allow-shared",
        action="store_true",
        help="确认所有个人助理可通过这些入口使用共享环境组凭据",
    )
    add_yes(p)
    p = leaf(ext, "revoke", "全局撤回发布或删除候选", extensions_revoke)
    p.add_argument("release_id", type=UUID, help="发布或候选 id")
    add_yes(p)


def assistant_owner(row: dict[str, Any]) -> str:
    owner = row["owner"]
    return f"{owner['display_name']}（{owner['login_name']}）"


def assistant_watch(row: dict[str, Any]) -> str | None:
    watch = row.get("watch")
    if not watch:
        return None
    return f"{watch['state']}：{watch['last_error']}" if watch.get("last_error") else watch["state"]


async def assistants_list(c: AdminClient, args: argparse.Namespace) -> int:
    rows = (await c.get(ASSISTANTS))["items"]
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("id", lambda r: r["bot_id"][:8]),
            ("所有者", assistant_owner),
            ("状态", "state"),
            ("启用", "enabled"),
            ("在班", "on_shift"),
            (
                "节点",
                lambda r: (
                    r["node"] and f"{r['node']['name']}{'' if r['node']['online'] else '（离线）'}"
                ),
            ),
            ("盯消息", assistant_watch),
            (
                "今日轮次",
                lambda r: r["turns"] and f"{r['turns']['today']}/{r['turns']['budget']}",
            ),
            ("待交回", "inbox_pending"),
            ("子任务", "jobs_active"),
            ("冷启动", lambda r: r["cold_start"] and r["cold_start"]["state"]),
            (
                "进行中",
                lambda r: r["lifecycle"] and f"{r['lifecycle']['action']}·{r['lifecycle']['step']}",
            ),
            ("非本人访问", "last_non_owner_access_at"),
        ],
        empty="（没有个人助理）",
    )
    return 0


async def resolve_assistant(c: AdminClient, ref: str) -> dict[str, Any]:
    rows = (await c.get(ASSISTANTS))["items"]
    return one(
        [
            r
            for r in rows
            if r["bot_id"].startswith(ref)
            or ref in (r["owner"]["login_name"], r["owner"]["display_name"])
        ],
        ref,
        "个人助理",
        lambda r: f"{r['bot_id'][:8]}（{assistant_owner(r)}）",
    )


async def assistants_deprovision(c: AdminClient, args: argparse.Namespace) -> int:
    row = await resolve_assistant(c, args.assistant)
    require_yes(args, f"停用 {assistant_owner(row)} 的个人助理")
    data = await c.request(
        "POST", f"{ASSISTANTS}/{row['bot_id']}/deprovision", body={"confirm": True}
    )
    if args.json:
        output.dump(data)
    else:
        print(f"已开始停用 {assistant_owner(row)} 的个人助理（{data['state']}）")
    return 0


def extension_keys(config: dict[str, Any]) -> list[str]:
    bindings = config.get("bindings", {})
    return [
        f"{key} → {bindings[key]}" if key in bindings else key for key in config["user_env_vars"]
    ]


def release_config(config: dict[str, Any], *, preview: bool = False) -> None:
    output.fields(
        config,
        [
            ("所选环境组", "selected_env_groups"),
            ("共享环境组", "env_groups"),
            ("数据源", "data_source"),
            ("变量名 → 我的凭证绑定名", extension_keys),
            ("候选入口" if preview else "已批准的入口", "entrypoints"),
        ],
    )
    print(
        "仅限已升级的平台托管助理池节点。只在前台运行，每次需所有者在 Tower 审批。"
        "首次绑定请在本人私聊中让助理按绑定名发起保存表单，之后在「我的凭证」管理。外网访问遵循全局域名白名单。"
    )


async def extensions_list(c: AdminClient, args: argparse.Namespace) -> int:
    def release_status(row: dict[str, Any]) -> str | None:
        if row.get("kind") == "system":
            return "不可用" if row["problem"] else "自动开放"
        return str(row["release"]["id"]) if row["release"] else None

    rows = (await c.get(EXTENSIONS))["targets"]
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("类型", "kind"),
                ("名称", "name"),
                ("技能 id 或系统标识", lambda r: r["skill_id"] or r["system_key"]),
                ("版本", "revision"),
                ("发布 id 或状态", release_status),
                ("有效", lambda r: r["release"] and r["release"]["valid"]),
                ("后台", lambda r: r["release"] and r["release"]["background"]),
                ("问题", "problem"),
            ],
        )
        for row in rows:
            if config := row.get("config"):
                print(f"\n技能 {row['skill_id']} 的目录配置")
                output.fields(
                    config,
                    [
                        ("固定环境组", "env_groups"),
                        ("可选环境组", "selectable_env_groups"),
                        ("可选数据源", "data_sources"),
                        ("默认数据源", "default_data_source"),
                        ("变量名 → 我的凭证绑定名", extension_keys),
                        ("必填键名", "required_vars"),
                    ],
                )
            if row["release"] and (config := row["release"].get("config")):
                print(f"技能 {row['skill_id']} 的当前发布")
                release_config(config)
    return 0


async def extensions_prepare(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"为 {args.skill_id} 生成候选并替换旧候选")
    if (args.env_group or args.data_source) and (args.background or args.tool):
        raise CliError("配置 Git 技能时不能使用 --background 或 --tool")
    tools = []
    for item in args.tool or []:
        name, _, access = item.rpartition(":")
        if not name or access not in ("read", "write"):
            raise CliError("--tool 请指定工具名:read 或工具名:write")
        if len(name) > 128 or any(c.isspace() or unicodedata.category(c) == "Cc" for c in name):
            raise CliError("工具名最长 128 个字符，不能包含空白或控制字符")
        tools.append({"name": name, "access": access})
    data = await c.request(
        "POST",
        f"{EXTENSIONS}/prepare",
        body={
            "skill_id": str(args.skill_id),
            "revision": args.revision,
            "tools": tools,
            "background": args.background,
            **({"selected_env_groups": args.env_group} if args.env_group else {}),
            **({"data_source": args.data_source} if args.data_source else {}),
        },
    )
    if args.json:
        output.dump(data)
    else:
        output.fields(
            data,
            [
                ("候选 id", "id"),
                ("SHA-256", "digest"),
                ("后台", "background"),
                ("文件", lambda r: json.dumps(r["files"], ensure_ascii=False)),
            ],
        )
        if config := data.get("config"):
            release_config(config, preview=True)
            print("请核对候选包，发布时用 --entrypoint 批准至少一个 tools/*.py 脚本。")
            if config["env_groups"]:
                print("发布时还需用 --allow-shared 确认所有个人助理可使用上述共享环境组凭据。")
        if data["tools"]:
            print(
                "上游声明会修改数据的工具只能发布为写。未声明时由管理员核实。"
                "read 直接调用，write 需所有者逐次在 Tower 审批。"
            )
            output.table(
                data["tools"],
                [
                    ("工具", "name"),
                    ("管理员选择", "access"),
                    ("readOnlyHint", "readOnlyHint"),
                    ("destructiveHint", "destructiveHint"),
                    ("参数摘要", "schema_digest"),
                ],
            )
    return 0


async def extensions_archive(c: AdminClient, args: argparse.Namespace) -> int:
    resp = await c.http.get(f"{EXTENSIONS}/{args.release_id}/archive")
    if resp.status_code != 200:
        raise CliError(f"下载候选包失败（HTTP {resp.status_code}）")
    digest = hashlib.sha256(resp.content).hexdigest()
    if digest != args.digest:
        raise CliError("候选包摘要不匹配，未保存")
    try:
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(resp.content)
    except OSError as exc:
        raise CliError(f"无法保存候选包 {args.output}：{exc.strerror}") from None
    if args.json:
        output.dump({"id": args.release_id, "digest": digest, "output": args.output})
    else:
        print(f"已校验并保存到 {args.output}（SHA-256 {digest}）")
    return 0


async def extensions_publish(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"全局发布 {args.release_id} 并替换当前发布")
    if args.allow_shared and not args.entrypoint:
        raise CliError("--allow-shared 需配合 --entrypoint 指定已审核的脚本")
    body: dict[str, Any] = {"digest": args.digest}
    if args.entrypoint:
        body["entrypoints"] = args.entrypoint
        body["allow_shared"] = args.allow_shared
    data = await c.request("PUT", f"{EXTENSIONS}/{args.release_id}", body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已全局发布 {data['id']}（SHA-256 {data['digest']}）")
        if config := data.get("config"):
            release_config(config)
    return 0


async def extensions_revoke(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"撤回全局发布或删除候选 {args.release_id}")
    data = await c.request("DELETE", f"{EXTENSIONS}/{args.release_id}")
    if args.json:
        output.dump(data)
    else:
        print(f"已撤回 {args.release_id}")
    return 0


# ---- 首次上手引导 ----


def register_onboarding(sub: Any) -> None:
    ops = group(sub, "onboarding", "首次上手引导的进度与完成标记（平台管理员）")
    leaf(ops, "status", "查看引导进度：Runtime、AI 员工、首条消息三步是否完成", onboarding_status)
    leaf(ops, "complete", "标记引导已完成（重复执行不再记审计）", onboarding_complete)


async def onboarding_status(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(ONBOARDING)
    if args.json:
        output.dump(data)
        return 0
    steps = data["steps"]
    mark = {True: "已完成", False: "未完成"}
    output.fields(
        {
            "completed_at": data["completed_at"] or "未标记完成",
            "public_base_url": data["public_base_url"],
            "runtime": mark[steps["runtime"]["done"]],
            "bot": mark[steps["bot"]["done"]],
            "first_message": mark[steps["first_message"]["done"]],
        },
        [
            ("完成时间", "completed_at"),
            ("访问地址", "public_base_url"),
            ("Runtime", "runtime"),
            ("AI 员工", "bot"),
            ("首条消息", "first_message"),
        ],
    )
    return 0


async def onboarding_complete(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", f"{ONBOARDING}/complete")
    if args.json:
        output.dump(data)
    else:
        print(f"已标记引导完成：{data['completed_at']}")
    return 0
