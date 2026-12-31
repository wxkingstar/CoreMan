"""AI 员工问人的问题，哪些其实不用问：推荐采纳率、先定了又被改的比例、多久答复。只读。

只从任务经过里的「提问」「答复」两种记录统计，按 AI 员工和问题类型分；不按答复的人分，也不带问题
原文。合并、发布、动钱、动正式环境的单独一张表：采纳率再高也不说明可以不问。口径和看数时要留意的
写在 `NOTES`，跟着报告一起给出。
"""

from __future__ import annotations

import re
import statistics
import uuid
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, WorkTaskEvent

# 请人批准（request_approval）的答复：只有第一种是同意。
APPROVALS = ("approved", "approve_decline", "approve_other", "approve_self")
# 写着这些词的问题归到单独那张表：宁可多归，不能把动钱、动正式环境的算进「可以少问」。
SENSITIVE = re.compile(
    r"合并|发布|上线|投产|正式环境|生产环境|线上|付款|退款|打款|转账|收款|花钱|费用|价格|报价|预算"
    r"|\b(?:merge|release|deploy|prod(?:uction)?|refund|payment|price)\b",
    re.I,
)
NOTES = (
    "采纳率偏高：几条一起问的，任务页和卡片上预先选中了推荐项，点一下提交就算采纳，不等于他认真"
    "比较过。",
    "先定了没人改，也可能是没人看：「回应过」是点开提交过的条数，没回应的不能当成同意。"
    "在群里打字改的、之后另提的，这里看不到，被改的比例偏低。",
    "答复耗时从发出问题算到提交，含夜里和周末；还没答的不算在内，另列条数。",
    "「别处答了」是在群里回话、发文件，AI 员工按那个记为完成的：不算在「已答」里，也没有采纳率。",
    "单独列出的那张表（合并、发布、动钱、动正式环境）不因为采纳率、同意率高就改成不问。",
    "请人批准的（approval）只统计答了的；没写推荐项的问题不算采纳率。",
    "条数少的行不要下结论。这份报告只用来挑哪些问题值得逐条看，不自动改变任何提问规则。",
)

# 问题类型。带推荐的才算得出采纳率。
CHOICE, SETTLED = "choice", "settled"


@dataclass
class _Line:
    """一位 AI 员工的一类问题。"""

    asked: int = 0
    answered: int = 0
    # 没在卡上答、在群里回话或发了文件，AI 员工按那个记为完成的。
    elsewhere: int = 0
    # 写了推荐项而且有人答了的；照推荐选了的；照推荐选了、另写了备注的。
    recommended: int = 0
    adopted: int = 0
    noted: int = 0
    # 先定了的：有人点开提交过的、改了或写了备注的。
    responded: int = 0
    changed: int = 0
    # 合并、发布、验收、讨论结论、批准：点了同意（通过）的。
    agreed: int = 0
    # 一张卡算一次，几条一起问的不重复计。
    seconds: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class _One:
    """一条问题和它的答复。"""

    kind: str
    sensitive: bool
    answered: bool
    recommended: bool = False
    adopted: bool = False
    noted: bool = False
    agreed: bool = False
    # 这张卡的第一条带答复耗时，其余的不带。
    seconds: float | None = None


def _recommended_option(options: list[dict[str, Any]]) -> str:
    """单个问题的推荐只写在选项文字里：恰好一个写着「推荐」才认。"""
    found = [
        str(o.get("key"))
        for o in options
        if re.search(r"(?<!不)推荐", label := str(o.get("label") or "")) and "不推荐" not in label
    ]
    return found[0] if len(found) == 1 else ""


def _asked(
    detail: dict[str, Any], reply: dict[str, Any] | None, took: float | None
) -> Iterator[_One]:
    """一张问题卡上的每一条。"""
    done = reply is not None
    reply = reply or {}
    for key in ("merge", "release"):
        if detail.get(key):
            agreed = str(reply.get("chosen") or "").endswith("_ok")
            yield _One(key, True, done, agreed=agreed, seconds=took)
            return
    if "acceptance" in detail:
        agreed = reply.get("chosen") == "accepted"
        yield _One("acceptance", False, done, agreed=agreed, seconds=took)
        return
    if "plan" in detail:
        # 讨论结论的确认卡（propose_plan）：选项固定是「同意」（PLAN_APPROVE），不用写理由。
        yield _One("plan", False, done, agreed=reply.get("chosen") == "o1", seconds=took)
        return
    items = detail.get("items") or []
    if not items:
        options = detail.get("options") or []
        best = _recommended_option(options)
        labels = " ".join(str(o.get("label") or "") for o in options)
        sensitive = _sensitive(detail, f"{detail.get('question') or ''} {labels}")
        yield _One(
            str(detail.get("must") or CHOICE),
            sensitive,
            done,
            recommended=bool(best) and done,
            adopted=bool(best) and reply.get("chosen") == best,
            noted=bool(reply.get("text")),
            seconds=took,
        )
        return
    # 逐条答复和问题同一个顺序；没有逐条结果的是点了「该问别人」这类，一条都没答。
    results = reply.get("items") or []
    done = len(results) == len(items)
    for n, item in enumerate(items):
        result = results[n] if done else {}
        advised = bool(item.get("recommended")) and done
        labels = " ".join(str(o.get("label") or "") for o in item.get("options") or [])
        yield _One(
            SETTLED if item.get("settled") else str(item.get("must") or CHOICE),
            _sensitive(item, f"{item.get('question') or ''} {labels}"),
            done,
            recommended=advised,
            adopted=advised and bool(result.get("recommended")),
            noted=bool(result.get("note")),
            # 只是发给他看的不用等他答，不算耗时。
            seconds=took if n == 0 and done and not detail.get("notice") else None,
        )


