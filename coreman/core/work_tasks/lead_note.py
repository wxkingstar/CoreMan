"""牵头的调度员把补充、改了的要求转给正在做的子任务（`restart_task` 带 note）。

照常在那件的会话里排一轮（所以不会丢），只是标上 `steer`：跑着那一轮的 worker 把它送进去（见
`runtime/worker/chat/steering.py`），员工做完手上这一步就看到，那一轮就不用再跑，由 `read` 收掉。
没看到（这一轮刚好结束、节点还不支持）就接着跑那一轮，照补充再改。补充同时写进这件的要求，
之后评审、复测、接手的人看到的都是新要求。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import steering
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Bot, RelayServer, Task, WorkTask
from coreman.core.work_tasks import execute, progress, turns, waits
from coreman.core.work_tasks.service import WorkTaskError, add_event, clip

TRIGGER = "lead_note"
# 这几种正在跑的一轮不插话：批准只对那件事有效；复查审批只看有没有批。
_SHUT = ("approved", "approval")


async def _active(session: AsyncSession, row: WorkTask) -> Task | None:
    found: Task | None = await session.scalar(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.ACTIVE),
        )
        .order_by(Task.id.desc())
        .limit(1)
    )
    return found


async def pass_on(session: AsyncSession, child: WorkTask, me: Bot, note: str) -> dict[str, Any]:
    """`child` 的一轮正在排队或在跑：把 `note` 转给它。"""
    bot = await session.get(Bot, child.assignee_bot_id)
    if bot is None:
        raise WorkTaskError(409, f"{child.code} 的 AI 员工不存在了，取消后换人")
    active = await _active(session, child)
    if active is not None and active.payload.get("work_trigger") in _SHUT:
        raise WorkTaskError(409, f"{child.code} 正在做已经批准的事，中途不能改：等它有结果再安排")
    await execute.start(
        session,
        child,
        bot=bot,
        trigger=TRIGGER,
        triggered_by={"bot_id": str(me.id), "name": me.name},
        note=f"牵头的{me.name}转来补充，和之前的要求不一致的以这条为准，照着调整，"
        f"做完照常交付：{note}",
        silent=True,
        wake=True,
        steer=note if active is not None else "",
    )
    child.brief = f"{child.brief}\n\n补充要求（牵头的{me.name}转来，不一致的以这条为准）：{note}"
    if active is None:
        return {"ok": True, "next": f"{bot.name}还没开始这一轮，补充已经并进去。接着做别的"}
    if (child.waiting_on or {}).get("kind") == "queue":
        child.waiting_on = {
            **(child.waiting_on or {}),
            "human_text": f"{bot.name}正在做，做完手上这一步就看补充",
        }
    relay = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    when = (
        "做完手上这一步就会看到、照着改"
        if await steering.supported(session, bot, relay)
        else "这一轮做完就接着照补充改（它的运行环境不能中途看新消息）"
    )
    return {
        "ok": True,
        "next": f"转给{bot.name}了：{when}。有人在等回话的，回一句已经转给谁、什么时候改就行；"
        "不要另派一件，也不要取消重来。接着做别的，或 wait_for 等结果",
    }


async def read(session: AsyncSession, head: Task, queued: Task, *, base_url: str) -> None:
    """正在跑的一轮（`head`）看到了补充：排着的那一轮不用再跑。两行任务由调用方锁好。"""
    row = await session.get(
        WorkTask, head.payload["work_task_id"], with_for_update=True, populate_existing=True
    )
    if row is None:
        return
    text = str(queued.payload.get("work_note") or "")
    # 这一轮断了重来时，补充跟着再交一次。
    head.payload = {
        **head.payload,
        "work_note": turns.join(str(head.payload.get("work_note") or ""), text),
        **turns.folded(row, head, text, None),
        **turns.said_with(head.payload, queued.payload),
    }
    if (row.waiting_on or {}).get("kind") == "queue" and not await _others(session, head, queued):
        # 没有别的在排了：这件事就是这一轮在做。
        row.status, row.waiting_on = "in_progress", waits.keep(row, {}) or None
    add_event(
        session,
        row,
        kind="progress",
        actor_type="bot",
        actor_id=str(head.bot_id),
        human_text=clip(f"已看到补充：{queued.payload[steering.STEER_KEY]}"),
        chat_task_id=head.id,
    )
    await progress.refresh(session, row, base_url=base_url)


async def _others(session: AsyncSession, head: Task, queued: Task) -> bool:
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == head.bot_id,
            Task.session_key == head.session_key,
            Task.status == "queued",
            Task.id != queued.id,
            tasks.not_postponed(),
        )
        .limit(1)
    )
    return found is not None
