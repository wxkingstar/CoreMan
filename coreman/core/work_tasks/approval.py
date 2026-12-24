"""请人批准、批准后由 AI 员工接着做：批准前写清的方案，和批准之后的记录。

派给人的事（`create_task`、交付后的待办）和请人批准的事（`request_approval`）都先写一份方案
（`PROPOSAL`：做什么、谁执行、影响范围、怎么核对、怎么回滚），人看着它点「同意，交给 AI 做」；
只能由人动手的写 `human_only`（为什么）。点了同意记一条 `approved` 事件，方案原样存进去：
之后每一轮由平台从这条事件里写出「已批准什么」，不从员工自己写的文字里认批准。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask, WorkTaskEvent

FIELDS = {"action": "做什么", "impact": "影响范围", "verify": "怎么核对", "rollback": "怎么回滚"}
FIELD_MAX = 120
HUMAN_ONLY_MAX = 60
# 点了同意；没能交出去时改记成 FAILED，不算批准过。
APPROVED = "approved"
FAILED = "approve_failed"
DECLINED = "approve_decline"
# 后来又请他批准、他没点同意，或交付后被退回、重开：前一次的批准到此为止，它的卡片也不再更新。
_ENDED = (
    DECLINED,
    "approve_self",
    "approve_other",
    "review_reject",
    "review_other",
    "reopened",
    "rerun",
)
# 批准的事已经交付：批准用完了，还要做就重新请批准（卡片仍写回结果）。
_USED = ("done", "delivered")
# 请了批准但卡片没发出去（这一轮先转去等别的，或中断了）：写进下一轮的经过里。
UNSENT = "approval_unsent"

_STR = {"type": "string"}
FIELD_SCHEMAS: dict[str, Any] = {key: _STR for key in FIELDS}
PROPOSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "对方点同意后交给哪位 AI 员工、照什么方案做",
    "properties": {"bot_id": _STR, **FIELD_SCHEMAS},
    "required": ["bot_id", *FIELDS],
    "additionalProperties": False,
}


class Invalid(ValueError):
    """方案没写全：原因给员工看，改了再交。"""


def fields(raw: dict[str, Any], label: str = "") -> dict[str, str]:
    """核对方案的四项，缺了、太长都退回去改。"""
    out: dict[str, str] = {}
    for key, name in FIELDS.items():
        value = " ".join(str(raw.get(key) or "").split())
        if not value:
            raise Invalid(f"{label}{key}（{name}）不能为空：人要看清楚才能同意")
        if len(value) > FIELD_MAX:
            raise Invalid(f"{label}{key}（{name}）最多 {FIELD_MAX} 字，现在 {len(value)} 字")
        out[key] = value
    return out


def human_only(raw: Any, label: str = "") -> str:
    text = " ".join(str(raw or "").split())
    if len(text) > HUMAN_ONLY_MAX:
        raise Invalid(f"{label}human_only 最多 {HUMAN_ONLY_MAX} 字，现在 {len(text)} 字")
    return text


def choice(item: dict[str, Any], label: str = "") -> tuple[dict[str, str] | None, str]:
    """派给人的事二选一：点头后由 AI 员工做的方案，或为什么只能由人做。"""
    raw, only = item.get("proposal"), human_only(item.get("human_only"), label)
    if bool(raw) == bool(only):
        raise Invalid(
            f"{label}派给人的事要二选一：他点头后能由 AI 员工做的写 proposal"
            "（bot_id、action、impact、verify、rollback）；"
            "确实只能由人动手的写 human_only（为什么只能由人做）"
        )
    if not raw:
        return None, only
    if not isinstance(raw, dict):
        raise Invalid(f"{label}proposal 要是对象")
    return fields(raw, f"{label}proposal."), ""


def with_bot(plan: dict[str, str], bot_id: uuid.UUID, name: str) -> dict[str, str]:
    return {"bot_id": str(bot_id), "bot_name": name, **plan}


def lines(plan: dict[str, Any]) -> list[str]:
    """给人看的方案，一项一行。"""
    return [
        f"做什么：{plan['action']}",
        f"谁执行：{plan['bot_name']}（以点同意的人的身份）",
        *(f"{FIELDS[key]}：{plan[key]}" for key in ("impact", "verify", "rollback")),
    ]


async def last(
    session: AsyncSession, row: WorkTask, ended: tuple[str, ...] = _ENDED
) -> WorkTaskEvent | None:
    """最近一次批准：之后没有出现 `ended` 里的事，而且批给的就是现在做这件事的员工。"""
    event = await session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind.in_((APPROVED, *ended)))
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if event is None or event.kind != APPROVED or row.assignee_bot_id is None:
        return None
    return event if (event.agent_detail or {}).get("bot_id") == str(row.assignee_bot_id) else None


async def superseded(session: AsyncSession, event: WorkTaskEvent) -> bool:
    """批准的事交付之后又开始了新的一轮：做的是另一件事，结果不再写回那张卡。"""
    used = (
        select(func.min(WorkTaskEvent.id))
        .where(
            WorkTaskEvent.work_task_id == event.work_task_id,
            WorkTaskEvent.kind.in_(_USED),
            WorkTaskEvent.id > event.id,
        )
        .scalar_subquery()
    )
    again = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == event.work_task_id,
            WorkTaskEvent.kind == "started",
            WorkTaskEvent.id > used,
        )
        .limit(1)
    )
    return again is not None


async def note(session: AsyncSession, row: WorkTask, actor: uuid.UUID | None) -> str | None:
    """本轮块里的「已批准」：只在这一轮就以批准人的身份做、批准还没用完时写。"""
    event = await last(session, row, (*_ENDED, *_USED))
    if event is None or actor is None or event.actor_id != str(actor):
        return None
    detail = event.agent_detail or {}
    plan = detail.get("proposal")
    scope = "\n".join(lines(plan)) if plan else str(detail.get("question") or "")
    return (
        f"已批准（平台记录，{event.created_at:%m-%d %H:%M} UTC）：{event.human_text}\n{scope}\n"
        "这份范围内的事直接做，不要再请人确认；已经做过的不要重复做。超出范围、或发现情况和方案"
        "写的不一样，先停下用 request_approval 重新请批准。"
        "批准不替代平台的业务系统确认卡和审批系统，碰到了照常走。"
        "做完按「怎么核对」查过再交付：result 写核对到的结果，证据放 artifacts；"
        "做不成用 report_stuck 写明缺什么。"
    )


# ---- 没用工具、只在回复里写了「待确认」的 ------------------------------------------------------

_EXPLICIT = re.compile(r"(?:T-\d+.{0,40}?)?待(?:你|您)?确认\W*?[：:][\s*]*(.+)")
_NOTHING = re.compile(r"(暂?无|没有|不需要)\W*")
_ASKS = re.compile(r"请.{0,20}(确认|同意|回复)|(确认|同意|回复).{0,20}(后|再|即可|就)|是否|[？?]")
# 说的是已经确认过的事，不是在请人确认。
_SETTLED = re.compile(r"已(经)?(确认|同意)")
# 要他选一个，或内容写在别处：点「同意」说不清同意了什么，不给同意按钮。
_UNCLEAR = re.compile(r"还是|或|哪|选择|请选|选一|选用|选方案|方案.*方案|以下|如下|下面")
# 批准的范围要在卡片上看得全：更长的不给同意按钮，照普通的等确认处理。
SCOPE_MAX = 500


def _clear(asked: str) -> bool:
    return len(asked) <= SCOPE_MAX and not _UNCLEAR.search(asked)


def question_in(body: str) -> tuple[str, bool]:
    """从回复里找出真正要人确认的那句话；第二项：是不是明确在请人同意（可以给同意按钮）。

    按约定写的「<编号> 待确认：…」要在行首，在哪一行都认（写「无」的不算）；
    没按约定写的，取最后一句在请人确认的话。
    """
    rows = [line.strip().strip("*#>- ").strip() for line in body.splitlines()]
    rows = [line for line in rows if line]
    for line in rows:
        found = _EXPLICIT.match(line)
        if found and not _NOTHING.fullmatch(asked := found.group(1).strip("* ")):
            return asked, _clear(asked)
    for line in reversed(rows):
        if _ASKS.search(line) and not _SETTLED.search(line):
            return line, ("确认" in line or "同意" in line) and _clear(line)
    return next((line for line in reversed(rows) if "确认" in line), rows[0] if rows else ""), False