def _sensitive(asked: dict[str, Any], text: str) -> bool:
    return asked.get("must") == "risky" or SENSITIVE.search(text) is not None


def _add(line: _Line, one: _One) -> None:
    line.asked += 1
    line.answered += one.answered
    if one.seconds is not None:
        line.seconds.append(one.seconds)
    if one.kind == SETTLED:
        line.responded += one.answered
        line.changed += one.answered and (not one.adopted or one.noted)
        return
    line.recommended += one.recommended
    line.adopted += one.adopted
    line.noted += one.adopted and one.noted
    line.agreed += one.agreed


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _out(bot: str, kind: str, line: _Line) -> dict[str, Any]:
    settled = kind == SETTLED
    consent = kind in ("merge", "release", "acceptance", "plan", "approval")
    hours = sorted(s / 3600 for s in line.seconds)
    return {
        "bot": bot,
        "kind": kind,
        "asked": line.asked,
        "answered": line.answered,
        "elsewhere": None if settled else line.elsewhere,
        "recommended": line.recommended,
        "adopted": line.adopted,
        "adopted_with_note": line.noted,
        "adoption_rate": _rate(line.adopted, line.recommended),
        "responded": line.responded if settled else None,
        "changed": line.changed if settled else None,
        # 分母是全部先定了的：没人回应的也在里面。
        "changed_rate": _rate(line.changed, line.asked) if settled else None,
        "changed_rate_of_responded": _rate(line.changed, line.responded) if settled else None,
        "agreed_rate": _rate(line.agreed, line.answered) if consent else None,
        "median_hours": round(statistics.median(hours), 1) if hours else None,
        "p90_hours": round(hours[max(0, -(-len(hours) * 9 // 10) - 1)], 1) if hours else None,
    }


async def report(session: AsyncSession, now: datetime, days: int) -> dict[str, Any]:
    """最近 `days` 天里问的问题；答复不管是什么时候给的。"""
    since = now - timedelta(days=days)
    columns = (
        WorkTaskEvent.work_task_id,
        WorkTaskEvent.kind,
        WorkTaskEvent.actor_type,
        WorkTaskEvent.actor_id,
        WorkTaskEvent.agent_detail,
        WorkTaskEvent.created_at,
    )
    kinds = ("asked", "need_confirm", "answer", "done", *APPROVALS)
    events = (
        await session.execute(
            select(*columns)
            .where(WorkTaskEvent.kind.in_(kinds), WorkTaskEvent.created_at >= since)
            .order_by(WorkTaskEvent.work_task_id, WorkTaskEvent.id)
        )
    ).all()
    lines: dict[tuple[bool, str, str], _Line] = defaultdict(_Line)
    # 同一件任务上还没答的那个问题；又问了新的，前一个就算没答。
    waiting: tuple[int, Any] | None = None

    def close(reply: Any, elsewhere: bool = False) -> None:
        nonlocal waiting
        if waiting is None:
            return
        asked, waiting = waiting[1], None
        took = (reply.created_at - asked.created_at).total_seconds() if reply else None
        detail = asked.agent_detail or {}
        if asked.kind == "need_confirm":
            # 停下等补充的也是这种记录，没答时分不清是不是在请他批准：批准只算答了的。
            agreed = reply is not None and reply.kind == "approved"
            one = _One("approval", True, True, agreed=agreed, seconds=took)
            found: Iterable[_One] = [one] if reply else []
        else:
            found = _asked(detail, (reply.agent_detail or {}) if reply else None, took)
        for one in found:
            line = lines[(one.sensitive, str(asked.actor_id or ""), one.kind)]
            _add(line, one)
            line.elsewhere += elsewhere and one.kind != SETTLED

    for event in events:
        if waiting is not None and waiting[0] != event.work_task_id:
            close(None)
        if event.kind in ("asked", "need_confirm"):
            close(None)
            waiting = (event.work_task_id, event)
        elif event.kind == "done":
            # 只有 AI 员工按别处的答复记完成的算；没人答、平台先收掉的不算。
            if waiting is not None and waiting[1].kind == "asked" and event.actor_type == "bot":
                close(None, elsewhere=True)
        elif waiting is not None:
            wanted = "answer" if waiting[1].kind == "asked" else APPROVALS
            if event.kind in wanted:
                close(event)
    close(None)

    names = await _names(session, {bot for _, bot, _ in lines})
    out: dict[bool, list[dict[str, Any]]] = {True: [], False: []}
    totals: dict[tuple[bool, str], _Line] = defaultdict(_Line)
    for (sensitive, bot, kind), line in lines.items():
        out[sensitive].append(_out(names.get(bot, "已删除的员工"), kind, line))
        _merge(totals[(sensitive, kind)], line)
    for (sensitive, kind), line in totals.items():
        out[sensitive].append(_out("", kind, line))
    for rows in out.values():
        # 合计在最前，其余按问得多的在前。
        rows.sort(key=lambda r: (r["bot"] != "", -r["asked"], r["bot"], r["kind"]))
    return {
        "days": days,
        "ordinary": out[False],
        "sensitive": out[True],
        "notes": list(NOTES),
    }


def _merge(total: _Line, line: _Line) -> None:
    for name, value in vars(line).items():
        setattr(total, name, getattr(total, name) + value)


async def _names(session: AsyncSession, ids: set[str]) -> dict[str, str]:
    known = []
    for raw in ids:
        try:
            known.append(uuid.UUID(raw))
        except ValueError:
            continue
    rows = await session.execute(select(Bot.id, Bot.name).where(Bot.id.in_(known)))
    return {str(bot_id): name for bot_id, name in rows.all()}
