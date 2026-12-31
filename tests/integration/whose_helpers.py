"""「待我处理」里有哪些（见 core.work_tasks.whose）。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask
from coreman.core.work_tasks import whose


async def needs(session: AsyncSession, user: User) -> list[WorkTask]:
    found, _ = await whose.held(session, user.id)
    return [one.row for one in found]
