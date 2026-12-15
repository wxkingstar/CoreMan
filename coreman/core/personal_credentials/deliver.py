"""个人凭证的直接投递：用户在安全表单里填的密钥不进环境变量，由平台以本人身份直接提交给
业务系统里声明了 `x-agent.secret_fields` 的那个操作。

两处用到同一套判定：发起索取时（值还没有，用占位值校验其余参数），投递任务执行时（填进真实值
再调用）。都按当前的授权重新判断：系统已授权给这位 AI 员工且由平台代理、本人有这个操作的权限码、
写操作要求员工的授权允许写入；`destructive`、`financial` 不走这条路。用户填表提交就是确认了这一次
写入，不再发确认卡。值只在投递任务里过一次手，响应里出现的值在交给模型前被替换掉。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.system_access import SubjectUnavailable, granted_systems, token_subject
from coreman.core.db.models import Bot, BotSystemGrant, BusinessSystem, User
from coreman.core.personal_credentials.policy import DeliverSpec
from coreman.core.systems_catalog import proxy
from coreman.core.systems_catalog import service as catalog
from coreman.core.systems_catalog.context import Context

# 发起索取时校验其余参数用的占位值：密钥字段自己的格式问题留到真实值投递时再报。
PLACEHOLDER = "credential-placeholder"
# 投递记录在 SystemCall.outcome 上的前缀，与确认卡的 `confirmed_` 同理。
PREFIX = "delivered_"
# 删了恢复不了的、动钱的操作不靠一张表单确认。
REFUSED_RISKS = ("destructive", "financial")
BRIEF_MAX = 1500
REDACTED = "[REDACTED]"


@dataclass(frozen=True)
class Target:
    system: BusinessSystem
    loaded: Any
    op: dict[str, Any]


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


async def member_context(
    session: AsyncSession,
    issuance: catalog.Issuance,
    *,
    bot: Bot,
    user: User,
    task_id: int,
) -> Context | None:
    """本人在这位 AI 员工下的代理上下文，按当前的授权重建；本人在业务系统里没有身份时为 None。"""
    try:
        subject = await token_subject(session, user)
    except SubjectUnavailable:
        return None
    writable = await session.scalars(
        select(BotSystemGrant.system_key).where(
            BotSystemGrant.bot_id == bot.id, BotSystemGrant.allow_write
        )
    )
    return Context(
        session=session,
        issuance=issuance,
        operator=catalog.Operator(user=user, subject=subject, task_id=task_id, bot_id=bot.id),
        systems=await granted_systems(session, bot.id),
        writable=frozenset(writable),
        token_ttl=bot.sse_timeout_seconds,
    )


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
    body = op["validate"].get("body") or {}
    if not body.get("json") or body.get("multipart") or body.get("raw"):
        return _error("unsupported", "直接投递只支持 JSON 请求体的操作。")
    if op["risk"] in REFUSED_RISKS:
        return _error(
            "risk_not_allowed",
            "删除后无法恢复的操作（destructive）和涉及资金的操作（financial）不能直接投递。",
        )
    denied = proxy.policy_error(ctx, system, op)
    if denied is not None:
        return _error(denied, proxy.DENIALS.get(denied, "当前不允许调用这个操作。"))
    return Target(system, loaded, op)


def argument_problems(found: Target, spec: DeliverSpec) -> list[str]:
    """除密钥字段之外的参数是否符合操作定义（发起索取时用，密钥用占位值代替）。"""
    defs = found.loaded.compiled.get("defs") or {}
    args = _call(spec, PLACEHOLDER)
    _, _, _, problems = proxy.build_request(found.op, defs, args)
    _, header_problems = proxy.build_headers(found.op, defs, args)
    mine = f"body.{spec.field}"
    return [
        p
        for p in problems + header_problems
        if not (p.startswith(mine + ":") or p.startswith(mine + ".") or p.startswith(mine + "["))
    ]


async def run(ctx: Context, spec: DeliverSpec, value: str) -> dict[str, Any]:
    """以本人身份把值提交给业务系统；返回 proxy.send 的结果或不允许的原因（都可能含值，交给
    `outcome` 脱敏后再用）。"""
    found = await target(ctx, spec)
    if isinstance(found, dict):
        return found
    prepared = await proxy.build(ctx, found.system, found.loaded, found.op, _call(spec, value))
    if isinstance(prepared, dict):
        return prepared
    return await proxy.send(ctx, prepared, prefix=PREFIX)


def redact(text: str, value: str) -> str:
    if not value:
        return text
    # JSON 序列化后的写法（转义了引号、反斜杠等）也要替换掉。
    escaped = json.dumps(value, ensure_ascii=False)[1:-1]
    for form in {value, escaped}:
        text = text.replace(form, REDACTED)
    return text


def outcome(result: dict[str, Any], value: str) -> dict[str, Any]:
    """投递结果里留下来的部分：状态码、成败与截断后的响应，值已替换掉。"""
    data = {
        k: v
        for k, v in result.items()
        if k not in ("system", "operation_id", "content_trust", "next")
    }
    brief = redact(json.dumps(data, ensure_ascii=False, default=str), value)
    if len(brief) > BRIEF_MAX:
        brief = brief[:BRIEF_MAX] + "…"
    status = result.get("status")
    return {
        "status": status if isinstance(status, int) else None,
        "ok": bool(result.get("ok")),
        "error": str(result["error"]) if result.get("error") else None,
        "maybe_sent": bool(result.get("maybe_sent")),
        "brief": brief,
    }


def label(stored: dict[str, Any]) -> str:
    """给人看的目标：「系统名」的「操作说明」。"""
    system = str(stored.get("system_name") or stored.get("system") or "")
    summary = str(stored.get("summary") or stored.get("operation_id") or "")
    return f"「{system}」的「{summary}」"


def spec_of(stored: dict[str, Any]) -> DeliverSpec:
    return DeliverSpec.model_validate(
        {k: stored.get(k) for k in DeliverSpec.model_fields if stored.get(k) is not None}
    )


def stored(spec: DeliverSpec, system: BusinessSystem, op: dict[str, Any]) -> dict[str, Any]:
    """存进请求行的投递目标：参数原样，加上给人看的系统名和操作说明。"""
    return {
        **spec.model_dump(exclude_none=True),
        "system_name": system.name or system.key,
        "summary": op.get("summary") or spec.operation_id,
    }


def same_target(row_deliver: dict[str, Any] | None, spec: DeliverSpec | None) -> bool:
    """查重用：两次索取投递到同一个操作、参数也相同。"""
    if row_deliver is None or spec is None:
        return row_deliver is None and spec is None
    return spec_of(row_deliver) == spec
