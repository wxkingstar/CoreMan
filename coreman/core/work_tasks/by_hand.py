"""只能由人动手的事：先归一类原因，再写一句；要合并或发布代码的不能派给人自己做。

原因存成一句话（`ask["human_only"]`、安排里的 `human_only`），开头就是类别，早先自由写的照样显示。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import approval

AI_FAILED = "ai_failed"
REASONS = {
    "offline": "线下动作",
    "account": "要本人账号或权限",
    "external": "公司外的系统",
    AI_FAILED: "AI 试过做不了",
}
TRIED_MAX = 100
_STR = {"type": "string"}
# 和 human_only 一起写的参数：create_task、交付后的待办、report_stuck 都一样。
SCHEMAS: dict[str, Any] = {
    "human_only": {"type": "string", "description": "为什么只能由人动手，一句话"},
    "human_reason": {
        "type": "string",
        "enum": list(REASONS),
        "description": "、".join(f"{key}={name}" for key, name in REASONS.items()),
    },
    "tried_by": {"type": "string", "description": "human_reason=ai_failed 时：哪位 AI 员工试过"},
    "tried_error": {"type": "string", "description": "human_reason=ai_failed 时：报了什么错"},
}
HOW = (
    f"human_only（≤{approval.HUMAN_ONLY_MAX} 字，为什么 AI 员工做不了），并在 human_reason 选一类："
    + "、".join(f"{key}={name}" for key, name in REASONS.items())
    + "；选 ai_failed 的还要写 tried_by（谁试过）和 tried_error（报什么错），"
    "没让 AI 员工试过的不能选它"
)


def reason(item: dict[str, Any], only: str, label: str = "") -> str:
    """核对过长短的 `only` 前面加上类别；没归类、说 AI 试过却没写谁试的都退回去改。"""
    if not only:
        return ""
    kind = item.get("human_reason")
    if kind not in REASONS:
        raise approval.Invalid(
            f"{label}human_reason 要选一类："
            + "、".join(f"{key}（{name}）" for key, name in REASONS.items())
        )
    if kind != AI_FAILED:
        return f"{REASONS[kind]}：{only}"
    tried = {key: " ".join(str(item.get(key) or "").split()) for key in ("tried_by", "tried_error")}
    if not all(tried.values()):
        raise approval.Invalid(
            f"{label}说 AI 试过做不了，要写 tried_by（哪位 AI 员工试过）和"
            " tried_error（报什么错）；"
            "还没试过的先派给合适的 AI 员工试"
        )
    if any(len(value) > TRIED_MAX for value in tried.values()):
        raise approval.Invalid(f"{label}tried_by、tried_error 每项最多 {TRIED_MAX} 字")
    return f"{REASONS[kind]}：{only}（{tried['tried_by']}试过，报错：{tried['tried_error']}）"


async def offered(session: AsyncSession, root: WorkTask, raw: Any) -> User | None:
    """这件事里点过「交给 AI 试试」的同事：可以用他的身份派给 AI 员工做。"""
    clicked = await session.scalar(
        select(WorkTaskEvent.id)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            WorkTask.root_id == root.id,
            WorkTaskEvent.kind == "accept_try_ai",
            WorkTaskEvent.actor_id == str(raw),
        )
        .limit(1)
    )
    user = await session.get(User, uuid.UUID(str(raw))) if clicked is not None else None
    return user if user is not None and user.status == "active" else None


def refuse_shipping(texts: list[str], *, lead: bool, label: str = "") -> None:
    """要合并或发布代码的不能派给人自己做：只认合并卡、发布卡，点「已完成」不算同意。"""
    if approval.ships_code("\n".join(texts)):
        raise approval.Invalid(
            f"{label}派给人做的事里有合并或发布代码："
            + (approval.ASK_CARD if lead else approval.HAND_BACK)
        )
