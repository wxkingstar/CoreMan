"""批准卡上列明的业务系统写操作：人点了同意，照原样提交就直接执行，不再发第二张确认卡。

以前人在任务里点了「同意，交给 AI 做」，AI 真去写业务系统时还要他对同一件事再点一次确认卡。现在
请批准的方案（request_approval、派给人的 proposal）可以带一份清单（`writes`：哪个系统、哪个操作、
完整参数），卡上逐条列给他看（`plan`）。点了同意之后，这一轮以他的身份提交的写操作和清单里某一条
完全一样，就直接执行（`take`、`noted`）：

- 比的是规范化后的请求（网址、正文、请求头），操作的定义也要和批准时一样（`confirm.op_digest`）；
- 24 小时内有效，每条只能用一次，先记成用掉再发出去，失败了也算用过；
- 换了人、批准被推翻、事情已经交付、暂停或取消了、又在请他批准别的，都照旧发确认卡；
- 动钱的、收密码的、带文件的、整批的、合并或发布代码的不收；参数在卡上显示不全的也不收：
  他同意的必须是看得到的。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotSystemGrant, Task, WorkTask, WorkTaskEvent
from coreman.core.systems_catalog import card_view, confirm, proxy, service, work_writes
from coreman.core.systems_catalog.context import Context
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import approval

EVENT = "approved_write"
# 事件里记着哪几条已经用掉：{序号: 哪一轮用的}。
USED = "writes_used"
LIFETIME = timedelta(hours=24)
# 一个参数、整份清单在卡上最多多长：再长人看不全，单独走确认卡。
VALUE_MAX = 300
TEXT_MAX = 4000
PREFIX = "work_approved_"
NOTE = (
    "这是批准卡上列明的写操作，照批准直接执行了，不用再请人确认。这一条批准已经用掉："
    "没有成功、要重做的会另发确认卡，结果未知的先用读操作核对，不要直接重做。"
)
_ENVIRONMENTS = {"test": "（测试环境）", "sand": "（仿真环境，操作线上数据）"}
_SHIPS = re.compile(
    r"deploy|roll[-_]?(?:out|back)|merge[-_]?(?:pr|pull|request|branch)|pulls?/[^/]+/merge"
    r"|repos?(?:/[^/]+)+/(?:merges?|releases?|dispatches)\b",
    re.I,
)


def ships(op: dict[str, Any], operation_id: str, title: str) -> bool:
    """这个操作是不是合并代码、发布代码：那两步只认合并卡、发布卡。"""
    texts = (str(op.get("summary") or ""), title)
    return bool(_SHIPS.search(op["path"]) or _SHIPS.search(operation_id)) or any(
        approval.ships_code(text) for text in texts
    )


def _digest(system: str, operation_id: str, url: str, body: Any, headers: dict[str, str]) -> str:
    sent = {name.lower(): value for name, value in headers.items()}
    basis = [system, operation_id, url, body, sent]
    return hashlib.sha256(
        json.dumps(basis, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def _shown(name: str, value: Any, label: str) -> str:
    text = card_view.show(value, VALUE_MAX + 1)
    if len(text) > VALUE_MAX:
        raise approval.Invalid(
            f"{label}的 {name} 太长（超过 {VALUE_MAX} 字），卡上看不全：不放进 writes，"
            "做的时候照常走确认卡"
        )
    return f"   {name}：{text}"


def _lines(item: dict[str, Any], op: dict[str, Any], label: str) -> list[str]:
    """卡上的几行：在哪个系统做什么、对象，和这个请求设的每一个值。"""
    head = f"{item['system_name']} · {confirm.title(item)}：{item['title']}"
    lines = [head + confirm.WARNINGS.get(item["risk"], "")]
    if target := confirm.target({**item, "note": {"target": item["target"]}}):
        lines.append(f"   对象：{target}")
    for name, value in (item.get("path_params") or {}).items():
        whole = _shown(name, value, label)
        # 「对象」那行里太长的会省掉中间一截：另起一行写全。
        if len(card_view.show(value, VALUE_MAX)) > confirm.SHOW_MAX:
            lines.append(whole)
    values = card_view.fields(item)
    names = card_view.labels(op, {path for path, _ in values})
    lines += [_shown(card_view.name(path, names), value, label) for path, value in values]
    lines += [_shown(name, value, label) for name, value in (item.get("headers") or {}).items()]
    return lines


async def _item(session: AsyncSession, bot: Bot, raw: Any, label: str) -> dict[str, Any]:
    from coreman.core.auth.system_access import runtime_systems

    if not isinstance(raw, dict):
        raise approval.Invalid(f"{label}要是对象")
    if "batch" in raw:
        raise approval.Invalid(f"{label}：batch 整批提交的不收，做的时候照常走确认卡")
    title = " ".join(str(raw.get("title") or "").split())
    target = " ".join(str(raw.get("target") or "").split())
    if not title or len(title) > 60 or len(target) > 80:
        raise approval.Invalid(f"{label}的 title（这一步做什么，1～60 字）必填，target 最多 80 字")
    try:
        args = proxy.Call(**{k: v for k, v in raw.items() if k not in ("title", "target")})
    except ValidationError as exc:
        where = "、".join(".".join(map(str, e["loc"])) or "参数" for e in exc.errors()[:5])
        raise approval.Invalid(f"{label}的参数不对：{where}") from None
    systems = {system.key: system for system in await runtime_systems(session, bot)}
    system = systems.get(args.system)
    if system is None:
        raise approval.Invalid(f"{label}：{bot.name}没有业务系统 {args.system} 的访问权限")
    if system.token_delivery != "proxy":
        raise approval.Invalid(f"{label}：{system.name}不经平台代理调用，不用写进 writes")
    grant = await session.get(BotSystemGrant, (bot.id, system.key))
    if grant is None or not grant.allow_write:
        raise approval.Invalid(f"{label}：{proxy.DENIALS['write_not_allowed']}")
    loaded = await service.load(session, system.key)
    op = (loaded.compiled["operations"] if loaded is not None else {}).get(args.operation_id)
    if loaded is None or op is None or "validate" not in op:
        raise approval.Invalid(
            f"{label}：{system.name}的操作目录里没有 {args.operation_id}，先用 systems_search 查"
        )
    if op["risk"] not in proxy.CONFIRMED_RISKS:
        raise approval.Invalid(f"{label}：{args.operation_id} 是只读操作，不用请人批准，直接查")
    if op["risk"] in proxy.SINGLE_RISKS:
        raise approval.Invalid(
            f"{label}：涉及资金的操作每次都要在确认卡上单独确认，不能写进 writes"
        )
    if op.get("secret_fields") or proxy.takes_files(op):
        raise approval.Invalid(f"{label}：接收密码或文件的操作不能写进 writes，做的时候照常走流程")
    if ships(op, args.operation_id, title):
        raise approval.Invalid(
            f"{label}：合并代码、发布代码只认合并卡、发布卡，不能写进 writes（用 ask_human 发卡，"
            "子任务交回上级）"
        )
    url, headers, problems = proxy.request_of(system, loaded, op, args)
    if problems or url is None:
        raise approval.Invalid(f"{label}的参数不符合操作的定义：{'；'.join(problems[:5])}")
    item = {
        "system": system.key,
        "system_name": system.name + _ENVIRONMENTS.get(system.environment, ""),
        "operation_id": args.operation_id,
        "summary": op.get("summary") or "",
        "risk": op["risk"],
        "title": title,
        "target": target,
        "path_params": args.path_params,
        "query": args.query,
        "headers": headers or None,
        "body": args.body,
        "digest": _digest(system.key, args.operation_id, str(url), args.body, headers),
        "op_digest": confirm.op_digest(op, proxy.defs_of(loaded)),
    }
    return {**item, "lines": _lines(item, op, label)}


async def plan(session: AsyncSession, bot: Bot, raw: Any) -> list[dict[str, Any]]:
    """核对方案里的 writes，返回存进批准卡的清单；不合规的抛 `approval.Invalid`。`bot` 去执行。"""
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > approval.WRITES_MAX:
        raise approval.Invalid(f"writes 是列表，最多 {approval.WRITES_MAX} 条")
    items: list[dict[str, Any]] = []
    for n, one in enumerate(raw, start=1):
        item = await _item(session, bot, one, f"writes 第 {n} 条")
        if any(item["digest"] == other["digest"] for other in items):
            raise approval.Invalid(f"writes 第 {n} 条和前面的重复：同一个请求只写一次")
        items.append(item)
    if sum(len(line) for item in items for line in item["lines"]) > TEXT_MAX:
        raise approval.Invalid("writes 合起来太长，卡上看不全：分几次请批准，或照常走确认卡")
    return items


async def _find(
    session: AsyncSession, row: WorkTask, user_id: uuid.UUID, digest: str, op_digest: str
) -> tuple[WorkTaskEvent, int, dict[str, Any]] | None:
    for event in await approval.valid(session, row, user_id):
        if utcnow() - event.created_at > LIFETIME:
            continue
        for n, item in left(event):
            if (item["digest"], item["op_digest"]) == (digest, op_digest):
                return event, n, item
    return None


async def take(ctx: Context, p: proxy.Prepared) -> tuple[WorkTaskEvent, dict[str, Any]] | None:
    """这个写操作批准过、还没用：记成用掉，返回那次批准和清单里的那一条；没有就是 None。"""
    from coreman.core.work_tasks.service import holds

    if not ctx.in_work or p.op["risk"] in proxy.SINGLE_RISKS or p.files:
        return None
    session, member = ctx.session, ctx.member
    task = await session.get(Task, member.task_id)
    row_id = (task.payload or {}).get("work_task_id") if task is not None else None
    row = await session.get(WorkTask, int(row_id)) if row_id else None
    if row is None or row.assignee_bot_id != member.bot_id:
        return None
    wanted = (
        _digest(p.system.key, p.operation_id, str(p.url), p.body, p.headers),
        confirm.op_digest(p.op, p.defs),
    )
    if await _find(session, row, member.user.id, *wanted) is None:
        return None
    # 锁住再认一次：同一轮几个调用同时来只有一个拿得到，批准也可能刚被推翻。先提交再发请求。
    await session.refresh(row, with_for_update=True)
    # 人刚点了暂停或取消、这一轮还没停下来的，也不再发。
    held = holds(row) or await work_writes.stopped(session, row)
    found = None if held else await _find(session, row, member.user.id, *wanted)
    if found is None:
        await session.commit()
        return None
    event, n, item = found
    detail = event.agent_detail
    event.agent_detail = {
        **detail,
        USED: {**(detail.get(USED) or {}), str(n): member.task_id},
    }
    await session.commit()
    return event, item


def left(event: WorkTaskEvent) -> list[tuple[int, dict[str, Any]]]:
    """这次批准的清单里还没用掉的，带序号（从 0 起）。"""
    detail = event.agent_detail or {}
    used = detail.get(USED) or {}
    writes = (detail.get("proposal") or {}).get("writes") or []
    return [(n, item) for n, item in enumerate(writes) if str(n) not in used]


async def noted(
    session: AsyncSession,
    task_id: int,
    event: WorkTaskEvent,
    item: dict[str, Any],
    p: proxy.Prepared,
    result: dict[str, Any],
) -> None:
    """记进任务经过：做了什么、结果，和是照哪张卡的批准。"""
    from coreman.core.work_tasks.service import add_event, clip

    row = await session.get(WorkTask, event.work_task_id)
    assert row is not None
    done = work_writes.entry(
        title=item["title"],
        target=item["target"],
        method=p.op["method"],
        url=p.url,
        result=result,
    )
    outcome = work_writes.OUTCOMES.get(done["outcome"], "")
    add_event(
        session,
        row,
        kind=EVENT,
        actor_type="bot",
        actor_id=str((event.agent_detail or {})["bot_id"]),
        human_text=clip(
            f"照「{event.human_text}」的批准，在「{item['system_name']}」{item['title']}"
            + (f"：{outcome}" if outcome else "")
        ),
        detail={
            "approved": event.id,
            "ask_id": (event.agent_detail or {}).get("ask_id"),
            "system": item["system"],
            "operation_id": item["operation_id"],
            "text": work_writes.line_of(done),
        },
        chat_task_id=task_id,
    )


def left_note(events: list[WorkTaskEvent]) -> str:
    """本轮块里：还能照批准直接做的写操作，参数照抄就行。"""
    rows: list[str] = []
    for event in events:
        until = event.created_at + LIFETIME
        if until <= utcnow():
            continue
        for _, item in left(event):
            keys = ("system", "operation_id", "path_params", "query", "headers", "body")
            args = {key: item[key] for key in keys if item.get(key) is not None}
            rows.append(
                f"- {item['title']}（{until:%m-%d %H:%M} UTC 前）："
                + json.dumps(args, ensure_ascii=False, sort_keys=True)
            )
    if not rows:
        return ""
    return (
        "卡上列明的业务系统写操作，照下面的参数原样用 systems_call 逐个提交就直接执行、不再发"
        "确认卡，每条只能用一次；参数有任何不同、整批提交、或过了时间都照常发确认卡：\n"
        + "\n".join(rows)
    )
