"""群里有人问「有结论了吗」「做到哪了」：平台按库里的数据列出这个群在办的事，不经模型。

每件一行：编号（任务页链接）、标题、谁在做、现在的状态（在等谁补什么、卡住、进行中），
以及多久前有过动静。过去一天办完的再列几件。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import service
from coreman.core.work_tasks.service import clip, name_of

OPEN_LINES = 8
CHILD_LINES = 2
DONE_LINES = 3
RECENT_DONE = timedelta(days=1)


def _ago(at: datetime | None, now: datetime) -> str:
    if at is None:
        return ""
    minutes = int((now - at).total_seconds() // 60)
    if minutes < 1:
        return "刚刚"
    if minutes < 60:
        return f"{minutes} 分钟前"
    if minutes < 60 * 24:
        return f"{minutes // 60} 小时前"
    return f"{minutes // 60 // 24} 天前"


async def _doer(session: AsyncSession, row: WorkTask) -> str:
    if row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        return bot.name if bot else ""
    if row.assignee_user_id:
        return name_of(await session.get(User, row.assignee_user_id))
    return ""


async def _state(session: AsyncSession, row: WorkTask) -> str:
    waiting = row.waiting_on or {}
    if row.status == "waiting" and waiting.get("kind") == "human":
        raw = waiting.get("user_id")
        user = await session.get(User, raw) if raw else None
        text = str(waiting.get("human_text") or "等人处理")
        return f"🟡 {name_of(user)}：{text}" if user else f"🟡 {text}"
    if row.status == "waiting" and waiting.get("kind") == "task":
        others = str(waiting.get("human_text") or "") if waiting.get("events") else ""
        return "⏳ " + (await _children(session, row) or others or "在等拆出去的几件事")
    if row.status == "review":
        return "🟡 等验收"
    if row.status == "todo":
        return "⚪ 还没开工"
    if row.status == "waiting":
        return "⏳ " + str(waiting.get("human_text") or "在等")
    return "⏳ 进行中"


async def _children(session: AsyncSession, row: WorkTask) -> str:
    """在等的子任务各在谁手里、卡在哪：最多写两件，其余只给件数。"""
    from coreman.core.work_tasks import wakeups
    from coreman.core.work_tasks.flow import settled

    codes = list((row.waiting_on or {}).get("codes") or [])
    children = [
        c
        for c in await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id == row.id, WorkTask.code.in_(codes))
            .order_by(WorkTask.id)
        )
        if not settled(c)
    ]
    parts: list[str] = []
    for child in children[:CHILD_LINES]:
        who = await _doer(session, child)
        if service.waiting_approval(child):
            what = f"{(child.waiting_on or {}).get('human_text') or '等审批'}"
            again = "，正在复查" if wakeups.rechecking(child, datetime.now(UTC)) else ""
            what += f"（{wakeups.checked(child)} 查过{again}）"
        else:
            what = clip(child.title, 20)
        parts.append(f"在等{who}：{what}" if who else what)
    if len(children) > CHILD_LINES:
        parts.append(f"另有 {len(children) - CHILD_LINES} 件")
    return "；".join(parts)


def _link(row: WorkTask, base_url: str) -> str:
    url = f"{base_url.rstrip('/')}/work-tasks/{row.code}" if base_url else ""
    return f"[{row.code}]({url})" if url else row.code


async def text(session: AsyncSession, chat_id: str, base_url: str, *, recheck: bool = False) -> str:
    """这个群现在在办的事，一段 Markdown。

    `recheck`：有人在群里问进展时，各件事下面在等审批的立刻复查一次（见 wakeups.check_now），
    批了的话执行员工接着做、结果照常回到群里。
    """
    now = datetime.now(UTC)
    last = (
        select(WorkTaskEvent.work_task_id, func.max(WorkTaskEvent.created_at).label("at"))
        .group_by(WorkTaskEvent.work_task_id)
        .subquery()
    )
    rows = list(
        await session.execute(
            select(WorkTask, last.c.at)
            .outerjoin(last, last.c.work_task_id == WorkTask.id)
            .where(
                WorkTask.chat_id == chat_id,
                WorkTask.parent_id.is_(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
            .order_by(WorkTask.updated_at.desc())
            .limit(OPEN_LINES + 1)
        )
    )
    done = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.chat_id == chat_id,
                WorkTask.parent_id.is_(None),
                WorkTask.status == "done",
                WorkTask.closed_at >= now - RECENT_DONE,
            )
            .order_by(WorkTask.closed_at.desc())
            .limit(DONE_LINES)
        )
    )
    if recheck:
        from coreman.core.work_tasks import wakeups

        for row, _ in rows:
            await wakeups.check_now(session, row.id, now)
    lines: list[str] = []
    if rows:
        lines.append(f"**这个群在办的事（{len(rows[:OPEN_LINES])}）**")
        for row, at in rows[:OPEN_LINES]:
            who = await _doer(session, row)
            moved = _ago(at or row.updated_at, now)
            head = f"- {_link(row, base_url)} {clip(row.title, 30)}"
            tail = " · ".join(x for x in (who, await _state(session, row), moved) if x)
            lines.append(f"{head}：{tail}")
        if len(rows) > OPEN_LINES:
            lines.append("更多见任务页")
    else:
        lines.append("这个群现在没有在办的事。")
    if done:
        lines.append("**过去一天办完的**")
        for row in done:
            result = clip(row.summary or "已完成", 40)
            lines.append(f"- {_link(row, base_url)} {clip(row.title, 30)}：✅ {result}")
    return "\n".join(lines)
