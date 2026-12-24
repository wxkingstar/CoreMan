"""按批收尾：一直有人接着报问题的开发类任务，上线一批就交付一批，剩下的接着开下一批。

以前要等所有改动都上线才能交付：群里几个人陆续报问题，这件事就一直停在进行中，先上线的看不到
结果，验过的陪着没验完的等。现在牵头的调度员交付时写上没做完的和新报的（`submit_result` 的
next_batch），平台把这一批直接记成完成，在同一个群里另起一件顶层任务接着做，仍由它牵头：

- 群、负责人、代表人、关注的人、背景与要求都沿用，标题写明是第几批；
- 开着的子任务和问题、没合并的 PR（连同验收记录）、附件、排在后面的回合一起搬过去：员工不用停下，
  人手上的卡照样能点；
- 前面各批里答过的、点过同意的接着算数（见 `delivery.batches`）。

已经交付的事，群里又有人报问题、调度员补充给它的，也照这样接着开一批（见 `dispatch.record`）。
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import insert, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.dispatch import work_session_key
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    Task,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskFeishuGrant,
    WorkTaskWatcher,
)
from coreman.core.work_tasks import delivery, execute, feishu_access, flow, group_manage, progress
from coreman.core.work_tasks.service import (
    SUMMARY_MAX,
    TITLE_MAX,
    WorkTaskError,
    add_event,
    clip,
    plain_line,
)
from coreman.core.work_tasks.view import subtree

TRIGGER = "batch"
_SUFFIX = re.compile(r"（第 \d+ 批）$")
# 要求里写这一批的那一段从这里开始：开下一批时换掉，不越攒越长。
_SECTION = "\n\n【接着做的第 "


async def latest(session: AsyncSession, row: WorkTask, *, lock: bool = False) -> WorkTask:
    """这件事现在做到哪一批：没有接着开过的就是它自己。`lock`：锁住再读，要往里记的时候用。"""
    while code := (row.delivery or {}).get("next"):
        query = select(WorkTask).where(WorkTask.code == code)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        following = await session.scalar(query)
        if following is None:
            break
        row = following
    return row


async def shipping(session: AsyncSession, root: WorkTask) -> list[str]:
    """点过同意、平台正在合并或发布的是哪几件。做到一半不能换批：合并、发布都记在牵头的那件上。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(WorkTask.root_id == root.id, WorkTask.status == "waiting")
        .order_by(WorkTask.id)
    )
    return [row.code for row in rows if progress.shipping(row)]


async def open_next(session: AsyncSession, old: WorkTask, text: str) -> WorkTask:
    """`old` 刚交付（或早就交付了、又有人报问题）：另起下一批，把没做完的搬过去。`text` 是这一批要
    做的，第一行显示在卡上。第一轮由调用方排：`start`，或把群里的话交给它。"""
    earlier = delivery.batches(old)
    number = len(earlier) + 1
    suffix = f"（第 {number} 批）"
    new = WorkTask(
        title=clip(_SUFFIX.sub("", old.title), TITLE_MAX - len(suffix)) + suffix,
        summary=clip(f"接着 {old.code} 做：{plain_line(text.splitlines()[0])}", SUMMARY_MAX),
        status="todo",
        goal_kind="development",
        related_codes=[old.code],
        delivery={**delivery.unmerged(old), "earlier": earlier},
        **{
            field: getattr(old, field)
            for field in (
                "source",
                "platform",
                "chat_id",
                "requester_user_id",
                "requester_name",
                "principal_user_id",
                "principal_pinned",
                "reviewer_user_id",
                "review_required",
                "assignee_bot_id",
                "dispatcher_bot_id",
                "origin_bot_id",
                "tracked",
                "priority",
                "owners",
            )
        },
    )
    session.add(new)
    await session.flush()
    new.root_id = new.id
    moved = await _move(session, old, new)
    new.brief = old.brief.partition(_SECTION)[0] + _section(old, number, text, moved, new)
    watching = select(literal(new.id), WorkTaskWatcher.user_id)
    await session.execute(
        insert(WorkTaskWatcher).from_select(
            ["work_task_id", "user_id"], watching.where(WorkTaskWatcher.work_task_id == old.id)
        )
    )
    data = {**(old.delivery or {}), "next": new.code}
    if wake := data.pop("github_wake", None):
        new.delivery = {**(new.delivery or {}), "github_wake": wake}
    old.delivery = data
    old.related_codes = [*(old.related_codes or []), new.code]
    add_event(
        session,
        old,
        kind="comment",
        actor_type="system",
        actor_id=None,
        human_text=f"没做完的和后来报的接着在 {new.code} 里做",
    )
    add_event(
        session,
        new,
        kind="created",
        actor_type="system",
        actor_id=None,
        human_text=f"{old.code} 已经上线交付，接着开第 {number} 批",
        detail={"from": old.code, "batch": number},
    )
    await session.flush()
    return new


