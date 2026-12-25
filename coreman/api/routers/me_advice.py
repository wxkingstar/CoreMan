"""「给我的建议」：本人请求、查看自己的使用建议。只对本人在管理台里的登录开放，管理员也看不到别人的。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.errors import ApiError
from coreman.api.routers.feishu_personal import interactive_user
from coreman.api.routers.me_assistant_common import DEPENDENCIES
from coreman.core import usage_advice
from coreman.core.db.models import UsageAdvice, User
from coreman.core.timeutils import aware_utc, utcnow

router = APIRouter(prefix="/api/me/advice", tags=["me-advice"], dependencies=DEPENDENCIES)
OPEN = ("pending", "running")


async def _state(session: AsyncSession, actor: User) -> dict[str, Any]:
    mine = (
        select(UsageAdvice).where(UsageAdvice.user_id == actor.id).order_by(UsageAdvice.id.desc())
    )
    last = await session.scalar(mine.limit(1))
    done = await session.scalar(mine.where(UsageAdvice.status == "done").limit(1))
    now = utcnow()
    next_at = None
    if done is not None and done.finished_at is not None:
        next_at = aware_utc(done.finished_at) + usage_advice.COOLDOWN
    return {
        "days": usage_advice.DAYS,
        "min_messages": usage_advice.MIN_MESSAGES,
        "enough": await usage_advice.enough(session, actor.id, now),
        "notify": await usage_advice.channel(session, actor.id) is not None,
        "status": last.status if last else None,
        "error": last.error if last else None,
        "next_at": next_at if next_at and next_at > now else None,
        "advice": (
            {
                "report": done.report,
                "stats": done.stats,
                "finished_at": done.finished_at,
                "since": aware_utc(done.created_at) - timedelta(days=usage_advice.DAYS),
                "until": done.created_at,
            }
            if done
            else None
        ),
    }


@router.get("")
async def show(
    actor: User = Depends(interactive_user), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    return {"code": 0, "data": await _state(session, actor)}


@router.post("", status_code=202)
async def request(
    actor: User = Depends(interactive_user), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """排一份新的；已经在生成时直接返回当前状态。"""
    user_id = actor.id
    state = await _state(session, actor)
    if state["status"] in OPEN:
        return {"code": 0, "data": state}
    if state["next_at"] is not None:
        raise ApiError(409, 409, "24 小时内只能生成一次", [{"type": "cooldown"}])
    if not state["enough"]:
        raise ApiError(409, 409, "最近的对话太少，还看不出使用习惯", [{"type": "not_enough"}])
    session.add(UsageAdvice(user_id=user_id))
    try:
        await session.commit()
    except IntegrityError:
        # 同时点了两次：另一次已经排上了。
        await session.rollback()
        actor = await session.get_one(User, user_id)
    return {"code": 0, "data": await _state(session, actor)}
