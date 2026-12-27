"""AI 员工互助：巡检结掉一次过期的身份核验时，别处刚好重新发起了一次，新的那次不能被盖掉。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from coreman.core.chat import bot_collaboration as service
from coreman.core.chat.collaboration_setup import fingerprint
from coreman.core.db.models import BotCollaboration, BotCollaborationRoute, RuntimeNode
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_bot_collaboration import setup


async def test_a_new_identity_check_survives_the_patrol_closing_the_old_one(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    source, target, actor, route, _, row = await setup(db_session)
    # 节点在线、双方凭证没变、发起人还在：旧的那次只是到点没核上。
    await db_session.execute(update(RuntimeNode).values(heartbeat_at=now))
    check = {
        "status": "pending",
        "runtime_request": True,
        "reason": None,
        "actor_id": str(actor.id),
        "source_fingerprint": fingerprint(source),
        "target_fingerprint": fingerprint(target),
    }
    route.setup = {
        **check,
        "probe_id": "old",
        "expires_at": (now - timedelta(minutes=1)).isoformat(),
    }
    row.status = "waiting_identity"
    await db_session.commit()
    renewed = {
        **check,
        "probe_id": "new",
        "expires_at": (now + timedelta(minutes=1)).isoformat(),
    }

    async def patrol(session: AsyncSession) -> str:
        try:
            await service.tick(session, now)
        except StaleDataError:
            # 巡检这一轮作废，下一轮按新的状态重新判断。
            await session.rollback()
            return "retry"
        return "done"

    async with uncommitted(db_engine) as first:
        held = await first.get(BotCollaborationRoute, route.id)
        assert held is not None
        held.setup = renewed
        await first.flush()
        outcome, waited = await alongside(db_engine, first, patrol)

    assert (outcome, waited) == ("retry", True)
    fresh = await db_session.get(BotCollaborationRoute, route.id, populate_existing=True)
    asked = await db_session.get(BotCollaboration, row.id, populate_existing=True)
    assert fresh is not None and fresh.setup == renewed
    assert asked is not None and asked.status == "waiting_identity"
