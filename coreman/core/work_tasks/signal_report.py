"""任务平台的账怎么看：叫醒慢不慢、有没有没人管的事、判断模型的新旧问法差多少。只读。

数字从 `work_task_signals` 来，一轮什么时候真正开始看 `work_task_runs`。
"""

from __future__ import annotations

import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from coreman.core.bus import tasks
from coreman.core.db.models import Task, WorkTask, WorkTaskEvent, WorkTaskRun, WorkTaskSignal
from coreman.core.work_tasks import judging, nobody

SLOWEST = 5
# 那一轮收尾时写的经过，比运行记录上的结束时间晚一点点。
SETTLING = timedelta(seconds=5)
# 不算做了什么：开始、接着等、汇报进度、改自己的计划。
_IDLE = ("started", "waiting", "progress", "plan", "comment")


async def report(session: AsyncSession, now: datetime, days: int) -> dict[str, Any]:
    since = now - timedelta(days=days)
    return {
        "days": days,
        **await _wakes(session, since, now),
        "nobody": await _nobody(session, since, now),
        "judge": await _judge(session, since),
        "idle": await _idle(session, since),
    }


def _spread(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"median": None, "p90": None, "longest": None}
    ordered = sorted(values)
    return {
        "median": round(statistics.median(ordered), 1),
        "p90": round(ordered[math.ceil(len(ordered) * 0.9) - 1], 1),
        "longest": round(ordered[-1], 1),
    }


async def _wakes(session: AsyncSession, since: datetime, now: datetime) -> dict[str, Any]:
    """从事情发生到那一轮真正开始，按来源。还排着没开始的算到现在；没开始就撤掉的只计数。"""
    rows = await session.execute(
        select(
            WorkTask.code,
            WorkTaskSignal.source,
            WorkTaskSignal.occurred_at,
            WorkTaskRun.started_at,
            Task.status,
        )
        .join(WorkTask, WorkTask.id == WorkTaskSignal.work_task_id)
        .outerjoin(WorkTaskRun, WorkTaskRun.chat_task_id == WorkTaskSignal.chat_task_id)
        .outerjoin(Task, Task.id == WorkTaskSignal.chat_task_id)
        .where(WorkTaskSignal.kind == "wake", WorkTaskSignal.handled_at >= since)
    )
    waits: dict[str, list[float]] = defaultdict(list)
    waiting: Counter[str] = Counter()
    never: Counter[str] = Counter()
    slow: list[dict[str, Any]] = []
    for code, source, occurred, started, status in rows:
        if started is None and status not in tasks.OPEN:
            never[source] += 1
            continue
        # 并进一轮已经排着的，也可能那一轮就在这时开始：不算负数。
        seconds = max(((started or now) - occurred).total_seconds(), 0.0)
        waits[source].append(seconds)
        waiting[source] += started is None
        slow.append(
            {
                "code": code,
                "source": source,
                "seconds": round(seconds, 1),
                "started": started is not None,
            }
        )
    return {
        "wakes": [
            {
                "source": source,
                "count": len(waits[source]),
                "not_started": waiting[source],
                "never_started": never[source],
                **_spread(waits[source]),
            }
            for source in sorted({*waits, *never}, key=lambda s: (-len(waits[s]), s))
        ],
        "slowest": sorted(slow, key=lambda item: -item["seconds"])[:SLOWEST],
    }


async def _nobody(session: AsyncSession, since: datetime, now: datetime) -> dict[str, Any]:
    notes = await session.scalars(
        select(WorkTaskSignal.note).where(
            WorkTaskSignal.kind == "stuck", WorkTaskSignal.handled_at >= since
        )
    )
    return {
        "by_reason": [
            {"reason": reason, "text": nobody.REASONS.get(reason, reason), "count": count}
            for reason, count in Counter(notes).most_common()
        ],
        # 名单是此刻现看的，不用等到连着两次：刚出现、一会儿就好的也会在里面。
        "current": [
            {
                "code": left.code,
                "status": left.status,
                "reason": left.reason,
                "text": nobody.REASONS[left.reason],
                "since": left.since,
            }
            for left in await nobody.find(session, now)
        ],
    }


async def _judge(session: AsyncSession, since: datetime) -> dict[str, Any]:
    """原来的问法和新问法各问了几次、失败几次，两边都答了的里面有几次不一致。"""
    judged = [WorkTaskSignal.kind == "judge", WorkTaskSignal.handled_at >= since]
    live, shadow = defaultdict[str, int](int), defaultdict[str, int](int)
    for route, note in await session.execute(
        select(WorkTaskSignal.route, WorkTaskSignal.note).where(*judged)
    ):
        side = shadow if route == "shadow" else live
        if note in (judging.UNSET, judging.STALLED):
            side[note] += 1
            continue
        side["asked"] += 1
        side["failed"] += note not in ("yes", "no")
        side["yes"] += note == "yes"
    new = aliased(WorkTaskSignal)
    pairs = (
        await session.execute(
            select(WorkTaskSignal.note, new.note)
            .join(
                new,
                and_(
                    new.kind == "judge",
                    new.route == "shadow",
                    new.work_task_id == WorkTaskSignal.work_task_id,
                    new.occurred_at == WorkTaskSignal.occurred_at,
                ),
            )
            .where(*judged, WorkTaskSignal.route != "shadow", new.note.in_(("yes", "no")))
        )
    ).all()
    # 看着卡住了、没问模型直接叫的，按「叫」比。
    said = [("yes" if old == judging.STALLED else old, answer) for old, answer in pairs]
    said = [pair for pair in said if pair[0] in ("yes", "no")]

    def out(side: dict[str, int]) -> dict[str, Any]:
        asked = side["asked"]
        rate = round(side["failed"] / asked, 3) if asked else None
        return {"asked": asked, "yes": side["yes"], "failed": side["failed"], "failure_rate": rate}

    return {
        "live": {**out(live), "unset": live[judging.UNSET], "stalled": live[judging.STALLED]},
        "shadow": out(shadow),
        "compared": len(said),
        "only_live_yes": sum(pair == ("yes", "no") for pair in said),
        "only_shadow_yes": sum(pair == ("no", "yes") for pair in said),
    }


async def _idle(session: AsyncSession, since: datetime) -> dict[str, Any]:
    """叫起来跑完了的几轮里，那位员工在这件事上下什么都没做的有几轮：没派活、问人、交付、改状态。"""
    at, own = aliased(WorkTask), aliased(WorkTask)
    acted = exists().where(
        WorkTaskEvent.work_task_id == at.id,
        at.root_id == own.root_id,
        WorkTaskEvent.actor_type == "bot",
        WorkTaskEvent.actor_id == WorkTaskRun.bot_id.cast(WorkTaskEvent.actor_id.type),
        WorkTaskEvent.kind.not_in(_IDLE),
        WorkTaskEvent.created_at >= WorkTaskRun.started_at,
        WorkTaskEvent.created_at <= WorkTaskRun.ended_at + SETTLING,
    )
    woken = select(WorkTaskSignal.chat_task_id).where(
        WorkTaskSignal.kind == "wake", WorkTaskSignal.handled_at >= since
    )
    flags = list(
        await session.scalars(
            select(acted)
            .select_from(WorkTaskRun)
            .join(own, own.id == WorkTaskRun.work_task_id)
            .where(WorkTaskRun.chat_task_id.in_(woken), WorkTaskRun.ended_at.is_not(None))
        )
    )
    idle = sum(not flag for flag in flags)
    return {
        "turns": len(flags),
        "idle": idle,
        "rate": round(idle / len(flags), 3) if flags else None,
    }
