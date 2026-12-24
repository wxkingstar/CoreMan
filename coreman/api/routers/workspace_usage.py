"""工作目录的占用与换走之后留下的旧副本。

- `POST /api/infra/workspaces/usage`：节点用实例令牌上报各员工目录的占用（`workspaces`）和带
  员工标记却不在本实例分配里的目录（`strays`，不带这个字段表示这次没查）。
- `POST /api/infra/workspaces/closed-tasks`：节点问一批任务号里哪些任务已经关闭、什么时候关的，
  清理任务目录时用（`runtime_daemon/housekeeping.py`）。
- `GET /api/admin/bots/{bot_id}/workspace/usage`：员工管理员看当前目录的占用、换机提醒和这位员工
  留在各节点上的旧副本。
- `GET /api/admin/workspace-usage`、`/api/admin/workspace-copies`：平台管理员看全部员工的占用、
  全部旧副本；待确认的旧副本要在这里确认才会按期限瘦身、删除。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, current_user, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.permissions import require_roles
from coreman.api.routers.bot_workspace import require_admin
from coreman.api.routers.infra_relay import ReportTarget, target
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.bots import stale_copies, workspace_usage
from coreman.core.db.models import RelayServer, User, WorkspaceCopy, WorkTask
from coreman.core.knowledge.memory import working_dir
from coreman.core.timeutils import utcnow

router = APIRouter(tags=["workspace-usage"])
# 工作目录占用与旧副本清理：AI 委员会与平台管理员都能看、能确认。
MANAGERS = require_roles("ai_committee", "platform_admin")
# 一个数不会超过它（EB 级），挡住乱填的。
HUGE = 2**60
Count = Field(default=0, ge=0, le=HUGE)


class StaleTree(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    idle_days: int = Field(ge=0, le=100000)
    bytes: int = Field(ge=0, le=HUGE)


class Worktrees(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Count
    stale: int = Count
    stale_bytes: int = Count
    items: list[StaleTree] = Field(default_factory=list, max_length=20)


class Disk(BaseModel):
    model_config = ConfigDict(extra="forbid")
    total: int | None = Field(default=None, ge=0, le=HUGE)
    free: int | None = Field(default=None, ge=0, le=HUGE)


class UsageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    working_dir: str = Field(min_length=1, max_length=500)
    bytes: int = Count
    files: int = Count
    parts: dict[str, int] = Field(default_factory=dict, max_length=12)
    transfer_files: int = Count
    transfer_bytes: int = Count
    worktrees: Worktrees = Field(default_factory=Worktrees)
    partial: bool = False
    disk: Disk = Field(default_factory=Disk)


class StrayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    working_dir: str = Field(min_length=1, max_length=500)
    bot_id: uuid.UUID
    bytes: int | None = Field(default=None, ge=0, le=HUGE)


class ReportIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    workspaces: list[UsageIn] = Field(default_factory=list, max_length=50)
    strays: list[StrayIn] | None = Field(default=None, max_length=2000)


class ClosedTasksIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    numbers: list[Annotated[int, Field(ge=0, le=10**12)]] = Field(max_length=500)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 员工离开这份目录的时刻；不给按现在算（7 天后瘦身、30 天后删除）。
    left_at: datetime | None = None


def directory(raw: str) -> str:
    try:
        return working_dir(raw)
    except ValueError:
        raise ApiError(422, 422, "工作目录无效") from None


@router.post("/api/infra/workspaces/usage")
async def report(
    body: ReportIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    # 只给节点用：API 客户端的权限不能顺带改占用和旧副本的登记。
    if not request.headers.get("Authorization", "").startswith("Bearer "):
        raise ApiError(401, 401, "需要实例令牌")
    relay = await target(request, body, session)
    items = [
        {**item.model_dump(), "working_dir": directory(item.working_dir)}
        for item in body.workspaces
    ]
    stored = await workspace_usage.store(session, relay, items, utcnow())
    if body.strays is not None:
        await stale_copies.report_found(
            session,
            relay,
            [
                {"working_dir": directory(s.working_dir), "bot_id": s.bot_id, "bytes": s.bytes}
                for s in body.strays
            ],
        )
    await session.commit()
    return {"code": 0, "data": {"stored": stored}}


@router.post("/api/infra/workspaces/closed-tasks")
async def closed_tasks(
    body: ClosedTasksIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    if not request.headers.get("Authorization", "").startswith("Bearer "):
        raise ApiError(401, 401, "需要实例令牌")
    await target(request, body, session)
    rows = await session.execute(
        select(WorkTask.code, WorkTask.closed_at).where(
            WorkTask.code.in_([f"T-{number}" for number in body.numbers]),
            WorkTask.status.in_(("done", "cancelled")),
            WorkTask.closed_at.is_not(None),
        )
    )
    closed = {code.removeprefix("T-"): closed_at.timestamp() for code, closed_at in rows}
    return {"code": 0, "data": {"closed": closed}}


@router.get("/api/admin/bots/{bot_id}/workspace/usage")
async def bot_usage(
    bot_id: uuid.UUID,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    bot = await require_admin(session, bot_id, user)
    return {
        "code": 0,
        "data": {
            "usage": await workspace_usage.of_bot(session, bot),
            "limits": workspace_usage.LIMITS,
            "copies": await stale_copies.listing(session, bot.id),
        },
    }


@router.get("/api/admin/workspace-usage", dependencies=[Depends(MANAGERS)])
async def fleet_usage(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    return {
        "code": 0,
        "data": {
            "items": await workspace_usage.fleet(session),
            "limits": workspace_usage.LIMITS,
        },
    }


@router.get("/api/admin/workspace-copies", dependencies=[Depends(MANAGERS)])
async def copies(session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    return {
        "code": 0,
        "data": {
            "items": await stale_copies.listing(session),
            "enabled": await stale_copies.enabled(session),
            "slim_after_days": stale_copies.SLIM_AFTER.days,
            "remove_after_days": stale_copies.REMOVE_AFTER.days,
        },
    }


async def copy_row(session: AsyncSession, identity: uuid.UUID) -> WorkspaceCopy:
    row = await session.scalar(
        select(WorkspaceCopy).where(WorkspaceCopy.id == identity).with_for_update()
    )
    if row is None:
        raise not_found("旧副本登记不存在")
    return row


@router.post("/api/admin/workspace-copies/{identity}/confirm", dependencies=[Depends(verify_csrf)])
async def confirm_copy(
    identity: uuid.UUID,
    body: ConfirmIn,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """确认一份待确认的旧副本可以清理（或改已登记的离开时间）。"""
    row = await copy_row(session, identity)
    now = utcnow()
    # 没带走文件的从确认这一刻算：里面可能有要找回来的改动，不能一确认就到期。
    since = None if row.error_code == stale_copies.UNCOPIED else row.left_at
    left = body.left_at or since or now
    if left > now:
        raise ApiError(422, 422, "离开时间不能在将来")
    relay = await session.get(RelayServer, row.relay_server_id)
    if relay is not None and await stale_copies.occupied(session, relay, row.working_dir):
        raise ApiError(409, 409, "这份目录现在有员工在用，不是旧副本")
    stale_copies.confirm(row, left_at=left, now=now)
    await record_audit(
        session,
        action="workspace_copy.confirm",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(row.bot_id),
        diff={"working_dir": row.working_dir, "left_at": left.isoformat()},
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": {"id": str(row.id), "stage": row.stage, "left_at": row.left_at}}


@router.delete("/api/admin/workspace-copies/{identity}", dependencies=[Depends(verify_csrf)])
async def drop_copy(
    identity: uuid.UUID,
    request: Request,
    user: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """撤掉一条登记：目录原样留在节点上，平台不再清理它，也不再护着它（员工把文件复制换过来时会
    盖掉）。节点下次上报时会重新列为待确认。"""
    row = await copy_row(session, identity)
    await record_audit(
        session,
        action="workspace_copy.drop",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(row.bot_id),
        diff={"working_dir": row.working_dir, "stage": row.stage},
        ip=client_ip(request),
    )
    await session.delete(row)
    await session.commit()
    return {"code": 0, "data": {"id": str(identity)}}
