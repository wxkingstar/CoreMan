"""重新分配运行时：平台管理员与 AI 委员会在运行时页面发起（与迁出节点同一组角色）。

怎么算、怎么排作业都在 `coreman.core.bots.rebalance`；这里只做入口：`GET` 算出方案（只读，
什么都不改），`POST /apply` 把人勾选的几位员工各排一个切换作业（与管理台手动切换同一种作业），
进度看各自的切换作业。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.bots import rebalance
from coreman.core.db.models import User

router = APIRouter(prefix="/api/admin/runtime-rebalance", dependencies=[Depends(verify_csrf)])
MANAGERS = require_roles("ai_committee", "platform_admin")


@router.get("")
async def plan(
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """按各账号的剩余额度和员工最近 7 天的用量算出分配方案：每个账号方案前后的预计用量，每位
    员工留在原处还是换到哪（带换过去用的模型和原因）。只读。"""
    result = await rebalance.plan(session, actor, datetime.now(UTC))
    return {"code": 0, "data": result.as_json()}


class MoveIn(BaseModel):
    bot_id: uuid.UUID
    # 方案里员工的原处：员工已经不在这里时跳过（方案算完之后它被换过了）。
    from_relay_id: uuid.UUID
    to_relay_id: uuid.UUID
    # 换过去用的模型；目标不提供时按管理台的规则（原模型能用就不变，不能用就用默认模型）。
    model: str | None = Field(default=None, max_length=200)


class ApplyIn(BaseModel):
    moves: list[MoveIn] = Field(min_length=1, max_length=200)


@router.post("/apply")
async def apply(
    body: ApplyIn,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """把选中的员工各排一个切换作业。逐个员工各用各的短事务，返回每位员工的结论。"""
    actor_id, login = actor.id, actor.login_name
    # 下面逐个员工各开各的短事务，不占着这个请求的事务。
    await session.commit()
    seen: set[uuid.UUID] = set()
    moves = []
    for m in body.moves:
        if m.bot_id in seen:
            continue
        seen.add(m.bot_id)
        moves.append(rebalance.Move(m.bot_id, m.from_relay_id, m.to_relay_id, m.model))
    results = await rebalance.queue(
        request.app.state.session_factory, moves=moves, actor_id=actor_id, ip=client_ip(request)
    )
    queued = [r for r in results if r.status == "queued"]
    if queued:
        await record_audit(
            session,
            action="runtime.rebalance",
            actor_id=actor_id,
            actor_login=login,
            target_type="runtime_rebalance",
            target_id=None,
            diff={"queued": [None, len(queued)], "bots": [None, [str(r.bot_id) for r in queued]]},
            ip=client_ip(request),
        )
        await session.commit()
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    return {"code": 0, "data": {"items": [r.as_json() for r in results], "counts": counts}}
