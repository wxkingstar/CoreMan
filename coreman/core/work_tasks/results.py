"""上级此刻接不了时，先替它存着：有了结果的子任务、有人在子任务上说的话。

存在上级的 `delivery` 上（暂停期间不能动 `waiting_on`）。它这一轮收尾、有人点继续、额度或节点恢复
时交给下一轮（见 `flow.with_stored`）；交出去的那一轮又断了，说明由 `turns` 带着重来。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import Task, User, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.work_tasks import progress, service
from coreman.core.work_tasks.service import KEPT, name_of

UNSEEN = "unseen_children"
WORDS = "unseen_words"
KEYS = (UNSEEN, WORDS)
WORD_MAX = 4000
# 它这一轮用工具读过的子任务，记在那一轮的运行记录上：编号 → 读的时候那件事最新一条经过。
_READ = "read"
# 不改变结果的经过：之后多了这些，仍算是同一个结果。
_CHATTER = ("comment", "ask_reminded", "patrol")


def stored(row: WorkTask) -> list[str]:
    """有了结果、还没交给它的子任务。"""
    return list((row.delivery or {}).get(UNSEEN) or [])


def _write(row: WorkTask, key: str, value: list[Any]) -> None:
    data = {k: v for k, v in (row.delivery or {}).items() if k != key}
    if value:
        data[key] = value
    if data != (row.delivery or {}):
        row.delivery = data


def store(row: WorkTask, code: str) -> None:
    _write(row, UNSEEN, [*(c for c in stored(row) if c != code), code])


def forget(row: WorkTask, codes: Iterable[str]) -> None:
    gone = set(codes)
    _write(row, UNSEEN, [c for c in stored(row) if c not in gone])


def say(row: WorkTask, child: WorkTask, user: User, text: str) -> None:
    said = {
        "user_id": str(user.id),
        "code": child.code,
        "text": f"{name_of(user)}在子任务 {child.code}「{child.title}」上补充：{text[:WORD_MAX]}",
    }
    _write(row, WORDS, [*_said(row), said])


def _said(row: WorkTask) -> list[dict[str, Any]]:
    return list((row.delivery or {}).get(WORDS) or [])


def speakers(row: WorkTask) -> list[uuid.UUID]:
    """谁在子任务上说了话、还没交给它。各人的分开交：谁说的话按谁的权限办。"""
    return [uuid.UUID(u) for u in dict.fromkeys(said["user_id"] for said in _said(row))]


def words(row: WorkTask, user_id: uuid.UUID) -> str:
    return "\n".join(said["text"] for said in _said(row) if said["user_id"] == str(user_id))


def told(row: WorkTask, user_id: uuid.UUID) -> None:
    _write(row, WORDS, [said for said in _said(row) if said["user_id"] != str(user_id)])


async def _running(session: AsyncSession, row: WorkTask) -> bool:
    """它有一轮正在跑（排着没开始的不算；正在收尾的那一轮，运行记录已经写了结束）。"""
    ended = exists().where(WorkTaskRun.chat_task_id == Task.id, WorkTaskRun.ended_at.is_not(None))
    found = await session.scalar(
        select(Task.id)
        .where(
            Task.bot_id == row.assignee_bot_id,
            Task.session_key == work_session_key(row.code),
            Task.status.in_(tasks.ACTIVE),
            ~ended,
        )
        .limit(1)
    )
    return found is not None


async def busy(session: AsyncSession, row: WorkTask) -> bool:
    """现在不能另叫它一轮：暂停了，等额度、等节点，在等人批准、授权、填凭证、点确认卡，正在跑，
    或已经交付。"""
    waiting = row.waiting_on or {}
    kind = waiting.get("kind")
    return (
        row.status not in ("in_progress", "waiting")
        or progress.is_paused(row)
        or service.holds(row)
        or (row.status == "waiting" and kind in ("retry", "feishu_grant"))
        or (
            row.status == "waiting"
            and kind == "human"
            and any(key in waiting for key in (KEPT, "write_card", "credential"))
        )
        or await _running(session, row)
    )


# ---- 交没交过、它自己看没看过 ---------------------


async def _last_news(session: AsyncSession, child: WorkTask) -> int:
    found = await session.scalar(
        select(func.max(WorkTaskEvent.id)).where(
            WorkTaskEvent.work_task_id == child.id, WorkTaskEvent.kind.not_in(_CHATTER)
        )
    )
    return int(found or 0)


async def handed(session: AsyncSession, row: WorkTask, child: WorkTask) -> bool:
    """这个结果交给它过了，之后没有新的。"""
    last = await session.scalar(
        select(func.max(WorkTaskEvent.id)).where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == "claimed",
            WorkTaskEvent.agent_detail["triggered_by"]["children"].contains([child.code]),
        )
    )
    return last is not None and last > await _last_news(session, child)


async def mark_read(session: AsyncSession, chat_task_id: int, child: WorkTask) -> None:
    """它这一轮读了自己派出去的、已经有结果的子任务：收尾时不用再交一遍。

    之后那件事又有了新的经过，或这一轮断了，都不算读过。只写运行记录，不锁任务。
    """
    run = await session.scalar(
        select(WorkTaskRun).where(
            WorkTaskRun.chat_task_id == chat_task_id,
            WorkTaskRun.work_task_id == child.parent_id,
            WorkTaskRun.ended_at.is_(None),
        )
    )
    if run is None:
        return
    by, seen = run.triggered_by or {}, await _last_news(session, child)
    run.triggered_by = {**by, _READ: {**(by.get(_READ) or {}), child.code: seen}}


async def _read_in(session: AsyncSession, run: WorkTaskRun, codes: list[str]) -> set[str]:
    read = (run.triggered_by or {}).get(_READ) or {}
    if not read or not codes:
        return set()
    rows = await session.scalars(
        select(WorkTask).where(WorkTask.code.in_([c for c in codes if c in read]))
    )
    return {str(c.code) for c in rows if await _last_news(session, c) == read[c.code]}


async def unread(session: AsyncSession, row: WorkTask) -> list[str]:
    """存着的里面，它正在跑的这一轮没有自己读过的。"""
    codes = stored(row)
    if not codes:
        return []
    run = await session.scalar(
        select(WorkTaskRun)
        .where(WorkTaskRun.work_task_id == row.id, WorkTaskRun.ended_at.is_(None))
        .order_by(WorkTaskRun.id.desc())
        .limit(1)
    )
    read = await _read_in(session, run, codes) if run is not None else set()
    return [code for code in codes if code not in read]


async def drop_read(session: AsyncSession, row: WorkTask, run: WorkTaskRun | None) -> list[str]:
    """这一轮正常结束了：它读过的不用再交。返回是哪几件。"""
    if run is None:
        return []
    read = await _read_in(session, run, stored(row))
    forget(row, read)
    return sorted(read)
