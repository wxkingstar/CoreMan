"""任务详情的组装：任务页接口和 AI 员工的任务工具共用（纯文本版见 markdown.py）。"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    WORK_TASK_OPEN,
    BackgroundRun,
    Bot,
    GroupObserveDecision,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
    WorkTaskWatcher,
)
from coreman.core.work_tasks import (
    aftercare,
    approval,
    delivery,
    local_dev,
    progress,
    review_pass,
    service,
    todo,
)


async def names_of(
    session: AsyncSession, bot_ids: set[uuid.UUID], user_ids: set[uuid.UUID]
) -> dict[str, str]:
    """id → 名字，AI 员工和成员放在一张表里（键是 id 的字符串）。"""
    names: dict[str, str] = {}
    if bot_ids:
        rows = await session.execute(select(Bot.id, Bot.name).where(Bot.id.in_(bot_ids)))
        names |= {str(i): n for i, n in rows.all()}
    if user_ids:
        rows = await session.execute(
            select(User.id, User.display_name, User.login_name).where(User.id.in_(user_ids))
        )
        names |= {str(i): d or login for i, d, login in rows.all()}
    return names


async def avatars_of(session: AsyncSession, user_ids: set[uuid.UUID]) -> dict[str, str]:
    """成员名字 → 头像地址（没头像的不放）：任务页上提到人时画真实头像。"""
    if not user_ids:
        return {}
    rows = await session.execute(
        select(User.display_name, User.login_name, User.avatar_url).where(
            User.id.in_(user_ids), User.avatar_url.is_not(None), User.avatar_url != ""
        )
    )
    return {d or login: url for d, login, url in rows.all()}


def ids_of(rows: list[WorkTask]) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    bots = {
        i for r in rows for i in (r.assignee_bot_id, r.dispatcher_bot_id, r.requester_bot_id) if i
    }
    users = {
        i
        for r in rows
        for i in (
            r.requester_user_id,
            r.principal_user_id,
            r.assignee_user_id,
            r.reviewer_user_id,
            service.ask_to(r),
        )
        if i
    }
    for r in rows:
        waiting = (r.waiting_on or {}).get("user_id")
        if waiting:
            users.add(uuid.UUID(waiting))
    return bots, users


def bot_out(bot_id: uuid.UUID | None, names: dict[str, str]) -> dict[str, Any] | None:
    if bot_id is None:
        return None
    return {"id": str(bot_id), "name": names.get(str(bot_id), "已删除的员工")}


def actor_out(
    bot_id: uuid.UUID | None, user_id: uuid.UUID | None, names: dict[str, str]
) -> dict[str, Any] | None:
    if bot_id is not None:
        return {"type": "bot", "id": str(bot_id), "name": names.get(str(bot_id), "已删除的员工")}
    if user_id is not None:
        return {
            "type": "human",
            "id": str(user_id),
            "name": names.get(str(user_id), "已删除的成员"),
        }
    return None


_ASK_BRIEF_PREFIX = "[问题]\n"


def _ask_context_full(row: WorkTask) -> str:
    """问的员工写的背景全文，保留原来的分行；卡片上那份（`context`）是压成一行并截断的。"""
    brief = row.brief or ""
    return (
        brief.removeprefix(_ASK_BRIEF_PREFIX).strip() if brief.startswith(_ASK_BRIEF_PREFIX) else ""
    )


def ask_out(row: WorkTask, names: dict[str, str], viewer: User | None) -> dict[str, Any] | None:
    """任务上的问题（给人看）：待回答的，或先定下、还能改的（`notice`）；没有时是 None。"""
    ask = row.ask
    if not ask:
        return None
    return {
        "id": ask["id"],
        "kind": ask["kind"],
        "to": actor_out(None, service.ask_to(row), names),
        "question": service.question_of(ask),
        "why": service.why_of(ask),
        # 和卡片开头一样的几句：要他做什么、点了之后会怎样、为什么找他（见 todo）。
        "guide": dict(todo.lines(row, ask)),
        "context": ask.get("context") or "",
        "context_full": _ask_context_full(row) if ask.get("context") else "",
        # 派给他做的事：步骤、链接这些正文，是 Markdown。
        "body": row.brief if todo.his_own(ask) else "",
        # 点同意之前要看清的方案（见 approval），或为什么只能由人做。
        "proposal": approval.shown(ask.get("proposal")),
        "human_only": ask.get("human_only") or "",
        # 他自己做时照着做的方案；卡住要人处理时写明的要他做什么、去哪做。
        "doing": approval.shown(ask.get("doing")),
        "steps": ask.get("steps"),
        # 点「通过」会一起开工的；哪天自动通过、为什么先不自动通过（见 review_pass）。
        "follow": ask.get("follow") or [],
        "auto_pass_at": ask.get(service.PASS_AT),
        "held": review_pass.PARKED if ask.get("parked") else ask.get("held") or "",
        "merge": ask.get("merge"),
        "release": ask.get("release"),
        "watch": service.watch_lines(ask),
        "acceptance": ask.get("acceptance") is not None,
        # 验收卡：逐条看哪里、应该看到什么，改了什么、哪些没测到。
        "checks": ask.get("checks") or [],
        "changes": ask.get("changes") or "",
        "untested": ask.get("untested") or "",
        "notice": service.is_notice(row),
        # 「收到」只有他本人能点。
        "options": [
            o
            for o in service.options_of(row, ask)
            if o["key"] != service.RECEIVED
            or (viewer is not None and viewer.id == service.ask_to(row))
        ],
        "received_at": ask.get("received_at"),
        # 说「不用做」的，提出人到什么时候没回应就自动关闭。
        "auto_close_at": ask.get(service.CLOSE_AT),
        "closes": service.closing(row, ask),
        # 选了要再选交给谁的选项。
        "needs_assignee": sorted(service.NEEDS_ASSIGNEE),
        "other_label": service.other_label(row, ask),
        # 对方附的话；选「其他」写过、已经收到的话。
        "said": ask.get("said") or "",
        "noted": ask.get("noted") or "",
        # 代替了哪张旧卡、改了什么、哪几条没变（见 replacing）。
        "replaces": {k: ask["replaces"][k] for k in ("codes", "note", "same")}
        if ask.get("replaces")
        else None,
        "items": ask.get("items") or [],
        "other": service.takes_words(row, ask),
        "needs_text": sorted(service.NEEDS_TEXT),
        "mine": viewer is not None and str(viewer.id) == ask.get("to_user_id"),
        "can_answer": viewer is not None and service.can_answer(row, viewer),
    }


def _returned_to(row: WorkTask, names: dict[str, str]) -> dict[str, Any] | None:
    waiting = row.waiting_on or {}
    if row.assignee_bot_id or row.assignee_user_id or row.status != "waiting":
        return None
    raw = waiting.get("user_id")
    return actor_out(None, uuid.UUID(raw), names) if raw else None


def local_out(row: WorkTask, viewer: User | None) -> dict[str, Any] | None:
    held = local_dev.of(row)
    if not held or row.status not in WORK_TASK_OPEN:
        return None
    mine = viewer is not None and (
        str(viewer.id) == held["user_id"] or service.can_manage(row, viewer)
    )
    return {**{k: held[k] for k in ("user_id", "name", "at", "state")}, "can_act": mine}


def task_out(row: WorkTask, names: dict[str, str], viewer: User | None = None) -> dict[str, Any]:
    """给人看的那一层。"""
    return {
        "code": row.code,
        "title": row.title,
        "summary": row.summary,
        "status": row.status,
        "source": row.source,
        "mirror": bool(row.origin_ref),
        "platform": row.platform,
        "chat_id": row.chat_id,
        "requester_name": row.requester_name,
        "requester": actor_out(row.requester_bot_id, row.requester_user_id, names),
        "principal": actor_out(None, row.principal_user_id, names),
        "assignee": actor_out(row.assignee_bot_id, row.assignee_user_id, names),
        # 没人接、退回来了：在等谁安排（页面上不写「未指派」）。
        "returned_to": _returned_to(row, names),
        "reviewer": actor_out(None, row.reviewer_user_id, names),
        "dispatcher": bot_out(row.dispatcher_bot_id, names),
        "review_required": row.review_required,
        "priority": row.priority,
        "goal_kind": row.goal_kind,
        "delivery": row.delivery,
        # 有人把开发接到本地做：谁、到哪一步（见 local_dev）；他和能管的人能说改好了、交回。
        "local_dev": local_out(row, viewer),
        "due_at": row.due_at,
        "start_mode": row.start_mode,
        "claimed_at": row.claimed_at,
        # 人派给 AI 员工、还没被领取：页面上提示人去叫它开工。
        "needs_drive": service.needs_drive(row),
        "now": service.current_line(row, names),
        # 先定下、发给他看的不等人答（见 overview 的 asks）。
        "ask": None if service.is_notice(row) else ask_out(row, names, viewer),
        "can_manage": viewer is not None and service.can_manage(row, viewer),
        # 在等子任务：能管这件事的人可以叫 AI 员工看一下（交回它，等不等由它定）。
        "can_wake": viewer is not None
        and service.waiting_for_children(row)
        and service.can_manage(row, viewer),
        # 人暂停了：能管这件事的人在任务页上也能点「继续推进」（见 execute.drive_start）。
        "can_resume": viewer is not None
        and progress.is_paused(row)
        and service.can_manage(row, viewer),
        "related_codes": list(row.related_codes or []),
        "artifacts": list(row.artifacts or []),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "closed_at": row.closed_at,
    }


# 前后可以紧挨中文（「做T-7」），不能是别的编号的一部分。
CODE = re.compile(r"(?<![A-Za-z0-9_-])T-\d+(?!\d)")


async def linked_of(session: AsyncSession, row: WorkTask, texts: list[str]) -> dict[str, Any]:
    """页面上出现的任务编号（相关任务、上级、正文里提到的）→ 标题和状态：编号可点、旁边标状态。"""
    codes = set(row.related_codes or [])
    for text in texts:
        codes |= set(CODE.findall(text or ""))
    codes.discard(row.code)
    if not codes:
        return {}
    found = await session.execute(
        select(WorkTask.code, WorkTask.title, WorkTask.status).where(WorkTask.code.in_(codes))
    )
    return {c: {"title": t, "status": s} for c, t, s in found.all()}


# 「经过」里默认不给人看的流水：AI 员工开始/继续处理、等子任务、拆子任务（子任务表里有）、
# 计划、没人回答的自动提醒，以及子任务都有结果后接着做、子任务被接手这类自动领取。
# 页面上点「显示全部」才出来；给 AI 的纯文本版照旧全给。
_ROUTINE_KINDS = frozenset({"started", "waiting", "subtask", "plan", "ask_reminded", "patrol"})
_ROUTINE_TRIGGERS = frozenset({"resume", "subtask"})
# 拆出来问人的那种子任务（agent_tools.ask_human 写的「问王五（T-9）：……」）算里程碑。
_ASKED_PERSON = re.compile(r"问.+（T-\d+）：")


def milestone(event: WorkTaskEvent) -> bool:
    """这条经过是不是给人看的里程碑：建任务、问人与回答、进展、评论、转交、交付、完成等。"""
    if event.kind == "subtask" and _ASKED_PERSON.match(event.human_text or ""):
        return True
    if not event.human_text or event.kind in _ROUTINE_KINDS:
        return False
    return not (
        event.kind == "claimed" and (event.agent_detail or {}).get("trigger") in _ROUTINE_TRIGGERS
    )


async def subtree(session: AsyncSession, row: WorkTask) -> list[WorkTask]:
    """这件事自己和它下面各层的任务（自己排第一），按建的先后。"""
    chain = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.root_id == (row.root_id or row.id), WorkTask.id != row.id)
            .order_by(WorkTask.id)
        )
    )
    inside = {row.id}
    for item in chain:  # 子任务的 id 总比上级大：按 id 顺着走一遍就能认出整棵子树
        if item.parent_id in inside:
            inside.add(item.id)
    return [row, *(item for item in chain if item.id in inside)]


def open_asks(tree: list[WorkTask]) -> list[WorkTask]:
    """这件事自己和它下面各层还没人答的问题（问人、要不要接、待验收），按提出的先后。"""
    # `ask` 是 JSON 列，没有问题时存的是 JSON 的 null：取出来再看。
    return [
        item
        for item in tree
        if item.status in WORK_TASK_OPEN and item.ask and item.ask.get("to_user_id")
    ]


def decisions_of(tree: list[WorkTask], names: dict[str, str]) -> list[dict[str, Any]]:
    """这件事上上下下定过的事：AI 员工问过、已经答了的问题，谁、什么时候、答了什么；还有调度员
    先定下、没人改的（`notice`），写它定成了什么。"""
    out: list[dict[str, Any]] = []
    for item in tree[1:]:
        if not (progress.is_question(item) and item.status == "done"):
            continue
        notice = service.is_notice(item)
        settled = (item.ask or {})["items"] if notice else []
        out.append(
            {
                "code": item.code,
                "question": item.title.removeprefix("问："),
                "by": names.get(
                    str(item.requester_bot_id if notice else item.assignee_user_id), ""
                ),
                "at": item.closed_at,
                "answer": "；".join(f"{i['title']}：{i['decision']}" for i in settled)
                or item.summary,
                "notice": notice,
            }
        )
    return out


# 多久没动算「没在动」：排队这么久还没开始，或者上一轮结束、心跳断了这么久。
STALL_AFTER = timedelta(minutes=10)


async def stalled_of(
    session: AsyncSession, rows: list[WorkTask], now: datetime
) -> dict[int, dict[str, Any]]:
    """看着在做、其实没在动的事：任务 id → {kind, since}。

    queued：排队很久还没开始（多半是运行时离线或额度用完）；idle：上一轮已经结束、任务却还标着
    进行中；lost：正在跑的那一轮心跳断了。人盯进展时最怕的就是这三种「看着在做，其实没人在做」。
    """
    active = [r for r in rows if r.status in ("in_progress", "waiting")]
    if not active:
        return {}
    runs = await session.scalars(
        select(WorkTaskRun)
        .where(WorkTaskRun.work_task_id.in_([r.id for r in active]))
        .order_by(WorkTaskRun.id)
    )
    latest = {run.work_task_id: run for run in runs}
    live = [run.chat_task_id for run in latest.values() if run.status == "running"]
    # 只取判断用的三列：这张表的内容列是加密的，不读整行。
    turns = (
        {
            turn_id: (status, heartbeat_at, finished_at)
            for turn_id, status, heartbeat_at, finished_at in await session.execute(
                select(Task.id, Task.status, Task.heartbeat_at, Task.finished_at).where(
                    Task.id.in_(live)
                )
            )
        }
        if live
        else {}
    )
    # 说完一句、后台任务还在跑的那一轮：对话那一轮结束了，事情还在做，不算没人在做。
    background = (
        set(
            await session.scalars(
                select(BackgroundRun.origin_task_id).where(
                    BackgroundRun.origin_task_id.in_(live), BackgroundRun.state == "running"
                )
            )
        )
        if live
        else set()
    )
    out: dict[int, dict[str, Any]] = {}
    for row in active:
        kind, since = "", None
        if row.status == "waiting":
            if (row.waiting_on or {}).get("kind") == "queue":
                kind, since = "queued", row.updated_at
        else:
            run = latest.get(row.id)
            if run is None:
                continue
            turn = turns.get(run.chat_task_id)
            if run.status == "running" and run.chat_task_id in background:
                continue
            if run.status != "running":
                kind, since = "idle", run.ended_at or run.started_at
            elif turn is None or turn[0] not in ("queued", "claimed", "running"):
                kind, since = "idle", (turn[2] if turn else None) or run.started_at
            elif turn[0] == "running" and turn[1] is not None:
                kind, since = "lost", turn[1]
        if kind and since is not None and now - since >= STALL_AFTER:
            out[row.id] = {"kind": kind, "since": since}
    return out


def _step_note(child: WorkTask, kind: str, asked: list[str], names: dict[str, str]) -> str:
    """一步后面跟的那句话：做完的写结果，在等人的写等谁，还没轮到的写现状。"""
    who = names.get(str(child.assignee_user_id or child.assignee_bot_id or ""), "")
    if kind in ("done", "cancelled"):
        return child.summary if kind == "done" else ""
    if progress.shipping(child):
        return str((child.waiting_on or {}).get("human_text") or "平台正在处理")
    if kind == "running":
        return service.current_line(child, names) if child.status == "todo" else ""
    if progress.is_question(child):
        return f"等{who}回答"
    if asked:
        return f"在等{'、'.join(asked)}回答"
    if child.status == "waiting":
        return str((child.waiting_on or {}).get("human_text") or "等人处理")
    if child.status == "review":
        return "等验收"
    if child.status == "in_progress":
        return f"{who}处理中"
    return f"等{who}批准" if (child.ask or {}).get("proposal") else f"等{who}做"


async def overview(
    session: AsyncSession,
    row: WorkTask,
    children: list[WorkTask],
    tree: list[WorkTask],
    events: list[WorkTaskEvent],
    names: dict[str, str],
    viewer: User | None,
) -> dict[str, Any]:
    """任务页首屏的全貌，和群里的进展卡同一套分块：要人定的、正在做的、接下来的、已完成的、最新一句。

    分类用 `progress.step_kind`，和进展卡一致；这里给结构化的数据，时间由页面按看的人的时区画。
    """
    asks = open_asks(tree)
    if service.is_notice(row) and viewer is not None and service.can_answer(row, viewer):
        # 调度员先定下、发给他看的：这一页就是给他改的。
        # batches 引用本模块。
        from coreman.core.work_tasks import batches

        top = await session.get(WorkTask, row.root_id)
        if top is not None and not service.too_late(await batches.latest(session, top)):
            asks = [row]
    steps = [c for c in children if c.status != "shadow"]
    asked = await progress.asked_names(session, steps)
    stalled = await stalled_of(session, [row, *steps], service.now())
    # 牵头员工拆步骤时写的阶段（记在「拆出」那一笔上）：同一阶段的步骤在页面上排在一起。
    phases = {
        str((e.agent_detail or {}).get("child")): str((e.agent_detail or {}).get("phase") or "")
        for e in events
        if e.kind == "subtask"
    }
    running = [c.id for c in steps if progress.step_kind(c, asked.get(c.id, [])) == "running"]
    latest: dict[int, WorkTaskEvent] = {}
    if running:
        said = await session.scalars(
            select(WorkTaskEvent)
            .where(
                WorkTaskEvent.work_task_id.in_(running),
                WorkTaskEvent.kind == "progress",
                WorkTaskEvent.human_text != "",
            )
            .order_by(WorkTaskEvent.id)
        )
        latest = {e.work_task_id: e for e in said}
    doing: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    steps_done = steps_total = 0
    waiting_human = False
    for child in steps:
        kind = progress.step_kind(child, asked.get(child.id, []))
        question = progress.is_question(child)
        said_last = latest.get(child.id)
        item = {
            "code": child.code,
            "title": child.title.removeprefix("问：") if question else child.title,
            "status": child.status,
            "kind": kind,
            "question": question,
            "assignee": actor_out(child.assignee_bot_id, child.assignee_user_id, names),
            "since": child.claimed_at or child.created_at,
            "closed_at": child.closed_at,
            "note": said_last.human_text
            if said_last
            else _step_note(child, kind, asked.get(child.id, []), names),
            "note_at": said_last.created_at if said_last else None,
            "phase": phases.get(child.code, ""),
            # 看着在做、其实没在动：{kind: queued|idle|lost, since}，没有就是 None。
            "stalled": stalled.get(child.id) if kind == "running" else None,
        }
        if question:
            # 待答的问题画在「要人定的」里，答过的在「定过的事」里；这张清单上只留不用答了的，
            # 和点过同意、平台正在合并或发布的。
            if kind == "cancelled":
                finished.append(item)
            elif progress.shipping(child):
                waiting_human = waiting_human or kind == "waiting_human"
                doing.append(item)
            continue
        if kind == "cancelled":
            finished.append(item)
            continue
        steps_total += 1
        if kind == "done":
            steps_done += 1
            finished.append(item)
        else:
            waiting_human = waiting_human or kind == "waiting_human"
            doing.append(item)
    closed = row.status in ("done", "cancelled", "shadow")
    plan = [] if closed else await progress.plan_steps(session, row, {c.title for c in steps})
    steps_total += len(plan)
    waiting = row.waiting_on or {}
    if closed:
        state = row.status
    elif (
        asks
        or waiting_human
        or row.status == "review"
        or (row.status == "waiting" and waiting.get("kind") == "human")
        or progress.held_by_person(row)
        or (row.status == "todo" and service.needs_drive(row) and service.scheduled_at(row) is None)
    ):
        state = "need_human"
    else:
        state = "todo" if row.status == "todo" else "running"
    spoken = [e for e in events if e.kind == "progress" and e.human_text]
    return {
        "state": state,
        "stalled": stalled.get(row.id) if not closed and not doing else None,
        "steps_done": steps_done,
        "steps_total": steps_total,
        "asks": [
            {"code": a.code, "title": a.title, **(ask_out(a, names, viewer) or {})} for a in asks
        ],
        "doing": doing,
        "plan": plan,
        "done": finished,
        # 交付后的安排：请谁验收、拍板、去办、哪位员工接着做、知会谁，建成的任务带上现状。
        "aftercare": await aftercare.view(session, row),
        # 其中安排给 AI 员工、还没开工的清单：选了「以后再说」的也在，随时能改主意（见 aftercare）。
        "follow": [one.out() for one in await aftercare.unstarted(session, row)]
        if row.status == "done"
        else [],
        "decisions": decisions_of(tree, names),
        "latest": (
            {
                "text": spoken[-1].human_text,
                "at": spoken[-1].created_at,
                "actor_name": names.get(spoken[-1].actor_id or "", ""),
            }
            if spoken and not closed
            else None
        ),
    }


def event_out(e: WorkTaskEvent, names: dict[str, str]) -> dict[str, Any]:
    return {
        "id": e.id,
        "kind": e.kind,
        "actor_type": e.actor_type,
        "actor_name": names.get(e.actor_id or "", ""),
        "human_text": e.human_text,
        "agent_detail": e.agent_detail,
        "created_at": e.created_at,
        "milestone": milestone(e),
    }


async def events_before(
    session: AsyncSession, row: WorkTask, before: int, limit: int
) -> dict[str, Any]:
    """详情页往下翻时取更早的经过：编号在 before 之前的最近 limit 条，按时间正序。"""
    rows = list(
        await session.scalars(
            select(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.id < before)
            .order_by(WorkTaskEvent.id.desc())
            .limit(limit + 1)
        )
    )
    more = len(rows) > limit
    rows = rows[:limit][::-1]
    bots = {uuid.UUID(e.actor_id) for e in rows if e.actor_type == "bot" and e.actor_id}
    users = {uuid.UUID(e.actor_id) for e in rows if e.actor_type == "human" and e.actor_id}
    names = await names_of(session, bots, users)
    return {"events": [event_out(e, names) for e in rows], "events_more": more}


async def detail(session: AsyncSession, row: WorkTask, user: User | None) -> dict[str, Any]:
    """任务详情页的那份数据；user 是看的人（AI 员工读时为 None：没有「我的」视角）。"""
    events = list(
        await session.scalars(
            select(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == row.id)
            .order_by(WorkTaskEvent.id)
        )
    )
    runs = list(
        await session.scalars(
            select(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id).order_by(WorkTaskRun.id)
        )
    )
    children = list(
        await session.scalars(
            select(WorkTask).where(WorkTask.parent_id == row.id).order_by(WorkTask.id)
        )
    )
    parent = await session.get(WorkTask, row.parent_id) if row.parent_id else None
    watcher_ids = set(
        await session.scalars(
            select(WorkTaskWatcher.user_id).where(WorkTaskWatcher.work_task_id == row.id)
        )
    )
    decision = await session.get(GroupObserveDecision, row.decision_id) if row.decision_id else None
    tree = await subtree(session, row)
    bots, users = ids_of([row, *children, *open_asks(tree)])
    users |= {t.assignee_user_id for t in tree if t.assignee_user_id and progress.is_question(t)}
    bots |= {uuid.UUID(e.actor_id) for e in events if e.actor_type == "bot" and e.actor_id}
    bots |= {r.bot_id for r in runs if r.bot_id}
    users |= {uuid.UUID(e.actor_id) for e in events if e.actor_type == "human" and e.actor_id}
    users |= watcher_ids
    names = await names_of(session, bots, users)
    out = task_out(row, names, user)
    texts = [out["now"], row.summary, *(e.human_text for e in events)]
    children_out = [task_out(c, names, user) for c in children]
    texts += [c["now"] for c in children_out]
    linked = await linked_of(session, row, texts)
    if parent:
        linked[parent.code] = {"title": parent.title, "status": parent.status}
    for c in children:
        linked[c.code] = {"title": c.title, "status": c.status}
    # batches 引用本模块。
    from coreman.core.work_tasks import batches, handover

    current = await batches.latest(session, row)
    root = row if row.parent_id is None else await session.get(WorkTask, row.root_id)
    if current is not row:
        linked[current.code] = {"title": current.title, "status": current.status}
    return {
        **out,
        "linked": linked,
        # 这件事的 PR 和分支；子任务只列它自己开的。
        "prs": delivery.prs(root, "" if root is row else row.code) if root else [],
        # 按批交付的：没做完的和后来报的接着在哪件里做（最新的那一批），没有是 None。
        "continued_in": current.code if current is not row else None,
        "watching": user is not None and user.id in watcher_ids,
        "watchers": [{"id": str(i), "name": names.get(str(i), "")} for i in watcher_ids],
        "avatars": await avatars_of(
            session, users | {t.assignee_user_id for t in tree if t.assignee_user_id}
        ),
        "parent": {"code": parent.code, "title": parent.title} if parent else None,
        "children": children_out,
        # 关这件之前提示：下面还在执行的会被一并叫停、取消（见 cascade）。
        "running_descendants": [
            {"code": t.code, "title": t.title}
            for t in tree[1:]
            if row.status in WORK_TASK_OPEN and t.status == "in_progress"
        ],
        # AI 员工牵头的事转交给人时选（见 handover）：能换人的卡，和没结束的子任务、问题。
        "handover": (
            handover.out(await handover.below(session, row), names)
            if row.assignee_bot_id and row.status in WORK_TASK_OPEN
            else None
        ),
        "overview": await overview(session, row, children, tree, events, names, user),
        "events": [event_out(e, names) for e in events],
        # 给 Agent 看的那一层：页面上默认折叠，所有人都能展开。
        "agent": {
            "brief": row.brief,
            "digest": row.digest,
            "report": row.report,
            "waiting_on": row.waiting_on,
            "tier": row.tier,
            "tier_reason": row.tier_reason,
            "runs": [
                {
                    "id": r.id,
                    "bot": bot_out(r.bot_id, names),
                    "trigger": r.trigger,
                    "triggered_by": r.triggered_by,
                    "status": r.status,
                    "outcome": r.outcome,
                    "session_key": r.session_key,
                    "chat_task_id": r.chat_task_id,
                    "model": r.model,
                    "effort": r.effort,
                    "tier": r.tier,
                    "planned_model": r.planned_model,
                    "planned_effort": r.planned_effort,
                    "model_note": r.model_note,
                    "started_at": r.started_at,
                    "ended_at": r.ended_at,
                }
                for r in runs
            ],
            "decision": (
                {
                    "id": decision.id,
                    "probability": decision.probability,
                    "outcome": decision.outcome,
                    "recent_messages": (decision.state or {}).get("recent_messages") or [],
                    "dispatch": decision.dispatch,
                    "created_at": decision.created_at,
                }
                if decision is not None
                else None
            ),
        },
    }