def _section(old: WorkTask, number: int, text: str, moved: list[WorkTask], new: WorkTask) -> str:
    lines = [
        f"{_SECTION}{number} 批】",
        f"上一批 {old.code} 已经上线交付：{old.summary}。它做完的不用再做，上面的要求照旧，"
        f"这一批要做的是：\n{text}\n"
        "核对下来都不用改的，用 update_task 把 goal_kind 改成 operation 再交付。",
    ]
    if moved:
        lines.append(
            "从上一批带过来、有了结果会交回你的："
            + "、".join(f"{row.code}「{row.title}」" for row in moved)
        )
    history = (new.delivery or {}).get("history") or []
    if urls := [str(h["url"]) for h in history if h["stage"] == "pr_open"]:
        lines.append("还没合并的 PR（记过的验收一起带过来了）：" + "、".join(urls))
    return "\n".join(lines)


async def _move(session: AsyncSession, old: WorkTask, new: WorkTask) -> list[WorkTask]:
    """开着的子任务（连同它们下面的）、附件和排在后面的回合搬到新的一批，返回直接的那几件。"""
    children = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id == old.id, WorkTask.status.in_(WORK_TASK_OPEN))
            .order_by(WorkTask.id)
        )
    )
    ids = []
    for child in children:
        for row in await subtree(session, child):
            row.root_id = new.id
            ids.append(row.id)
        child.parent_id = new.id
    await session.execute(
        update(WorkTaskAttachment)
        .where(WorkTaskAttachment.work_task_id == old.id)
        .values(work_task_id=new.id)
    )
    turns = await session.scalars(
        select(Task).where(
            Task.bot_id == old.assignee_bot_id,
            Task.session_key == work_session_key(old.code),
            Task.status == "queued",
        )
    )
    for turn in turns:
        # 有人刚说的话、刚有的结果：由新的一批接着看，不然会把已经完成的那件又叫起来。
        turn.session_key = work_session_key(new.code)
        if "work_task_id" in turn.payload:
            turn.payload = {**turn.payload, "work_task_id": new.id}
    await session.flush()
    # 还没点的飞书授权卡上写的是「在旧编号结束前」：作废，让员工按新的编号重新请。
    for grant in await session.scalars(
        select(WorkTaskFeishuGrant).where(
            WorkTaskFeishuGrant.work_task_id.in_(ids),
            WorkTaskFeishuGrant.status.in_(("asked", "authorizing")),
        )
    ):
        await feishu_access.close(
            session,
            grant,
            "expired",
            f"{old.code} 已经交付",
            f"{old.code} 已经交付，这件事换到 {new.code} 接着做，原来那张授权卡作废："
            "还要用就再调一次 request_feishu_access 请他同意。",
        )
    return children


async def start(session: AsyncSession, row: WorkTask, *, base_url: str) -> None:
    """排新一批的第一轮，把群名和进展卡换成它的。"""
    bot = await session.get(Bot, row.assignee_bot_id)
    assert bot is not None  # 刚交付上一批的就是它
    earlier: dict[str, Any] = {"bot": bot.name, "from": row.related_codes[0]}
    try:
        await execute.start(
            session,
            row,
            bot=bot,
            trigger=TRIGGER,
            triggered_by=earlier,
            note="这是这一批的第一轮：按要求里「接着做的」那一段往下推。群公告写的目标、范围跟着变的，"
            "先重写。",
            silent=progress.group_root(row),
        )
    except WorkTaskError as exc:
        text = f"没能接着交给{bot.name}：{exc.message}"
        row.status = "waiting"
        row.waiting_on = {
            "kind": "human",
            "user_id": str(row.principal_user_id) if row.principal_user_id else None,
            "human_text": clip(text, SUMMARY_MAX),
        }
        add_event(
            session,
            row,
            kind="resume_failed",
            actor_type="system",
            actor_id=None,
            human_text=text,
            detail={"reason": exc.message},
        )
    await flow.settle(
        session, row, before_ask=None, before_status="", actor_id=None, base_url=base_url
    )
    await group_manage.sync_name(session, row)
