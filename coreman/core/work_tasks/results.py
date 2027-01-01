"""上级此刻接不了时，先替它存着：有了结果的子任务、有人在子任务上说的话。

存在上级的 `delivery` 上（暂停期间不能动 `waiting_on`）。它这一轮收尾、有人点继续、额度或节点恢复
时交给下一轮（见 `flow.with_stored`）；交出去的那一轮又断了，说明由 `turns` 带着重来；被人停掉了
就放回来（见 `put_back`），下一轮再带。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat.dispatch import is_lead, work_session_key
from coreman.core.db.models import Task, User, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.work_tasks import later, progress, service, turns, waits
from coreman.core.work_tasks.service import KEPT, name_of

UNSEEN = "unseen_children"
WORDS = "unseen_words"
KEYS = (UNSEEN, WORDS)
# 已经有结果的先交这一次，不管它是不是说了等齐；其余的照它说的等。交出去就去掉。
HAND_NOW = "hand_now"
WORD_MAX = 4000
STOPPED = "带着下面这些的那一轮没做完就停下了（可能又变了，先看现在的状态）：\n"
# 它这一轮用工具读过的子任务，记在那一轮的运行记录上：编号 → 读的时候那件事最新一条经过。
_READ = "read"
# 不改变结果的经过：之后多了这些，仍算是同一个结果。没列的一律当成有新结果：多交一次只是啰嗦，
# 漏了就没人看到。
_CHATTER = (
    "comment",
    "updated",
    "ask_reminded",
    "due_soon",
    "overdue",
    "patrol",
    "github",
    "stage",
    "plan",
    "progress",
)


def leads(row: WorkTask) -> bool:
    """牵头的调度员：子任务的结果不管它在不在等都交给它；别的员工只交在等的。"""
    return is_lead(row) and row.parent_id is None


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


def hand_now(row: WorkTask, wanted: bool = True) -> None:
    data = {k: v for k, v in (row.delivery or {}).items() if k != HAND_NOW}
    if wanted:
        data[HAND_NOW] = True
    if data != (row.delivery or {}):
        row.delivery = data


def say(row: WorkTask, child: WorkTask, user: User, text: str) -> None:
    said = {
        "user_id": str(user.id),
        "code": child.code,
        "text": f"{name_of(user)}在子任务 {child.code}「{child.title}」上补充：{text[:WORD_MAX]}",
    }
    _write(row, WORDS, [*_said(row), said])


def say_on(row: WorkTask, user: User, text: str, *, edited: bool = False) -> None:
    """他对这件事本身说的，它此刻接不了：同样按人分开存着。`edited`：改了要求、传了附件。"""
    item = {"user_id": str(user.id), "code": row.code, "text": text, "on": "itself"}
    _write(row, WORDS, [*_said(row), {**item, **({"edited": True} if edited else {})}])


def _said(row: WorkTask) -> list[dict[str, Any]]:
    return list((row.delivery or {}).get(WORDS) or [])


def speakers(row: WorkTask) -> list[uuid.UUID]:
    """谁在子任务上说了话、还没交给它。各人的分开交：谁说的话按谁的权限办。"""
    return [uuid.UUID(u) for u in dict.fromkeys(said["user_id"] for said in _said(row))]


def spoken_on(row: WorkTask) -> list[str]:
    """存着的话说在哪几件子任务上。"""
    return list(dict.fromkeys(said["code"] for said in _said(row)))


def on_itself(row: WorkTask, user_id: uuid.UUID) -> bool:
    """他存着的话都是对这件事本身说的（见 `say_on`），没有说在子任务上的。"""
    return all(said.get("on") for said in _said(row) if said["user_id"] == str(user_id))


def edits(row: WorkTask, user_id: uuid.UUID) -> set[bool]:
    """他存着的里面有哪几种：改了要求、传了附件（真），说的话（假）。"""
    return {bool(said.get("edited")) for said in _said(row) if said["user_id"] == str(user_id)}


def _his(said: dict[str, Any], user_id: uuid.UUID, edited: bool | None) -> bool:
    return said["user_id"] == str(user_id) and edited in (None, bool(said.get("edited")))


def words(row: WorkTask, user_id: uuid.UUID, *, edited: bool | None = None) -> str:
    """`edited`：只要改了要求的（真）或说的话（假）；不给就是全部。"""
    return "\n".join(said["text"] for said in _said(row) if _his(said, user_id, edited))


def told(row: WorkTask, user_id: uuid.UUID, *, edited: bool | None = None) -> list[dict[str, Any]]:
    """他说的这几句交出去了：不再存着，返回它们，记在带着它们的那一轮上（见 `turns.SAID_KEY`）。"""
    said = _said(row)
    _write(row, WORDS, [item for item in said if not _his(item, user_id, edited)])
    return [item for item in said if _his(item, user_id, edited)]


def put_back(row: WorkTask, turn: Task, *, own: bool = False) -> bool:
    """带着这些的那一轮被人停掉、没做成，不会重来：子任务的结果、不是他自己说的话、平台告诉它的动静
    放回来，下一轮再带，返回放回了没有。`own`：不是他停的（换了员工、取消了、报了错），他自己说的
    也放回来。叫停时已经收走的，真的停下时不再放一次。"""
    if turns.taken(turn):
        return False
    turns.take(turn)
    payload = turn.payload or {}
    codes = turns.results_in(str(payload.get("work_note") or ""))
    for code in codes:
        store(row, code)
    said, stored = payload.get(turns.SAID_KEY) or [], _said(row)
    if news := turns.join(*(str(item["news"]) for item in said if "news" in item)):
        later.keep(row, f"stopped:{turn.id}", f"{STOPPED}{turns.without_results(news)}")
    words = [item for item in said if "news" not in item and item not in stored]
    back = [item for item in words if own or item["user_id"] != str(turn.user_id)]
    _write(row, WORDS, [*back, *stored])
    return bool(codes or news or back)


def carries(turn: Task) -> bool:
    """这一轮带着平台只交一次的：子任务的结果、别人在子任务上说的话、GitHub 上的动静。说明已经
    收走、另外交了的不算。"""
    payload = turn.payload or {}
    note = str(payload.get("work_note") or "")
    return not turns.taken(turn) and bool(payload.get(turns.SAID_KEY) or turns.results_in(note))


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


def on_a_click(row: WorkTask) -> bool:
    """停着等人填凭证、点写操作的确认卡、点飞书授权：插进来一轮之后就没人记得还在等他，别的都等他
    办完（或过期，见 expiry）那一轮一起交。"""
    waiting = row.waiting_on or {}
    return row.status == "waiting" and (
        waiting.get("kind") == "feishu_grant"
        or bool(waiting.get("write_card") or waiting.get("credential"))
    )


def on_hold(row: WorkTask) -> bool:
    """只记、不叫：暂停了；在等人点（见 `on_a_click`）；在等额度、等节点，叫了也跑不成。"""
    retry = row.status == "waiting" and (row.waiting_on or {}).get("kind") == "retry"
    return progress.is_paused(row) or on_a_click(row) or retry


def _wants_words(row: WorkTask) -> bool:
    """停在「等补充」「等确认」：没有卡，因为子任务的结果另叫一轮就冲掉了，任务上再看不出在等他。"""
    waiting = row.waiting_on or {}
    return (
        row.status == "waiting"
        and waiting.get("kind") == "human"
        and (KEPT in waiting or not (waits.card(row) or waiting.get("codes")))
    )


async def busy(session: AsyncSession, row: WorkTask, *, spoken: bool = False) -> bool:
    """现在不能另叫它一轮：见 `on_hold`，在等人批准、补充，正在跑，或已经交付。有人开了口
    （`spoken`）的，在等补充也照常叫。"""
    return (
        row.status not in ("in_progress", "waiting")
        or on_hold(row)
        or service.holds(row)
        or (not spoken and _wants_words(row))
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


async def unread(session: AsyncSession, row: WorkTask, codes: list[str] | None = None) -> list[str]:
    """存着的（或给出的 `codes`）里面，它正在跑的这一轮没有自己读过的。"""
    codes = stored(row) if codes is None else codes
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
    # 不牵头的不另外存，在等的里面有结果的就是还没交给它的。
    awaited = [] if leads(row) else waits.current(row).get("codes") or []
    read = await _read_in(session, run, [*stored(row), *awaited])
    forget(row, read)
    return sorted(read)
