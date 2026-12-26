"""个人凭证的直接投递：用户在安全表单里填的密钥不进环境变量，由平台以本人身份直接提交给
业务系统里声明了 `x-agent.secret_fields` 的那个操作。

两处用到同一套判定：发起索取时（值还没有，用占位值校验其余参数），投递任务执行时（填进真实值
再调用）。都按当前的授权重新判断：系统已授权给这位 AI 员工且由平台代理、本人有这个操作的权限码、
写操作要求员工的授权允许写入、发起那一轮的限制（业务系统任务允许的写、个人助理无人在场）照旧；
`destructive`、`financial` 不走这条路。其余参数里不能出现任何声明为密钥的字段名，免得 agent 把
自己定的值塞进另一个密钥字段。用户填表提交就是确认了表单上写明的这一次调用：发起时记下操作
定义的摘要与服务器地址，投递时不一致就不发。值只在投递任务里过一次手，响应里出现的值（原文、
JSON 转义、URL 编码、Base64）在解析与截断之前就被替换掉。
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, quote_plus

from coreman.core.db.models import BusinessSystem
from coreman.core.personal_credentials.policy import DeliverSpec
from coreman.core.systems_catalog import confirm, proxy
from coreman.core.systems_catalog.context import Context

# 发起索取时校验其余参数用的占位值：密钥字段自己的格式问题留到真实值投递时再报。
PLACEHOLDER = "credential-placeholder"
# 投递记录在 SystemCall.outcome 上的前缀，与确认卡的 `confirmed_` 同理。
PREFIX = "delivered_"
# 删了恢复不了的、动钱的操作不靠一张表单确认。
REFUSED_RISKS = ("destructive", "financial")
# 直接投递的值至少这么长：太短的值在响应里替换不可靠（会误伤，也可能漏）。
MIN_VALUE = 6
BRIEF_MAX = 1500
ERROR_TEXT_MAX = 200
PARAMS_MAX = 300
REDACTED = "[REDACTED]"
# 投递时发现与发起时记下的不一致：不发。
CHANGED = "operation_changed"


@dataclass(frozen=True)
class Target:
    system: BusinessSystem
    loaded: Any
    op: dict[str, Any]

    @property
    def server(self) -> str:
        return str(self.loaded.compiled.get("server") or self.system.base_url or "")


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


def _call(spec: DeliverSpec, value: str) -> proxy.Call:
    return proxy.Call.model_validate(
        {
            "system": spec.system,
            "operation_id": spec.operation_id,
            "path_params": spec.path_params,
            "query": spec.query,
            "body": {**(spec.body or {}), spec.field: value},
        }
    )


def _smuggled(spec: DeliverSpec, secret_fields: list[str]) -> list[str]:
    """其余参数里出现的密钥字段名：只有用户在表单里填的那一个能进密钥字段。"""
    names = set(secret_fields)
    found = [f"body.{k}" for k in (spec.body or {}) if k in names]
    found += [f"query.{k}" for k in (spec.query or {}) if k in names]
    found += [f"path_params.{k}" for k in (spec.path_params or {}) if k in names]
    return found


async def target(ctx: Context, spec: DeliverSpec) -> Target | dict[str, Any]:
    """这次投递要调用的操作；不允许时返回错误（与 systems_call 的错误同形，带 message）。"""
    found = await proxy.operation(ctx, spec.system, spec.operation_id, secret_ok=True)
    if isinstance(found, dict):
        return found
    system, loaded, op = found
    fields = list(op.get("secret_fields") or [])
    if spec.field not in fields:
        return _error(
            "not_secret_field",
            f"这个操作没有把 {spec.field} 声明为接收密钥的字段"
            + (f"（声明的是：{'、'.join(fields)}）" if fields else "（它不接收密钥）")
            + "。只有 x-agent.secret_fields 里的字段能直接投递。",
        )
    smuggled = _smuggled(spec, fields)
    if smuggled:
        return _error(
            "secret_field_in_arguments",
            f"{'、'.join(smuggled)} 是接收密钥的字段，只能由用户在表单里填写，不能写在参数里。"
            "一次投递只收一个密钥字段。",
        )
    body = op["validate"].get("body") or {}
    if not body.get("json") or body.get("multipart") or body.get("raw"):
        return _error("unsupported", "直接投递只支持 JSON 请求体的操作。")
    if op["risk"] in REFUSED_RISKS:
        return _error(
            "risk_not_allowed",
            "删除后无法恢复的操作（destructive）和涉及资金的操作（financial）不能直接投递。",
        )
    if proxy.caller_refused(ctx, system.key, spec.operation_id, op):
        return _error(proxy.CALLER_REFUSED, proxy.DENIALS[proxy.CALLER_REFUSED])
    denied = proxy.policy_error(ctx, system, op)
    if denied is not None:
        return _error(denied, proxy.DENIALS.get(denied, "当前不允许调用这个操作。"))
    return Target(system, loaded, op)


def argument_problems(found: Target, spec: DeliverSpec) -> list[str]:
    """除密钥字段之外的参数是否符合操作定义（发起索取时用，密钥用占位值代替）。"""
    defs = proxy.defs_of(found.loaded)
    args = _call(spec, PLACEHOLDER)
    _, _, _, problems = proxy.build_request(found.op, defs, args)
    _, header_problems = proxy.build_headers(found.op, defs, args)
    mine = f"body.{spec.field}"
    return [
        p
        for p in problems + header_problems
        if not (p.startswith(mine + ":") or p.startswith(mine + ".") or p.startswith(mine + "["))
    ]


def stored(
    spec: DeliverSpec,
    found: Target,
    *,
    caller_writes: frozenset[str] | None = None,
    owner_absent: bool = False,
) -> dict[str, Any]:
    """存进请求行的投递目标：参数原样，加上给人看的系统名和操作说明、用户确认时的操作定义
    摘要与服务器地址，以及发起那一轮的限制（投递时照旧适用）。"""
    return {
        **spec.model_dump(exclude_none=True),
        "system_name": found.system.name or found.system.key,
        "summary": found.op.get("summary") or spec.operation_id,
        "op_digest": confirm.op_digest(found.op, proxy.defs_of(found.loaded)),
        "server": found.server,
        "caller_writes": sorted(caller_writes) if caller_writes is not None else None,
        "owner_absent": owner_absent,
    }


def limits(row_deliver: dict[str, Any]) -> tuple[frozenset[str] | None, bool]:
    """发起那一轮的限制：(业务系统任务允许的写, 个人助理无人在场)。"""
    writes = row_deliver.get("caller_writes")
    return (
        frozenset(str(w) for w in writes) if isinstance(writes, list) else None,
        bool(row_deliver.get("owner_absent")),
    )


def forms(value: str) -> tuple[str, ...]:
    """值在响应里可能出现的写法：原文、JSON 转义、URL 编码、Base64（标准与 URL 安全，带不带
    填充）。"""
    raw = value.encode()
    out = {
        value,
        json.dumps(value, ensure_ascii=False)[1:-1],
        json.dumps(value)[1:-1],
        quote(value, safe=""),
        quote_plus(value),
    }
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(raw).decode()
        out |= {text, text.rstrip("=")}
    return tuple(sorted((f for f in out if f), key=len, reverse=True))


async def check(ctx: Context, row_deliver: dict[str, Any]) -> Target | dict[str, Any]:
    """按当前授权再核对一遍目标，并要求操作定义与地址和用户看到的相同；不行返回不发的原因。"""
    found = await target(ctx, spec_of(row_deliver))
    if isinstance(found, dict):
        return found
    if confirm.op_digest(found.op, proxy.defs_of(found.loaded)) != row_deliver.get(
        "op_digest"
    ) or found.server != row_deliver.get("server"):
        return _error(CHANGED, "业务系统的操作定义或地址在你确认之后变了，没有提交。请重新发起。")
    return found


async def run(ctx: Context, row_deliver: dict[str, Any], value: str) -> dict[str, Any]:
    """以本人身份把值提交给业务系统；返回 proxy.send 的结果或不发的原因（`maybe_sent` 为假）。

    `proxy.send` 之前出的错都说明请求没有发出；`send` 里抛出的异常交给调用方按「可能已发出」处理。
    """
    spec = spec_of(row_deliver)
    try:
        found = await check(ctx, row_deliver)
        if isinstance(found, dict):
            return found
        prepared = await proxy.build(ctx, found.system, found.loaded, found.op, _call(spec, value))
    except Exception as exc:  # noqa: BLE001 还没发请求：平台自己出错，明确告诉用户没提交
        return _error(
            "platform_error",
            f"平台准备请求时出错（{type(exc).__name__}），没有提交。",
            maybe_sent=False,
        )
    if isinstance(prepared, dict):
        return prepared
    return await proxy.send(ctx, prepared, prefix=PREFIX, redact=forms(value))


def redact(text: str, value: str) -> str:
    for form in forms(value):
        text = text.replace(form, REDACTED)
    return text


def _clip(value: Any, value_secret: str) -> str | None:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    text = redact(str(value), value_secret)
    return text[:ERROR_TEXT_MAX] + ("…" if len(text) > ERROR_TEXT_MAX else "")


def outcome(result: dict[str, Any], value: str) -> dict[str, Any]:
    """投递结果里留下来的部分，值已替换掉（先替换再截断）。

    成功时保留截断后的响应；没有成功时只留状态码、平台的错误码与说明，以及业务系统返回的
    错误码和错误信息（各自替换、截断），不留其余响应内容。
    """
    status = result.get("status")
    ok = bool(result.get("ok"))
    if ok:
        data = {
            k: v
            for k, v in result.items()
            if k not in ("system", "operation_id", "content_trust", "next")
        }
    else:
        data = {"status": status, "ok": False}
        for key in ("error", "message", "maybe_sent"):
            if result.get(key) not in (None, ""):
                data[key] = result[key]
        body = result.get("data")
        if isinstance(body, dict):
            for key in ("code", "error", "message", "msg"):
                clipped = _clip(body.get(key), value)
                if clipped is not None:
                    data[f"system_{key}"] = clipped
    brief = redact(json.dumps(data, ensure_ascii=False, default=str), value)
    if len(brief) > BRIEF_MAX:
        brief = brief[:BRIEF_MAX] + "…"
    return {
        "status": status if isinstance(status, int) else None,
        "ok": ok,
        "error": str(result["error"]) if result.get("error") else None,
        "maybe_sent": bool(result.get("maybe_sent")),
        "brief": brief,
    }


def label(row_deliver: dict[str, Any]) -> str:
    """给人看的目标：「系统名」的「操作说明」。"""
    system = str(row_deliver.get("system_name") or row_deliver.get("system") or "")
    summary = str(row_deliver.get("summary") or row_deliver.get("operation_id") or "")
    return f"「{system}」的「{summary}」"


def params_text(row_deliver: dict[str, Any]) -> str:
    """agent 定的其余参数，一行纯文本给用户核对（值从这里只出不进，表单上的密钥不在其中）。"""
    parts: list[str] = []
    for where, name in (("path_params", "路径"), ("query", "查询"), ("body", "请求体")):
        given = row_deliver.get(where)
        if isinstance(given, dict) and given:
            shown = "，".join(
                f"{k}={json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}"
                for k, v in given.items()
            )
            parts.append(f"{name}：{shown}")
    text = "；".join(parts) or "无"
    text = " ".join(text.split())
    if len(text) > PARAMS_MAX:
        text = text[:PARAMS_MAX] + "…"
    return f"操作 {row_deliver.get('system')}.{row_deliver.get('operation_id')}，其余参数：{text}"


def spec_of(row_deliver: dict[str, Any]) -> DeliverSpec:
    return DeliverSpec.model_validate(
        {k: row_deliver.get(k) for k in DeliverSpec.model_fields if row_deliver.get(k) is not None}
    )


def same_target(row_deliver: dict[str, Any] | None, spec: DeliverSpec | None) -> bool:
    """查重用：两次索取投递到同一个操作、参数也相同。"""
    if row_deliver is None or spec is None:
        return row_deliver is None and spec is None
    return spec_of(row_deliver) == spec
