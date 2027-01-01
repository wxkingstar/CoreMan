"""上级任务完成或取消时，下面还开着的子任务一并取消。

不然子任务会一直挂在代表人的「待我处理」里、照样被催，可那件事已经不用做了。还在执行的子任务
（AI 员工正在跑这一轮、或成员在处理）先停下来再取消，并在上级任务上记一笔，让关它的人知道停了哪些。
取消的子任务可以在任务页上重开。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WORK_TASK_OPEN, Task, WorkTask
from coreman.core.work_tasks.service import add_event, clip, now

CLOSED = ("done", "cancelled")
LIST_MAX = 5


@dataclass
class Cascaded:
    closed: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)  # 关之前还在执行的
    # 点过同意、平台还没做完的合并和发布：做到哪了、什么停不下来。
    dropped: list[str] = field(default_factory=list)

    def line(self, verb: str) -> str:
        """记在上级任务上、也回给关它的人的一句话；没取消任何子任务时为空。"""
        if not self.closed:
            return ""
        text = f"{verb}，下面 {len(self.closed)} 件没结束的子任务一并取消：{_codes(self.closed)}"
        if self.stopped:
            text += f"；其中 {_codes(self.stopped)} 正在执行，已叫停"
        text += "".join(f"；{line}" for line in self.dropped)
        return text


def _codes(codes: list[str]) -> str:
    shown = "、".join(codes[:LIST_MAX])
    return shown + (f" 等 {len(codes)} 件" if len(codes) > LIST_MAX else "")


async def open_descendants(session: AsyncSession, row: WorkTask) -> list[WorkTask]:
    """一件任务下面（子、孙……）还没结束的任务，先上后下。"""
    from coreman.core.work_tasks.view import subtree

    return [t for t in (await subtree(session, row))[1:] if t.status in WORK_TASK_OPEN]


def running(row: WorkTask) -> bool:
    """在执行：AI 员工在做、或成员接了在处理。等人、等验收、待开工的不算。"""
    return row.status == "in_progress"


async def close_descendants(
    session: AsyncSession,
    row: WorkTask,
    *,
    actor_type: str,
    actor_id: str | None,
    base_url: str = "",
    because: str = "",
    only: list[WorkTask] | None = None,
) -> Cascaded:
    """`row` 刚完成或取消：取消它下面还开着的任务，停掉在跑的那一轮，收掉问人的卡片。
    `because`：这件本身没结束、只停掉下面的（整件事转交给人时选了停掉），写明原因。
    `only`：只停这几件和它们下面的，别的照旧。"""
    result = Cascaded()
    if row.status not in CLOSED and not because:
        return result
    from coreman.core.bus import tasks as bus
    from coreman.core.chat import background_runs
    from coreman.core.chat.dispatch import work_session_key
    from coreman.core.work_tasks import cards, progress, ship

    verb = "完成" if row.status == "done" else "取消"
    head = because or f"上级任务 {row.code} 已{verb}"
    at = now()
    below = await open_descendants(session, row)
    if only is not None:
        inside = {one.id for one in only}
        for item in below:  # 先上后下
            if item.parent_id in inside:
                inside.add(item.id)
        below = [item for item in below if item.id in inside]
    for child in below:
        halfway, short, was = "", "", child.waiting_on or {}
        if progress.shipping(child):
            # 平台可能刚做完一步（合并了、发布触发了）：锁住重读，按最新的说。
            await session.refresh(child, with_for_update=True)
            if child.status not in WORK_TASK_OPEN:
                continue
            was = child.waiting_on or {}
            if progress.shipping(child):
                halfway, short = ship.dropped(child), ship.dropped(child, brief=True)
        live: list[int] = []
        if child.assignee_bot_id is not None:
            live = list(
                await session.scalars(
                    select(Task.id).where(
                        Task.bot_id == child.assignee_bot_id,
                        Task.session_key == work_session_key(child.code),
                        Task.status.in_(bus.OPEN),
                    )
                )
            )
            for turn_id in live:
                await bus.request_cancel(session, turn_id, head)
            await background_runs.close_for_session(
                session, child.assignee_bot_id, work_session_key(child.code), "user"
            )
        if running(child) or live:
            result.stopped.append(child.code)
        before_ask = child.ask
        child.status, child.ask, child.waiting_on, child.closed_at = "cancelled", None, None, at
        text = f"{head}，这件随之取消；" + (short or "还要做的话可以重开")
        add_event(
            session,
            child,
            kind="cancelled",
            actor_type=actor_type,
            actor_id=actor_id,
            human_text=clip(text, 200),
            detail={
                "reason": text,
                "cascade_from": row.code,
                **({"platform": halfway} if halfway else {}),
            },
        )
        if halfway:
            result.dropped.append(f"{child.code} {short}")
            told = f"{head}，你同意的这件随之取消；{halfway}"
            await ship.tell_dropped(session, child, was, told, actor_id, base_url)
        if before_ask and before_ask.get("id") and base_url:
            # 发出去的「等你处理」卡收掉；不再逐件通知取消（关上级的人已经知道）。
            await cards.close_ask(session, child, before_ask["id"], text, base_url)
        result.closed.append(child.code)
    if result.closed:
        add_event(
            session,
            row,
            kind="cascade",
            actor_type=actor_type,
            actor_id=actor_id,
            human_text=clip(result.line(because or f"{row.code} 已{verb}"), 200),
            detail={"closed": result.closed, "stopped": result.stopped},
        )
    for line in result.dropped:
        # 上面那一行放不下：平台手上做到一半的一件一条。
        add_event(session, row, kind="cascade", actor_type="system", actor_id=None, human_text=line)
    return result


async def running_descendants(session: AsyncSession, row: WorkTask) -> list[WorkTask]:
    """关之前提示用：下面还在执行的任务。"""
    return [c for c in await open_descendants(session, row) if running(c)]


def actor(user_id: uuid.UUID | None) -> tuple[str, str | None]:
    return ("human", str(user_id)) if user_id else ("system", None)
