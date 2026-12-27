"""同一台运行时的两份上报同时到：后写的一份要看到先写的，不拿旧值盖掉刚写下的。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay.client import RelayClient, RelayHealth
from coreman.core.relay.observations import HealthObservation, save_health
from coreman.core.relay.probe import probe_relay
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from coreman.core.relay.seat_switch import store_seats
from tests.fakes.runtime_node import add_node, add_node_relay
from tests.integration.first_writer import meanwhile, uncommitted


@pytest.mark.parametrize("late", ["older", "newer"])
async def test_a_health_report_arriving_during_a_manual_check_is_judged_by_its_time(
    db_session: AsyncSession, db_engine: AsyncEngine, late: str
) -> None:
    relay = await add_node_relay(db_session)
    await db_session.commit()

    class Unreachable:
        async def health(self) -> RelayHealth:
            return RelayHealth(status="down", detail="connection refused", latency_ms=5)

    async with uncommitted(db_engine) as first:
        # 管理员手动检查的结果写下还没提交，节点这时送来一次结果：可能是检查之前的，也可能更新。
        shown = await first.get(RelayServer, relay.id)
        assert shown is not None
        await probe_relay(first, shown, cast(RelayClient, Unreachable()))
        report = HealthObservation(
            status="healthy",
            check_kind="driver",
            observed_at=datetime.now(UTC) + timedelta(minutes=-1 if late == "older" else 0),
        )
        await meanwhile(db_engine, first, lambda session: save_health(session, relay.id, report))
    await db_session.refresh(relay)
    if late == "newer":
        assert relay.health_status == relay.driver_health["status"] == "healthy"
        assert relay.health_fail_count == 0
        return
    assert relay.health_status == relay.driver_health["status"] == "down"
    assert relay.health_detail == "connection refused" and relay.health_fail_count == 1


@pytest.mark.parametrize("late", ["failed", "older"])
async def test_a_quota_report_arriving_meanwhile_keeps_the_reading_just_saved(
    db_session: AsyncSession, db_engine: AsyncEngine, late: str
) -> None:
    # 节点没报账号：额度只记在实例上，靠节点行和实例行的锁排队。
    relay = await add_node_relay(db_session)
    await db_session.commit()
    now = datetime.now(UTC)
    reading = Quota(observed_at=now, five_hour=QuotaWindow(used_percentage=80))
    second = (
        Quota(observed_at=now + timedelta(seconds=1), read_status="error", error_code="timeout")
        if late == "failed"
        else Quota(
            observed_at=now - timedelta(minutes=5), five_hour=QuotaWindow(used_percentage=10)
        )
    )
    async with uncommitted(db_engine) as first:
        assert await save_quota(first, relay.id, reading)
        await meanwhile(db_engine, first, lambda session: save_quota(session, relay.id, second))
    await db_session.refresh(relay)
    assert relay.rate_limit_5h_used_pct == 80
    saved = relay.quota_observation
    assert saved["windows"]["five_hour"]["used_percentage"] == 80
    # 读失败照样记下来，只是不动已有的数。
    assert saved["read_status"] == ("error" if late == "failed" else "observed")


async def test_seat_lists_of_two_providers_saved_together_are_both_kept(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    node = await add_node(db_session)
    await db_session.commit()

    def seats(account: str) -> list[dict[str, Any]]:
        return [{"id": "default", "account": account, "login": "ready", "active": True}]

    async with uncommitted(db_engine) as first:
        await store_seats(first, node.id, "claude", seats("a@example.com"))
        await meanwhile(
            db_engine,
            first,
            lambda session: store_seats(session, node.id, "codex", seats("b@example.com")),
        )
    saved = await db_session.get(RuntimeNode, node.id, populate_existing=True)
    assert saved is not None and saved.capabilities["claude"]["account"] == "a@example.com"
    assert saved.capabilities["codex"]["account"] == "b@example.com"
