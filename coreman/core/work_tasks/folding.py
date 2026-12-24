"""任务会话里已经排着一轮没开始：新来的说明并进那一轮，不再另排。

只并以同一个人的身份、照常动手的一轮；两个人说的话不并在一起，有人等答复的不并进不出声的一轮，
点了同意才排的那一轮（批准只对那件事有效）和不出声的审批复查不并。正被认领的锁不到，照旧另排。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Task, User, WorkTask
from coreman.core.work_tasks import turns
from coreman.core.work_tasks.service import now

# 并进去的几段：谁说的话、平台说的事分开记，说明太长时只省平台的（见 `render`）。
PARTS_KEY = "work_parts"
OMITTED = "（更早的 {} 条平台消息太长，省略了；要看用 get_task）"
# 这几种不并进别的一轮：退回重做、批准、复查审批各有各的开头和收尾。
_ALONE = ("approved", "approval", "rerun", "remark", "handoff", "batch", "subtask")
_QUIET = "work_quiet"


def render(parts: list[dict[str, Any]]) -> str:
    """几段拼成说明；超过上限时先把子任务的结果改短（见 `turns.fit`），再从最旧的平台消息省起，
    人说的话一句不省，有哪几件子任务的结果也不省。"""
    kept, omitted = list(parts), 0

    def text() -> str:
        head = [OMITTED.format(omitted)] if omitted else []
        return turns.fit("\n\n".join([*head, *(str(p["text"]) for p in kept)]), turns.NOTE_LIMIT)

    while len(text()) > turns.NOTE_LIMIT:
        # 最新的一段不省：叫它起来的就是这件事。
        oldest = next(
            (p for p in kept[:-1] if not p["said"] and not turns.results_in(str(p["text"]))), None
        )
        if oldest is None:
            break
        kept.remove(oldest)
        omitted += 1
    return text()


def _speaker(payload: dict[str, Any]) -> str | None:
    """这一轮是谁说的话带起来的；平台叫的返回 None。"""
    by = payload.get("work_triggered_by") or {}
    if by.get("user_id"):
        return str(by["user_id"])
    return "group" if payload.get("work_trigger") == "dispatch" else None


def _parts(turn: Task) -> list[dict[str, Any]]:
    payload = turn.payload or {}
    note, parts = str(payload.get("work_note") or ""), payload.get(PARTS_KEY)
    if parts and render(parts) == note:
        return list(parts)
    # 没并过，或并过之后又接上了断掉的一轮（见 `turns.merge`）：整段算一段。
    said = _speaker(payload) is not None or turns.INTERRUPTED in note
    return [{"said": said, "text": note}] if note else []


async def fold(
    session: AsyncSession,
    row: WorkTask,
    *,
    actor: User,
    platform_user_id: str,
    trigger: str,
    triggered_by: dict[str, Any],
    note: str,
    told: dict[str, Any],
    said: list[dict[str, Any]],
    silent: bool,
    quiet: bool,
    priority: int = 0,
) -> bool:
    """把新来的一轮并进排着的，返回并进去没有。`told`：`turns.with_left_over` 给的载荷键；`said`：
    里面有谁在子任务上说的话（见 `turns.SAID_KEY`）。"""
    speaker = str(triggered_by.get("user_id") or "") or None
    if trigger in _ALONE or quiet or not note:
        return False
    waiting = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            tasks.not_postponed(),
            Task.payload["work_task_id"].as_integer() == row.id,
        )
        .order_by(Task.id)
        .with_for_update(key_share=True, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    for turn in waiting:
        payload = turn.payload or {}
        earlier = _speaker(payload)
        if (
            payload.get("platform_user_id") != platform_user_id
            or payload.get("work_trigger") in ("approved", "approval")
            or turns.limited(turn)
            or payload.get(_QUIET)
            or (payload.get("work_silent") and not silent)
            # 一轮里只有一个人的话。群里说的那一轮按身份认：他自己又补的一句可以并。
            or (
                speaker
                and earlier
                and speaker != (str(actor.id) if earlier == "group" else earlier)
            )
        ):
            continue
        name = str(triggered_by.get("name") or "")
        if name and name not in note:
            note = f"{name}说：{note}"
        text = f"{turns.MORE_LEAD}\n{note}"
        parts = [*_parts(turn), {"said": speaker is not None or bool(told), "text": text}]
        by = dict(payload.get("work_triggered_by") or {})
        if "act_as" not in by:
            by |= {k: v for k, v in triggered_by.items() if k in ("act_as", "act_as_name")}
        if speaker and earlier is None:
            # 之后再来别人的话时，看得出这一轮里已经有他说的。
            by |= {k: v for k, v in triggered_by.items() if k in ("user_id", "name")}
        if trigger != payload.get("work_trigger"):
            # 这一轮不再只是巡检叫的那一轮（见 worker 收尾时要不要追问）。
            by["joined"] = list(dict.fromkeys([*(by.get("joined") or []), trigger]))
        turn.payload = {
            **payload,
            "work_note": render(parts),
            PARTS_KEY: parts,
            "work_triggered_by": by,
            **turns.folded(row, turn, text, told.get(turns.ORIGINAL_KEY)),
            **turns.said_with(payload, {turns.SAID_KEY: said}),
        }
        turn.priority = max(turn.priority, priority)
        turn.run_after = min(turn.run_after, now())
        return True
    return False
