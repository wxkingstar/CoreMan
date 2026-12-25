"""派活时选的模型档位准不准、省没省：各档的成本与返工，和逐件的选择、理由。只读。

「只记录」时先看逐件的那张表：调度员选了哪档、为什么，和该用哪个模型。快速档的事本来就简单，几档的
返工不能直接比，要按员工和任务类型分开看。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, ChatLog, WorkTask, WorkTaskRun
from coreman.core.work_tasks.tiers import TIERS

LISTED = 200


async def report(session: AsyncSession, now: datetime, days: int) -> dict[str, Any]:
    """按任务现在的档位归类：升过档的算在升到的那一档，另计 `raised`。"""
    rows = (
        await session.execute(
            select(WorkTask, Bot.name)
            .outerjoin(Bot, Bot.id == WorkTask.assignee_bot_id)
            .where(WorkTask.tier.is_not(None), WorkTask.created_at >= now - timedelta(days=days))
            .order_by(WorkTask.id.desc())
        )
    ).all()
    runs: dict[int, list[WorkTaskRun]] = defaultdict(list)
    ids = [row.id for row, _ in rows]
    for run in await session.scalars(
        select(WorkTaskRun).where(WorkTaskRun.work_task_id.in_(ids)).order_by(WorkTaskRun.id)
    ):
        runs[run.work_task_id].append(run)
    usage = {
        chat_task_id: (float(cost or 0), read or 0, wrote or 0)
        for chat_task_id, cost, read, wrote in await session.execute(
            select(
                ChatLog.task_id,
                ChatLog.cost_usd,
                ChatLog.cache_read_tokens,
                ChatLog.cache_creation_tokens,
            ).where(ChatLog.task_id.in_([r.chat_task_id for rs in runs.values() for r in rs]))
        )
    }
    totals: dict[str, dict[str, Any]] = {
        tier: {
            "tier": tier,
            "tasks": 0,
            "runs": 0,
            "cost_usd": 0.0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "raised": 0,
            "restarted": 0,
            "cancelled": 0,
        }
        for tier in TIERS
    }
    listed: list[dict[str, Any]] = []
    for row, bot_name in rows:
        mine, total = runs[row.id], totals[row.tier]
        total["tasks"] += 1
        total["runs"] += len(mine)
        total["raised"] += len({r.tier for r in mine if r.tier}) > 1
        # 牵头的叫它接着做（restart_task），多半是停了没交付，或要它改。
        total["restarted"] += any(r.trigger in ("patrol", "lead_note") for r in mine)
        total["cancelled"] += row.status == "cancelled"
        for run in mine:
            cost, read, wrote = usage.get(run.chat_task_id, (0.0, 0, 0))
            total["cost_usd"] += cost
            total["cache_read_tokens"] += read
            total["cache_creation_tokens"] += wrote
        if len(listed) < LISTED:
            listed.append(
                {
                    "code": row.code,
                    "title": row.title,
                    "bot": bot_name,
                    "status": row.status,
                    "tier": row.tier,
                    "reason": row.tier_reason,
                    "models": _names([(r.model, r.effort) for r in mine]),
                    "planned": _names([(r.planned_model, r.planned_effort) for r in mine]),
                }
            )
    for total in totals.values():
        total["cost_usd"] = round(total["cost_usd"], 4)
    return {"days": days, "tiers": list(totals.values()), "tasks": listed}


def _names(used: list[tuple[str | None, str | None]]) -> str:
    """依次用过的模型和思考强度，去重。"""
    return "、".join(
        dict.fromkeys(f"{model} {effort or ''}".strip() for model, effort in used if model)
    )
