"""任务平台：列表、详情与人在网页上的操作。

所有登录的成员都能看，包括给 Agent 看的那一层（brief、记要、调度依据、事件细节、运行记录）。
能改任务的是发起人、代表人、执行人、验收人和平台管理员；其他成员可以评论和关注。
见 docs/superpowers/specs/2026-11-25-company-task-platform.md。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import current_user, get_session, on_page
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.routers.objects import serve
from coreman.api.security import verify_csrf
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    WORK_TASK_STATUSES,
    StoredObject,
    User,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
)
from coreman.core.logging import get_logger
from coreman.core.object_store import MAX_SIZE
from coreman.core.s3_store import S3ObjectStore
from coreman.core.systems_catalog import work_writes
from coreman.core.wecom.media import mime_for
from coreman.core.work_tasks import (
    aftercare,
    ask_report,
    attachments,
    execute,
    flow,
    handover,
    markdown,
    merge_review,
    people,
    progress,
    service,
    ship_wait,
    signal_report,
    stop,
    takeover,
    tier_report,
    tiers,
    whose,
)
from coreman.core.work_tasks import view as task_view
from coreman.core.work_tasks.service import Assignee, WorkTaskError

log = get_logger(__name__)
router = APIRouter(
    prefix="/api/admin/work-tasks", tags=["work-tasks"], dependencies=[Depends(verify_csrf)]
)


def _active(user: User) -> None:
    if user.status != "active":
        raise ApiError(403, 403, "账号未启用")


def _fail(exc: WorkTaskError) -> ApiError:
    return ApiError(exc.status, exc.status, exc.message)


_PLATFORM_ADMIN = require_roles("platform_admin")
_EMPTY_INSIDE = {"steps": 0, "steps_done": 0, "decisions": 0, "decisions_open": 0}


async def _inside(session: AsyncSession, roots: list[int]) -> dict[int, dict[str, int]]:
    """每件顶层的事下面有几步、做完几步，几个决策点、还有几个没定。"""
    out: dict[int, dict[str, int]] = {}
    if not roots:
        return out
    question = (WorkTask.brief.like("[问题]%") & WorkTask.assignee_user_id.is_not(None)).label(
        "question"
    )
    grouped = await session.execute(
        select(WorkTask.root_id, question, WorkTask.status, func.count())
        .where(
            WorkTask.root_id.in_(roots),
            WorkTask.parent_id.is_not(None),
            WorkTask.status.not_in(("shadow", "cancelled")),
        )
        .group_by(WorkTask.root_id, question, WorkTask.status)
    )
    for root_id, is_question, status, count in grouped.all():
        entry = out.setdefault(int(root_id), dict(_EMPTY_INSIDE))
        entry["decisions" if is_question else "steps"] += int(count)
        if is_question and status != "done":
            entry["decisions_open"] += int(count)
        if not is_question and status == "done":
            entry["steps_done"] += int(count)
    return out


UPCOMING_SCAN = 100
UPCOMING_MAX = 10


async def _upcoming(session: AsyncSession, user: User) -> list[dict[str, Any]]:
    """「接下来会找你」：还在进行的事里，牵头员工写的后续步骤点到了这个人名字的那几步。

    现在不用他处理，但后面会轮到他（例如「请张三同意合并」）：提前让他看到，不用等卡片来了才知道。
    按名字匹配，名字太短（一个字）的不匹配。
    """
    name = service.name_of(user)
    if len(name) < 2:
        return []
    roots = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.parent_id.is_(None),
                WorkTask.origin_ref.is_(None),
                WorkTask.status.in_(WORK_TASK_OPEN),
            )
            .order_by(WorkTask.id.desc())
            .limit(UPCOMING_SCAN)
        )
    )
    if not roots:
        return []
    plans = await session.scalars(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id.in_([r.id for r in roots]),
            WorkTaskEvent.kind == progress.PLAN_KIND,
        )
        .order_by(WorkTaskEvent.id)
    )
    latest = {event.work_task_id: event for event in plans}
    out: list[dict[str, Any]] = []
    for root in roots:
        event = latest.get(root.id)
        steps = (event.agent_detail or {}).get("steps") if event is not None else None
        if not isinstance(steps, list) or not any(name in str(step) for step in steps):
            continue
        # 已经拆成子任务的那几步不算「后面」的了。
        taken = set(
            await session.scalars(select(WorkTask.title).where(WorkTask.parent_id == root.id))
        )
        out += [
            {"code": root.code, "title": root.title, "step": str(step)}
            for step in steps
            if isinstance(step, str) and step not in taken and name in step
        ]
    return out[:UPCOMING_MAX]


def _same_cause(group: list[whose.Held]) -> dict[str, Any]:
    """卡在同一份 GitHub 令牌上的几件：`repo` 有值的是存的令牌对这个仓库没有权限，空的是还没有
    能用的令牌。"""
    return {
        "kind": ship_wait.TOKEN,
        "repo": group[0].cause.partition(":")[2],
        "tasks": [
            {"code": one.row.code, "title": one.root.title, "repos": list(one.repos)}
            for one in group
        ],
    }


@router.get("")
async def list_work_tasks(
    view: Literal["all", "needs_me", "created", "watching"] = "all",
    chat_id: str | None = None,
    status: str | None = None,
    assignee_bot_id: uuid.UUID | None = None,
    assignee_user_id: uuid.UUID | None = None,
    include_shadow: bool = True,
    scope: Literal["top", "all"] = "top",
    records: bool = False,
    unfinished: bool = False,
    local: bool = False,
    q: str | None = Query(default=None, max_length=100),
    before_id: int | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    conditions: list[Any] = []
    # 默认只列顶层的事：拆出来的步骤和问人的决策点收在所属那件事下面（点开看），不然一件事
    # 会在列表里铺开十几行。「待我处理」要看到派给我的每一件；按人、按关键词找时也不收。
    browsing = view != "needs_me" and not (q or assignee_bot_id or assignee_user_id)
    if scope == "top" and browsing:
        conditions.append(WorkTask.parent_id.is_(None))
    # 自动记下的记录（接口任务、求助）默认也不列：它们是机器之间的流水，一多就把人建的事淹没了。
    # 要看时带 records；「待我处理」、按人和按关键词找时照样列。
    if not records and browsing:
        conditions.append(WorkTask.origin_ref.is_(None))
    if unfinished:
        conditions.append(WorkTask.status.in_(WORK_TASK_OPEN))
    # 角标、这一栏和每天的汇总卡是同一个判断；同一份令牌挡住的几件只算一件。
    mine = whose.matters((await whose.held(session, user.id))[0], lambda one: one.cause)
    if view == "needs_me":
        conditions.append(WorkTask.id.in_({one.row.id for group in mine for one in group}))
    elif view == "created":
        conditions.append(service.created_by(user.id))
    elif view == "watching":
        conditions.append(service.watched_by(user.id))
    if local:
        # 我接到自己电脑上做的（含说改好了、还没结束的）：本机的 Agent 靠它找任务编号。
        conditions += takeover.held_by(user.id)
    if chat_id:
        conditions.append(WorkTask.chat_id == chat_id)
    if assignee_bot_id:
        conditions.append(WorkTask.assignee_bot_id == assignee_bot_id)
    if assignee_user_id:
        conditions.append(WorkTask.assignee_user_id == assignee_user_id)
    if not include_shadow and status != "shadow":
        conditions.append(WorkTask.status != "shadow")
    if q:
        like = f"%{q}%"
        conditions.append(
            WorkTask.code.ilike(like) | WorkTask.title.ilike(like) | WorkTask.summary.ilike(like)
        )
    stmt = select(WorkTask).where(*conditions)
    if status:
        if status not in WORK_TASK_STATUSES:
            raise ApiError(400, 400, "未知的任务状态")
        stmt = stmt.where(WorkTask.status == status)
    if before_id is not None:
        stmt = stmt.where(WorkTask.id < before_id)
    rows = list(await session.scalars(stmt.order_by(WorkTask.id.desc()).limit(limit)))
    names = await task_view.names_of(session, *task_view.ids_of(rows))
    grouped = await session.execute(
        select(WorkTask.status, func.count()).where(*conditions).group_by(WorkTask.status)
    )
    counts: dict[str, int] = {str(s): int(n) for s, n in grouped.all()}
    inside = await _inside(session, [r.id for r in rows if r.parent_id is None])
    return {
        "code": 0,
        "data": {
            "items": [
                {
                    **task_view.task_out(r, names, user),
                    "id": r.id,
                    **inside.get(r.id, _EMPTY_INSIDE),
                }
                for r in rows
            ],
            "counts": counts,
            "needs_me": len(mine),
            "same_cause": [_same_cause(group) for group in mine if len(group) > 1]
            if view == "needs_me"
            else [],
            "upcoming": await _upcoming(session, user) if view == "needs_me" else [],
        },
    }


async def _load(session: AsyncSession, code: str, *, lock: bool = False) -> WorkTask:
    stmt = select(WorkTask).where(WorkTask.code == code)
    row = await session.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise not_found("任务不存在")
    return row


@router.get("/signals")
async def work_task_signals(
    days: int = Query(default=1, ge=1, le=30),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """平台叫醒得快不快、有没有没人管的事、判断模型的新旧问法差多少（见 signal_report）。"""
    _active(user)
    return {"code": 0, "data": await signal_report.report(session, datetime.now(UTC), days)}


@router.get("/tiers")
async def work_task_tiers(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """派活时选的模型档位：各档的成本与返工，和逐件的选择、理由（见 tier_report）。"""
    _active(user)
    found = await tier_report.report(session, datetime.now(UTC), days)
    return {
        "code": 0,
        "data": {**found, "mode": await tiers.mode(request.app.state.settings_store)},
    }


@router.get("/asks")
async def work_task_asks(
    days: int = Query(default=30, ge=1, le=365),
    _: User = Depends(_PLATFORM_ADMIN),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """AI 员工问人的问题：推荐采纳率、先定了又被改的比例、多久答复（见 ask_report）。只读。"""
    return {"code": 0, "data": await ask_report.report(session, datetime.now(UTC), days)}


@router.get("/stats")
async def work_task_stats(
    days: int = Query(default=30, ge=1, le=365),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """运营统计：积压、各来源处理时长、平均交接次数、AI 员工一次验收通过率。"""
    _active(user)
    since = datetime.now(UTC) - timedelta(days=days)
    open_rows = (
        await session.execute(
            select(
                WorkTask.assignee_bot_id,
                WorkTask.assignee_user_id,
                func.count(),
                func.count().filter(WorkTask.due_at < func.now()),
            )
            # 积压只算人和 AI 员工手上的事：自动记下的接口任务、求助记录不算，免得把数字拉歪。
            .where(WorkTask.status.in_(WORK_TASK_OPEN), WorkTask.origin_ref.is_(None))
            .group_by(WorkTask.assignee_bot_id, WorkTask.assignee_user_id)
            .order_by(func.count().desc())
            .limit(20)
        )
    ).all()
    names = await task_view.names_of(
        session,
        {b for b, _, _, _ in open_rows if b},
        {u for _, u, _, _ in open_rows if u},
    )
    backlog = [
        {
            "assignee": task_view.actor_out(bot_id, user_id, names),
            "open": int(n),
            "overdue": int(overdue),
        }
        for bot_id, user_id, n, overdue in open_rows
    ]
    hours = func.extract("epoch", WorkTask.closed_at - WorkTask.created_at) / 3600
    by_source = (
        await session.execute(
            select(
                WorkTask.source,
                func.count(),
                func.count().filter(WorkTask.status == "done"),
                func.avg(hours).filter(WorkTask.status == "done"),
            )
            .where(WorkTask.created_at >= since, WorkTask.status != "shadow")
            .group_by(WorkTask.source)
        )
    ).all()
    closed = int(
        await session.scalar(
            select(func.count())
            .select_from(WorkTask)
            .where(
                WorkTask.closed_at >= since,
                WorkTask.status == "done",
                WorkTask.origin_ref.is_(None),
            )
        )
        or 0
    )
    handoffs = int(
        await session.scalar(
            select(func.count())
            .select_from(WorkTaskEvent)
            .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
            .where(
                WorkTaskEvent.kind == "handoff",
                # 原来没人接的是首次指派，不算交接。
                func.coalesce(WorkTaskEvent.agent_detail["from"].astext, "") != service.UNASSIGNED,
                func.coalesce(WorkTaskEvent.agent_detail["from_bot"].astext, "-") != "",
                WorkTask.closed_at >= since,
                WorkTask.status == "done",
            )
        )
        or 0
    )
    reviewed = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.kind.in_(("review_pass", "review_reject")),
        WorkTaskEvent.created_at >= since,
    )
    rejected = select(WorkTaskEvent.work_task_id).where(WorkTaskEvent.kind == "review_reject")
    agent_reviewed = int(
        await session.scalar(
            select(func.count())
            .select_from(WorkTask)
            .where(WorkTask.id.in_(reviewed), WorkTask.assignee_bot_id.is_not(None))
        )
        or 0
    )
    agent_first_pass = int(
        await session.scalar(
            select(func.count())
            .select_from(WorkTask)
            .where(
                WorkTask.id.in_(reviewed),
                WorkTask.assignee_bot_id.is_not(None),
                WorkTask.id.not_in(rejected),
            )
        )
        or 0
    )
    return {
        "code": 0,
        "data": {
            "days": days,
            "backlog": backlog,
            "by_source": [
                {
                    "source": source,
                    # 自动记下的记录（接口任务、求助）：页面上和人建的事分开列。
                    "record": source in ("api", "collaboration"),
                    "created": int(total),
                    "done": int(done),
                    "avg_hours": round(float(avg), 1) if avg is not None else None,
                }
                for source, total, done, avg in by_source
            ],
            "handoffs_per_task": round(handoffs / closed, 2) if closed else None,
            "agent_first_pass_rate": (
                round(agent_first_pass / agent_reviewed, 3) if agent_reviewed else None
            ),
            "agent_reviewed": agent_reviewed,
        },
    }


@router.get("/{code}", response_model=None)
async def get_work_task(
    code: str,
    format: Literal["json", "md"] = Query("json"),
    after_event: int | None = Query(None, ge=0),
    events_limit: int | None = Query(None, ge=1, le=1000),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any] | PlainTextResponse:
    _active(user)
    row = await _load(session, code)
    data = await task_view.detail(session, row, user)
    if format == "md":
        # 给 AI 读的纯文本：没有页面样式和按钮，只有内容。
        return PlainTextResponse(markdown.render(data), media_type="text/markdown; charset=utf-8")
    if after_event is not None:
        # 详情页定时刷新用：经过只追加不改，只回传这之后的几条，其余字段照旧全量。
        # 长任务的经过可达上千条、几百 KB，每 15 秒全量回传会把慢网络堵住。
        data["events"] = [e for e in data["events"] if e["id"] > after_event]
        data["events_after"] = after_event
    elif events_limit is not None and len(data["events"]) > events_limit:
        # 详情页首屏只要最近的一段经过，更早的往下翻时按 /events 分页取。
        data["events"] = data["events"][-events_limit:]
        data["events_more"] = True
    return {"code": 0, "data": data}


@router.get("/{code}/events", response_model=None)
async def work_task_events(
    code: str,
    before: int = Query(ge=1),
    limit: int = Query(default=200, ge=1, le=1000),
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """更早的经过：编号在 before 之前的最近 limit 条；events_more 表示再往前还有。"""
    _active(user)
    row = await _load(session, code)
    return {"code": 0, "data": await task_view.events_before(session, row, before, limit)}


# ---- 操作 ----------------------------------------------------------------------------------


class AssigneeIn(BaseModel):
    type: Literal["human", "bot"]
    id: uuid.UUID

    def value(self) -> Assignee:
        return Assignee(self.type, self.id)


class CreateIn(BaseModel):
    title: str = Field(max_length=200)
    summary: str = Field(default="", max_length=500)
    brief: str = Field(default="", max_length=service.BRIEF_MAX)
    assignee: AssigneeIn | None = None
    reviewer_user_id: uuid.UUID | None = None
    review_required: bool | None = None
    priority: str = "normal"
    due_at: AwareDatetime | None = None
    # 交给 AI 员工时建好就开工（以建的人的身份）；默认不开，等人叫或定时领取。
    start: bool = False


class AssignIn(BaseModel):
    assignee: AssigneeIn
    note: str = Field(default="", max_length=service.BRIEF_MAX)
    review_required: bool | None = None
    # 交给 AI 员工时马上开工（以转交的人的身份）。
    start: bool = False
    # AI 员工牵头的事转交给人（见 handover）：只换个人点卡，还是整件事由他负责、AI 停下；
    # 不给时有待答的卡就只换点卡的人。
    mode: Literal["card", "whole"] | None = None
    # 整件事由他负责时，没结束的子任务停掉还是继续。
    children: Literal["stop", "keep"] | None = None
    # 有几张卡在等人时换哪一张（那件任务的编号）。
    card: str = Field(default="", max_length=20)


class AnswerIn(BaseModel):
    ask_id: str = Field(max_length=64)
    option: str = Field(max_length=64)
    text: str = Field(default="", max_length=service.ANSWER_MAX)
    # 逐条答复：条目 key → 选项 key、备注。
    picks: dict[str, str] = Field(default_factory=dict, max_length=service.ITEMS_MAX)
    notes: dict[str, str] = Field(default_factory=dict, max_length=service.ITEMS_MAX)
    # 转给别人、改派：交给谁。
    assignee: AssigneeIn | None = None


class FollowUpsIn(BaseModel):
    # 清单上每条选了什么（key → do / skip / later）；没写的算做。
    picks: dict[str, Literal["do", "skip", "later"]] = Field(default_factory=dict, max_length=50)


class TextIn(BaseModel):
    text: str = Field(default="", max_length=service.COMMENT_MAX)


class UpdateIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    summary: str | None = Field(default=None, max_length=500)
    brief: str | None = Field(default=None, max_length=service.BRIEF_MAX)
    priority: str | None = None
    due_at: AwareDatetime | None = None
    reviewer_user_id: uuid.UUID | None = None
    review_required: bool | None = None


class ReadyIn(BaseModel):
    text: str = Field(default="", max_length=takeover.NOTE_MAX)
    # 标题和分支名都没写编号、没能自动关联的 PR。
    prs: list[str] = Field(default_factory=list, max_length=takeover.PRS_MAX)


class ReturnIn(BaseModel):
    text: str = Field(default="", max_length=takeover.NOTE_MAX)


class WatchIn(BaseModel):
    on: bool = True


async def _done(
    session: AsyncSession, row: WorkTask, user: User, *, start_error: str = ""
) -> dict[str, Any]:
    await session.flush()
    await session.commit()
    row = await _load(session, row.code)
    data = await task_view.detail(session, row, user)
    if start_error:
        # 选了现在开工但没开成：任务照样建好、派好了，页面上提示原因。
        data["start_error"] = start_error
    return {"code": 0, "data": data}


async def _act(
    request: Request,
    session: AsyncSession,
    user: User,
    code: str,
    op: Callable[[WorkTask], Awaitable[Any]],
    *,
    stops: bool = False,
) -> dict[str, Any]:
    """改一个任务：锁行、执行、同步飞书卡片（问题变了收旧发新，完成取消通知相关的人）。

    `op` 返回字符串时是「选了现在开工但没开成」的原因，随结果带回页面。`stops`：会停掉在跑的
    几轮、动到下面的子任务：先锁回合，再由下往上锁任务，和一轮收尾、点卡同一个顺序。
    """
    _active(user)
    if stops:
        await stop.lock_turns(session, code)
        await handover.lock_below(session, code)
    row = await _load(session, code, lock=True)
    before_ask, before_status = row.ask, row.status
    try:
        result = await op(row)
    except WorkTaskError as exc:
        raise _fail(exc) from exc
    await flow.settle(
        session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=user.id,
        base_url=request.app.state.settings.public_base_url,
    )
    return await _done(session, row, user, start_error=result if isinstance(result, str) else "")


@router.post("")
async def create_work_task(
    body: CreateIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    try:
        row = await service.create(
            session,
            user,
            title=body.title,
            summary=body.summary,
            brief=body.brief,
            assignee=body.assignee.value() if body.assignee else None,
            reviewer_user_id=body.reviewer_user_id,
            review_required=body.review_required,
            priority=body.priority,
            due_at=body.due_at,
        )
    except WorkTaskError as exc:
        raise _fail(exc) from exc
    start_error = await execute.start_now(session, row, user) if body.start else ""
    await flow.settle(
        session,
        row,
        before_ask=None,
        before_status="",
        actor_id=user.id,
        base_url=request.app.state.settings.public_base_url,
    )
    return await _done(session, row, user, start_error=start_error)


@router.post("/{code}/assign")
async def assign_work_task(
    code: str,
    body: AssignIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def op(row: WorkTask) -> str:
        await handover.hand_over(
            session,
            row,
            user,
            body.assignee.value(),
            note=body.note,
            review_required=body.review_required,
            mode=body.mode,
            children=body.children,
            card=body.card,
            base_url=request.app.state.settings.public_base_url,
        )
        return await execute.start_now(session, row, user) if body.start else ""

    return await _act(request, session, user, code, op, stops=True)


@router.post("/{code}/start")
async def start_work_task(
    code: str,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """在任务页上叫 AI 员工开工或接着做：和在飞书里对它说「做 编号」一样，以点的人的身份做。"""

    async def op(row: WorkTask) -> None:
        await execute.drive_start(session, row, user)

    return await _act(request, session, user, code, op)


@router.post("/{code}/take")
async def take_work_task(
    code: str,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """在自己电脑上做这件事的开发，AI 员工继续管验收和复测（见 takeover）。"""
    base_url = request.app.state.settings.public_base_url
    return await _act(
        request,
        session,
        user,
        code,
        lambda row: takeover.take(session, row, user, base_url),
        stops=True,
    )


@router.post("/{code}/ready")
async def ready_work_task(
    code: str,
    body: ReadyIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """本地这一轮改好了：叫 AI 员工安排复测、验收。"""
    _active(user)
    try:
        urls = takeover.pr_urls(body.prs)
    except WorkTaskError as exc:
        raise _fail(exc) from exc
    # 先读 GitHub 再锁任务。
    prs = [(url, await merge_review.read(url)) for url in urls]
    return await _act(
        request,
        session,
        user,
        code,
        lambda row: takeover.ready(session, row, user, body.text, prs),
    )


@router.post("/{code}/return")
async def return_work_task(
    code: str,
    body: ReturnIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """不在本地做了，开发交回 AI 员工。"""
    return await _act(
        request,
        session,
        user,
        code,
        lambda row: takeover.give_back(session, row, user, body.text),
    )


@router.post("/{code}/start-follow-ups")
async def start_follow_ups(
    code: str,
    request: Request,
    body: FollowUpsIn | None = None,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """交付后安排给 AI 员工、还没开工的按选的办：和飞书结果卡上的清单一样，不带内容就全部开工。"""
    picks = body.picks if body is not None else {}

    async def op(row: WorkTask) -> None:
        if not service.can_manage(row, user):
            raise WorkTaskError(403, "只有发起人、代表人、执行人、验收人或管理员能这样做")
        if row.status != "done" or not await aftercare.start_all(session, row, user, picks=picks):
            raise WorkTaskError(409, "没有还没开工的安排了，请刷新")

    return await _act(request, session, user, code, op)


@router.post("/{code}/answer")
async def answer_work_task(
    code: str,
    body: AnswerIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _act(
        request,
        session,
        user,
        code,
        lambda row: execute.answer(
            session,
            row,
            user,
            ask_id=body.ask_id,
            option=body.option,
            text=body.text,
            channel="web" if on_page(request) else "api",
            picks=body.picks,
            notes=body.notes,
            assignee=body.assignee.value() if body.assignee else None,
        ),
    )


@router.post("/{code}/comment")
async def comment_work_task(
    code: str,
    body: TextIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def op(row: WorkTask) -> None:
        await service.comment(session, row, user, body.text)
        # AI 员工停下来等人（卡住、等确认）时，补的话直接交回它接着做：补话的人是触发人，
        # 以他的身份做（谁叫开工就以谁的身份做）。在等子任务时，能管这件事的人补的话也交回它。
        # 员工在自己这一轮里用他登录过的命令行写的进展，不把自己再叫起来。
        text = body.text.strip()
        own = not on_page(request) and await people.by_itself(session, [row], user)
        if own or not await execute.resume(session, row, user, text):
            # 被等的子任务上，代表人、验收人或接手的人补的话：交回在等它的调度员。
            await execute.tell_parent(session, row, user, text)

    return await _act(request, session, user, code, op)


@router.post("/{code}/complete")
async def complete_work_task(
    code: str,
    body: TextIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _act(
        request, session, user, code, lambda row: service.complete(session, row, user, body.text)
    )


@router.post("/{code}/cancel")
async def cancel_work_task(
    code: str,
    body: TextIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await _act(
        request,
        session,
        user,
        code,
        lambda row: service.cancel(
            session, row, user, body.text, request.app.state.settings.public_base_url
        ),
        stops=True,
    )


@router.post("/{code}/reopen")
async def reopen_work_task(
    code: str,
    body: TextIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def op(row: WorkTask) -> str:
        await service.reopen(session, row, user, body.text)
        return await people.reopened(session, row, user, body.text)

    return await _act(request, session, user, code, op)


@router.patch("/{code}")
async def update_work_task(
    code: str,
    body: UpdateIn,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    async def op(row: WorkTask) -> None:
        was = people.stated(row)
        await service.update(session, row, user, fields=body.model_dump(exclude_unset=True))
        await people.edited(session, row, user, was, on_page=on_page(request))

    return await _act(request, session, user, code, op)


@router.post("/{code}/watch")
async def watch_work_task(
    code: str,
    body: WatchIn,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    row = await _load(session, code)
    await service.watch(session, row, user, body.on)
    return await _done(session, row, user)


@router.get("/{code}/writes")
async def list_writes(
    code: str,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """这件事里等本人确认的写操作全文：群里的确认卡只写摘要。别人（管理员也一样）看不到。"""
    _active(user)
    row = await _load(session, code)
    cipher = request.app.state.cipher
    return {
        "code": 0,
        "data": await work_writes.full_text(session, cipher, row, user, datetime.now(UTC)),
    }


# ---- 附件 ----------------------------------------------------------------------------------

UPLOAD_CHUNK = 1024 * 1024


@router.get("/{code}/attachments")
async def list_attachments(
    code: str,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    root = await attachments.root_of(session, await _load(session, code))
    rows = await attachments.listed(session, root.id)
    return {
        "code": 0,
        "data": [
            {**attachments.brief(a), "can_delete": attachments.can_remove(root, a, user)}
            for a in rows
        ],
    }


@router.get("/{code}/attachments/{attachment_id}/download", response_model=None)
async def download_attachment(
    code: str,
    attachment_id: int,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    _active(user)
    root = await attachments.root_of(session, await _load(session, code))
    found = await session.get(WorkTaskAttachment, attachment_id)
    stored = await session.get(StoredObject, found.object_id) if found else None
    if found is None or found.work_task_id != root.id or stored is None:
        raise not_found("附件不存在")
    return await serve(request.app.state.settings, stored)


@router.get("/{code}/attachments/{attachment_id}/thumbnail", response_model=None)
async def attachment_thumbnail(
    code: str,
    attachment_id: int,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """图片附件的缩略图：由 OSS 缩成小图，页面不用为了缩略图拉整张原图。"""
    _active(user)
    root = await attachments.root_of(session, await _load(session, code))
    found = await session.get(WorkTaskAttachment, attachment_id)
    stored = await session.get(StoredObject, found.object_id) if found else None
    if found is None or found.work_task_id != root.id or stored is None:
        raise not_found("附件不存在")
    if stored.backend != "s3":
        raise ApiError(415, 415, "该附件没有缩略图")
    try:
        data = await S3ObjectStore(request.app.state.settings).thumbnail(stored)
    except Exception as exc:
        # 页面会退回取原图，这里只记一笔，便于看出 OSS 图片处理是否可用。
        log.warning("attachment_thumbnail_failed", attachment_id=attachment_id, error=repr(exc))
        raise ApiError(415, 415, "无法生成缩略图") from None
    return Response(
        data,
        media_type="image/webp",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/{code}/attachments/{attachment_id}")
async def delete_attachment(
    code: str,
    attachment_id: int,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    root = await attachments.root_of(session, await _load(session, code))
    root = await _load(session, root.code, lock=True)
    found = await session.get(WorkTaskAttachment, attachment_id)
    if found is None or found.work_task_id != root.id:
        raise not_found("附件不存在")
    try:
        await attachments.remove(session, root, found, user, datetime.now(UTC))
    except WorkTaskError as exc:
        raise _fail(exc) from exc
    await session.commit()
    return {"code": 0, "data": None}


@router.post("/{code}/attachments")
async def upload_attachment(
    code: str,
    file: UploadFile,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    _active(user)
    root = await attachments.root_of(session, await _load(session, code))
    root = await _load(session, root.code, lock=True)
    parts: list[bytes] = []
    taken = 0
    while chunk := await file.read(UPLOAD_CHUNK):
        taken += len(chunk)
        if taken > MAX_SIZE:
            raise ApiError(413, 413, f"单个文件不能超过 {MAX_SIZE // 1024 // 1024}MB")
        parts.append(chunk)
    name = file.filename or "file"
    had = {item.id for item in await attachments.listed(session, root.id)}
    try:
        row = await attachments.add(
            session,
            request.app.state.settings,
            root,
            b"".join(parts),
            filename=name,
            content_type=file.content_type or mime_for(name),
            source="web",
            user_id=user.id,
            by_name=service.name_of(user),
        )
    except WorkTaskError as exc:
        raise _fail(exc) from exc
    root_id, added = root.id, attachments.brief(row)
    new = row.id not in had  # 同样内容的传过了，不用再叫一遍
    await session.commit()
    if new:
        await people.attached(
            session,
            root_id,
            code,
            user,
            added["filename"],
            base_url=request.app.state.settings.public_base_url,
            on_page=on_page(request),
        )
    return {"code": 0, "data": added}
