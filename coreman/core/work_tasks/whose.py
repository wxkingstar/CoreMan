"""这件事现在在等谁：网页角标、「待我处理」和每天的「等你处理」汇总卡共用这一个判断。

汇总卡是主动发给人的，比网页严：没有谁被耽误的（`push` 为假）和刚问不久的只在网页上列。所以汇总卡上
有的，网页上一定有；反过来不一定。暂停的、点了「先放着」的，两边都不算。

同一个人的几件卡在同一个明确的原因上（现在只有 GitHub 令牌，见 `ship_wait.Wait.cause`），算一件：
处理一次，几件一起接着走。原因没有编号的不合并，不按文字猜。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, WorkTask
from coreman.core.work_tasks import progress, ship_wait
from coreman.core.work_tasks.service import (
    ACCEPT,
    ask_to,
    asks_him,
    not_started,
    parent_open,
    question_of,
    scheduled_at,
)

VERBS = {
    "question": "等你回答",
    "acceptance": "等你验收",
    "approve": "等你批准",
    "accept": "等你做完",
    "review": "等你验收",
    "asked": "等你回复",
}


@dataclass(frozen=True)
class Held:
    """停在谁手上的一件。"""

    user_id: uuid.UUID
    row: WorkTask
    root: WorkTask
    verb: str
    text: str
    # 从什么时候起在他手上；空的由要用的人去查（见 waiting_digest）。
    since: datetime | None = None
    # 平台的发布停在这里：那次运行的链接。
    run_url: str = ""
    # 卡在哪个原因上（有编号的才有），和它牵涉的仓库。
    cause: str = ""
    repos: tuple[str, ...] = ()
    # 每天的汇总卡要不要主动提醒他。
    push: bool = True


def _verb(ask: dict[str, Any]) -> str:
    kind = "acceptance" if ask.get("acceptance") is not None else str(ask.get("kind"))
    if ask.get("proposal") and kind in ("approve", ACCEPT):
        return "等你批准"
    if kind in ("approve", ACCEPT):
        return VERBS[kind]
    return "等你做完" if ask.get("holds") else VERBS.get(kind, "等你处理")


def _one(row: WorkTask, root: WorkTask) -> Held | None:
    """这一件在等谁、等他做什么；平台替人合并、发布时停下来的另算（见 `ship_wait.waits`）。"""
    waiting = row.waiting_on or {}
    to = ask_to(row)
    if to is not None:
        ask = row.ask or {}
        text = row.title if ask.get("own") else (question_of(ask) or row.title)
        return Held(to, row, root, _verb(ask), text)
    if row.assignee_user_id is not None and row.status in ("todo", "in_progress"):
        # 早先接下的事没有卡：不在这里列，就再没有人提醒他。
        verb = "等你处理" if asks_him(row) else "等你做完"
        return Held(row.assignee_user_id, row, root, verb, row.title)
    if row.status == "waiting" and waiting.get("kind") == "human" and "trying" not in waiting:
        raw = waiting.get("user_id") or row.principal_user_id
        if raw is None:
            return None
        # 不跟进的闲聊里问了一句的不提醒：那是在对话里等他，不是停着的事。
        push = row is root and (root.dispatcher_bot_id is not None or row.tracked)
        text = str(waiting.get("human_text") or row.title)
        since = row.updated_at
        return Held(uuid.UUID(str(raw)), row, root, "等你处理", text, since, push=push)
    if row.status != "todo":
        return None
    # 还没开始做的：没有谁被耽误，只在网页上列，不每天催。
    if row.assignee_bot_id is None and row.requester_user_id is not None:
        return Held(row.requester_user_id, row, root, "等你指派", row.title, push=False)
    if (
        row.assignee_bot_id is not None
        and row.start_mode == "manual"
        and not_started(row)
        and scheduled_at(row) is None  # 约了时间自动开工的不用他叫
        and row.principal_user_id is not None
    ):
        return Held(row.principal_user_id, row, root, "等你叫开工", row.title, push=False)
    return None


def _maybe(user_id: uuid.UUID) -> Any:
    """可能在等他的：先在库里挑少一点，准不准由上面判断。"""
    me = str(user_id)
    return or_(
        WorkTask.assignee_user_id == user_id,
        WorkTask.principal_user_id == user_id,
        WorkTask.requester_user_id == user_id,
        WorkTask.ask["to_user_id"].astext == me,
        WorkTask.waiting_on["user_id"].astext == me,
        # 发布在等别人确认的，等谁写在原文里。
        WorkTask.waiting_on["memo"]["blocked"].astext.is_not(None),
    )


async def held(
    session: AsyncSession, user_id: uuid.UUID | None = None
) -> tuple[list[Held], list[WorkTask]]:
    """现在停在人手上的事；给了 `user_id` 只看他的。第二项是看过的那些任务。"""
    stmt = select(WorkTask).where(WorkTask.status.in_(WORK_TASK_OPEN), parent_open())
    if user_id is not None:
        stmt = stmt.where(_maybe(user_id))
    rows = list(await session.scalars(stmt.order_by(WorkTask.id)))
    by_id = {row.id: row for row in rows}
    missing = {row.root_id for row in rows if row.root_id is not None} - by_id.keys()
    if missing:
        roots = await session.scalars(select(WorkTask).where(WorkTask.id.in_(missing)))
        by_id |= {root.id: root for root in roots}
    out: list[Held] = []
    for row in rows:
        root = by_id.get(row.root_id) if row.root_id is not None else row
        if root is None or progress.is_paused(root) or (row.ask or {}).get("parked"):
            continue
        # 自动记下的求助有它自己的卡和时限，汇总卡不重复提醒。
        push = row.origin_ref is None and root.status in WORK_TASK_OPEN
        one = _one(row, root)
        found = [one] if one is not None else []
        found += [
            Held(
                wait.user_id,
                row,
                root,
                wait.verb,
                wait.text,
                wait.since,
                wait.url,
                wait.cause,
                wait.repos,
            )
            for wait in await ship_wait.waits(session, row)
        ]
        for item in found:
            if user_id is None or item.user_id == user_id:
                out.append(item if push else replace(item, push=False))
    return out, rows


def matters[T](items: Iterable[T], cause: Callable[[T], str]) -> list[list[T]]:
    """同一个人的几件里，同一个原因的合成一件，放在最先出现的位置。`cause` 取一件的原因，空的各算
    各的。"""
    out: list[list[T]] = []
    seen: dict[str, list[T]] = {}
    for item in items:
        key = cause(item)
        if key and key in seen:
            seen[key].append(item)
            continue
        group = [item]
        out.append(group)
        if key:
            seen[key] = group
    return out
