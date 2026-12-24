"""任务会话里排的一轮断了以后，它的说明怎么再交出去。

说明（载荷 `work_note`）只在排队那一刻写进这一轮：人补的话、子任务的结果、GitHub 的动静都在里面，
那一轮没做完就断了，不管的话就没人再看到。这里只管取出、并进后面排着的一轮、照原样再排一次、
暂停时留到继续那一轮；要不要重来、等多久由 `wakeups` 和 `recover` 定。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import WORK_SYNTHETIC_PREFIX
from coreman.core.bus import tasks
from coreman.core.chat.dispatch import DISCUSSION, work_session_key
from coreman.core.db.models import InboundEvent, Task, WorkTask
from coreman.core.work_tasks.service import now

# 重来的一轮，说明开头固定是这句：做过的写操作可能已经生效，先核对再动手。
INTERRUPTED = "上一轮中断了，先核对上次做到哪，再接着做。"
# 后面接断掉那一轮原来的说明。又断了时从这里往后取，不会一层套一层。
_ORIGINAL = "\n\n上一轮要办的事（原来的说明）：\n"
KEPT_HEAD = "暂停时停下的那一轮还没做完，它原来的说明（先核对做到哪，没做的接着做）：\n"
NOTE_LIMIT = 20000
KEPT_LIMIT = 10000
# 平台自动接着做的几种触发方式（见 `wakeups`）。
RESUMED = ("quota", "retry", "runtime")
# 再排一次时照搬的键：以谁的身份、什么方式做。其余的描述那一轮自己在队列里的状态，不带。
_CARRIED = (
    "work_task_id",
    "work_trigger",
    "work_triggered_by",
    "work_silent",
    "work_quiet",
    "work_mode",
    "work_speakers",
    "work_readonly",
    "bot_key",
    "platform_user_id",
)


def from_platform(turn: Task) -> bool:
    """平台交给它的一轮（开工、交回结果、转达补充），不是有人在群里直接 @ 它。"""
    return turn.kind == "chat" and "work_task_id" in (turn.payload or {})


def limited(turn: Task) -> bool:
    """讨论汇总、只读排查：不以谁的身份动手，重来时也只能照这个方式。"""
    payload = turn.payload or {}
    return payload.get("work_mode") == DISCUSSION or bool(payload.get("work_readonly"))


async def original_note(session: AsyncSession, turn: Task | None) -> str:
    """这一轮原来的说明；没写说明、是群里的一条消息的，取消息原文。"""
    if turn is None:
        return ""
    note = str((turn.payload or {}).get("work_note") or "")
    if _ORIGINAL in note:
        return note.partition(_ORIGINAL)[2]
    if note.startswith(INTERRUPTED) or (turn.payload or {}).get("work_trigger") in RESUMED:
        # 平台自动叫它接着做的一轮：说明只是平台写的那句开头，没有要转达的。
        return ""
    if note or turn.inbound_event_id is None:
        return note
    event = await session.get(InboundEvent, turn.inbound_event_id)
    if event is None or event.platform_msg_id.startswith(WORK_SYNTHETIC_PREFIX):
        return ""
    parts = (event.payload or {}).get("parts") or []
    return "\n".join(str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text"))


def with_original(head: str, original: str) -> str:
    """重来那一轮的说明：开头写为什么又来一轮，后面接原来的说明。"""
    return (head + (_ORIGINAL + original if original else ""))[:NOTE_LIMIT]


async def merge(session: AsyncSession, row: WorkTask, turn: Task, original: str) -> bool:
    """后面已经排着一轮的，把断掉那一轮的说明并进去，返回并进去没有。

    只并进以同一个人的身份、同样方式做的一轮：不能用这个人的权限去办那个人说的事。正被认领的
    跳过（锁不到），由调用方另排一轮。
    """
    waiting = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == turn.bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            Task.status == "queued",
            Task.id > turn.id,
            Task.cancel_requested_at.is_(None),
        )
        .order_by(Task.id)
        .with_for_update(key_share=True, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    same = ("platform_user_id", "work_mode", "work_readonly")
    for later in waiting:
        lost = turn.payload or {}
        if not from_platform(later) or any(later.payload.get(k) != lost.get(k) for k in same):
            continue
        if later.payload.get("work_silent") and not lost.get("work_silent"):
            # 后面那一轮的回复不发给任何人：并进去，说话的人就等不到答复了。
            continue
        if original:
            own = await original_note(session, later)
            both = "\n\n".join(text for text in (original, own) if text)
            later.payload = {**later.payload, "work_note": with_original(INTERRUPTED, both)}
        return True
    return False


async def again(
    session: AsyncSession,
    row: WorkTask,
    turn: Task,
    *,
    note: str,
    run_after: datetime | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """照原样再排一次：同一条消息、同一个身份，只换说明。一轮最多再排一次，返回这次排了没有。"""
    payload = {k: v for k, v in (turn.payload or {}).items() if k in _CARRIED}
    made = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=turn.bot_id,
            kind="chat",
            user_id=turn.user_id,
            inbound_event_id=turn.inbound_event_id,
            session_key=work_session_key(row.code),
            dedupe_key=f"work-again:{turn.id}",
            run_after=run_after,
            payload={
                **payload,
                "work_task_id": row.id,
                "work_note": note,
                "serialize_session": True,
                **(extra or {}),
            },
        ),
    )
    return made is not None


async def keep(session: AsyncSession, row: WorkTask, turn: Task) -> None:
    """暂停了：这一轮的说明留着，和暂停期间攒的话一起交给继续推进那一轮
    （见 `github_hooks.take_wakes`）。调用方已锁住任务这一行。"""
    data = dict(row.delivery or {})
    kept = list(data.get("github_wake") or [])
    note = await original_note(session, turn) if from_platform(turn) else ""
    if not note or any(item.get("turn") == turn.id for item in kept):
        return
    item = {"at": now().isoformat(), "turn": turn.id, "note": KEPT_HEAD + note[:KEPT_LIMIT]}
    data["github_wake"] = [*kept, item]
    row.delivery = data


async def keep_open(session: AsyncSession, row: WorkTask) -> None:
    """马上要暂停：还没做完的几轮（在跑的、排着的、中断了等着重来的）的说明都留着。"""
    parked = (row.waiting_on or {}).get("turn") if row.status == "waiting" else None
    found = await session.scalars(
        select(Task)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.kind == "chat",
            or_(Task.status.in_(tasks.OPEN), Task.id == parked),
        )
        .order_by(Task.id)
    )
    for turn in found:
        await keep(session, row, turn)


async def has_open(session: AsyncSession, row: WorkTask, turn: Task) -> bool:
    """除了这一轮，任务会话里还有排着、跑着的。"""
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == turn.bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.OPEN),
            Task.id != turn.id,
        )
        .limit(1)
    )
    return found is not None


def remember(row: WorkTask, turn_id: int | None) -> None:
    """不再自动重来、停下等人了：记着断的是哪一轮，人叫它接着做时带上那一轮的说明。"""
    if turn_id:
        row.waiting_on = {**(row.waiting_on or {}), "turn": turn_id}


async def left_over(
    session: AsyncSession, row: WorkTask, *, platform_user_id: str, limited_too: bool = False
) -> str:
    """任务因为一轮断了停着（等平台重来，或重来的次数用完了等人），有人叫了它：新排的这一轮
    说明里带上断掉那一轮原来的说明。

    返回接在新说明后面的一段（没有返回空串）。中断那一轮是别人的身份、别的做法时不混进来，
    照原样另排一轮，排在新的这一轮前面。
    """
    waiting = row.waiting_on or {}
    if row.status != "waiting" or not waiting.get("turn"):
        return ""
    turn = await session.get(Task, waiting["turn"])
    original = await original_note(session, turn)
    if turn is None or not original:
        return ""
    if (turn.payload or {}).get("platform_user_id") == platform_user_id and not (
        limited(turn) or limited_too
    ):
        return "\n\n" + INTERRUPTED + _ORIGINAL + original
    await again(session, row, turn, note=with_original(INTERRUPTED, original))
    return ""
