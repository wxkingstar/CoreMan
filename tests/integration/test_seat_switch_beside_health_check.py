"""换席位时健康检查正好写下旧席位的结果：换完之后实例从「未检查」重新开始，不带着旧账号的失败。"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RelayServer
from coreman.core.relay import accounts
from coreman.core.relay.client import RelayHealth
from coreman.core.relay.probe import probe_relay
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.worker_helpers import seed_bot


class SignedOut:
    """旧席位的登录已失效的节点。"""

    async def health(self) -> RelayHealth:
        return RelayHealth(status="auth_fail", detail="signed out", latency_ms=12)


async def test_a_switched_seat_does_not_keep_the_old_seats_failure(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, relay, _ = await seed_bot(db_session)
    relay.health_status = "unknown"
    await db_session.commit()

    async def switch(session: AsyncSession) -> None:
        # 换席位的接口都先查过这台实例，再去等节点：这时看到的还是检查之前的样子。
        seen = await session.get(RelayServer, relay.id)
        await accounts.switch_seat_quota(
            session,
            relay.id,
            relay.model_provider,
            old_account="a@example.com",
            new_account="b@example.com",
            seat_id="0123456789ab",
        )
        assert seen is not None and seen.health_status == "unknown"

    async with uncommitted(db_engine) as first:
        checked = await first.get(RelayServer, relay.id)
        assert checked is not None
        client: Any = SignedOut()
        await probe_relay(first, checked, client)
        await meanwhile(db_engine, first, switch)

    await db_session.refresh(relay)
    assert (relay.health_status, relay.health_detail, relay.health_fail_count) == (
        "unknown",
        None,
        0,
    )
    assert relay.driver_health is None and relay.health_checked_at is None
