"""任务会话里已经排着一轮没开始：新来的说明并进那一轮，不再另排。

只并以同一个人的身份、照常动手的一轮；两个人说的话不并在一起，有人等答复的不并进不出声的一轮，
点了同意才排的那一轮（批准只对那件事有效）和不出声的审批复查不并。正被认领的锁不到，照旧另排。

等着他把话说全的一轮（改了要求、传了附件，见 people）排在 `GATHER` 以后：同一个人接着改的并进去、
再等一会儿；新来的是别的事就不等了，不能让它挡在前面。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import steering
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Task, User, WorkTask
from coreman.core.work_tasks import turns
from coreman.core.work_tasks.service import BORROWED, now

# 并进去的几段：谁说的话、平台说的事分开记，说明太长时只省平台的（见 `render`）。
PARTS_KEY = "work_parts"
OMITTED = "（更早的 {} 条平台消息太长，省略了；要看用 get_task）"
# 这几种不并进别的一轮：退回重做、批准、复查审批各有各的开头和收尾。
_ALONE = ("approved", "approval", "rerun", "remark", "handoff", "batch", "subtask")
_QUIET = "work_quiet"
# 接连改几处、传几个文件时合成一轮：最后一次之后再等这么久才开始，从第一次（`SINCE`）算起不超过
# GATHER_MAX。
GATHER = timedelta(seconds=30)
GATHER_MAX = timedelta(minutes=2)
SINCE = "since"
# 那一轮里有他传的附件：接着传的也交给那一件（见 people）。
FILES = "files"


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


def _asked_turn(payload: dict[str, Any], triggered_by: dict[str, Any]) -> bool:
    """一轮是他答了问他的，能写业务系统；另一轮是他自己补的、没有这个权限：各排各的。"""
    by = payload.get("work_triggered_by") or {}
    return (BORROWED in triggered_by and "act_as" in by and BORROWED not in by) or (
        BORROWED in by and "act_as" in triggered_by and BORROWED not in triggered_by
    )


def _parts(turn: Task) -> list[dict[str, Any]]:
    payload = turn.payload or {}
    note, parts = str(payload.get("work_note") or ""), payload.get(PARTS_KEY)
    if parts and render(parts) == note:
        return list(parts)
    # 没并过，或并过之后又接上了断掉的一轮（见 `turns.merge`）：整段算一段。
    said = _speaker(payload) is not None or turns.INTERRUPTED in note
    return [{"said": said, "text": note}] if note else []


def _queued(row: WorkTask) -> Select[tuple[Task]]:
    return (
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


async def hurry(session: AsyncSession, row: WorkTask) -> None:
    """有别的事要交给它了：等着他把话说全的那一轮不再等，同一个会话里它不开始后面的也开始不了。"""
    for turn in await session.scalars(_queued(row).where(Task.run_after > func.now())):
        turn.run_after = now()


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
    run_after: datetime | None = None,
    discussion: bool = False,
    words: bool = False,
) -> Task | None:
    """把新来的一轮并进排着的，返回并进了哪一轮，没并返回空。`told`：`turns.with_left_over`
    给的载荷键；`said`：里面有谁在子任务上说的话（见 `turns.SAID_KEY`）；`run_after`：还等着他把话
    说全，到这时才开始；`discussion`：新来的只是讨论，`words`：只是随口说的话
    （见 `turns.WORDS_KEY`），都只并进同样的一轮。
    """
    if run_after is None:
        await hurry(session, row)
    speaker = str(triggered_by.get("user_id") or "") or None
    if trigger in _ALONE or quiet or not note:
        return None
    waiting = list(await session.scalars(_queued(row)))
    # 他随口说的话和他答卡、改要求的各排各的：后说的不并到先说的前面去。
    apart = [
        turn.id
        for turn in waiting
        if (turn.payload or {}).get("platform_user_id") == platform_user_id
        and bool(turns.words_by(turn)) != words
    ]
    for turn in waiting:
        payload = turn.payload or {}
        earlier = _speaker(payload)
        if (
            payload.get("platform_user_id") != platform_user_id
            or turn.id < max(apart, default=0)
            or payload.get("work_trigger") in ("approved", "approval")
            or turns.limited(turn) != discussion
            or turns.is_words(turn) != (discussion or words)
            or payload.get("work_readonly")
            or _asked_turn(payload, triggered_by)
            or payload.get(_QUIET)
            # 正在往跑着的那一轮里送，送出去的话不能再变（见 lead_note）。
            or payload.get(steering.STEER_KEY)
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
        by |= {k: v for k, v in triggered_by.items() if k == FILES}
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
        if run_after is None or turn.run_after <= now():
            turn.run_after = min(turn.run_after, now())
        else:
            since = datetime.fromisoformat(by.get(SINCE) or triggered_by[SINCE])
            turn.run_after = min(run_after, since + GATHER_MAX)
        return turn
    return None


def head(turn: Task, text: str) -> None:
    """平台要先交代的一段写在 `turn`（排着的一轮）说明的最前面，说明太长也不省；那一轮又断了、带起它
    的消息撤回了，这段都还在。"""
    payload = turn.payload or {}
    parts = [{"said": True, "text": text}, *_parts(turn)]
    others = turns.join(text, str(payload.get(turns.OTHERS_KEY) or ""))
    out = {"work_note": render(parts), PARTS_KEY: parts}
    out[turns.OTHERS_KEY] = turns.fit(others, turns.NOTE_LIMIT)
    if turns.ORIGINAL_KEY in payload or payload.get("work_trigger") in turns.RESUMED:
        own = str(payload.get(turns.ORIGINAL_KEY) or "")
        out[turns.ORIGINAL_KEY] = turns.fit(turns.join(text, own), turns.NOTE_LIMIT)
    if turns.is_words(turn):
        # 暂停时他的话不留，平台交代的这一段要留下（见 `turns.keep`）。
        out |= turns.said_with(payload, {turns.SAID_KEY: turns.news(text)})
    turn.payload = {**payload, **out}
