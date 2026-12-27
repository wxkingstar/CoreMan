"""告警评估、运行时探测与别处同时进行：同一件事只报一次、只探一次，后到的不盖掉新状态。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    AlertState,
    OutboxItem,
    PlatformApp,
    RelayServer,
    Setting,
    User,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory
from coreman.core.observability import alerts, relay_health
from tests.fakes.runtime_node import add_node, add_node_relay
from tests.integration.overlap import TIMEOUT, alongside, uncommitted

NOW = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)


@pytest.fixture
async def receivers(db_session: AsyncSession) -> None:
    """两位管理员、两个通知应用，各收各的：三个接收方。"""
    users = [
        User(login_name=name, display_name=name, role="platform_admin", source="sync")
        for name in ("one", "two")
    ]
    apps = [
        PlatformApp(platform="wecom", name=name, capabilities=["notify"], secret_enc="unused")
        for name in ("first", "second")
    ]
    db_session.add_all([*users, *apps])
    await db_session.flush()
    for user in users:
        db_session.add(
            UserIdentity(user_id=user.id, platform="wecom", platform_user_id=user.login_name)
        )
    pairs = [(apps[0], users[0]), (apps[0], users[1]), (apps[1], users[0])]
    channels = [{"platform_app_id": str(a.id), "user_id": str(u.id)} for a, u in pairs]
    db_session.add(Setting(key="alert_channels", value={"version": 1, "channels": channels}))
    await db_session.commit()


async def notices(session: AsyncSession, key: str) -> list[tuple[int, bool]]:
    """这个告警排上的通知：（第几次发生，是不是恢复通知）。"""
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "notify").order_by(OutboxItem.id)
    )
    return [
        (row.target["alert_generation"], row.target["alert_recovered"])
        for row in rows
        if row.target.get("alert_key") == key
    ]


async def state(session: AsyncSession, key: str) -> tuple[bool, bool, int]:
    row = await session.get(AlertState, key, populate_existing=True)
    assert row is not None
    return row.active, row.firing, row.generation


async def test_each_receiver_hears_every_change_of_an_alert_once(
    db_session: AsyncSession, receivers: None
) -> None:
    for key in ("outbox", "reaper"):
        for active in (True, True, False, False, True):
            await alerts.observe(db_session, key, active, "alert_outbox", NOW)
            await db_session.commit()
        assert (
            await notices(db_session, key) == [(1, False)] * 3 + [(1, True)] * 3 + [(2, False)] * 3
        )


async def test_an_alert_that_returns_while_its_recovery_is_being_saved_fires_again(
    db_session: AsyncSession, db_engine: AsyncEngine, receivers: None
) -> None:
    async def seen(session: AsyncSession, active: bool) -> bool:
        return await alerts.observe(session, "outbox", active, "alert_outbox", NOW)

    await seen(db_session, True)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        assert await seen(first, False)
        assert await alongside(db_engine, first, lambda s: seen(s, True)) == (True, True)
    assert await state(db_session, "outbox") == (True, True, 2)
    assert (await notices(db_session, "outbox"))[-3:] == [(2, False)] * 3


async def test_two_evaluations_of_the_same_moment_report_once(
    db_session: AsyncSession, db_engine: AsyncEngine, receivers: None
) -> None:
    db_session.add(
        OutboxItem(
            platform="wecom", kind="notify", dedupe_key="x", target={}, payload={}, status="failed"
        )
    )
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await alerts.tick(first, NOW)
        # 后到的直接跳过这一轮，不排队等着再评估一遍。
        assert await alongside(db_engine, first, lambda s: alerts.tick(s, NOW)) == (None, False)
    assert await state(db_session, "outbox") == (True, True, 1)
    assert await notices(db_session, "outbox") == [(1, False)] * 3


async def test_a_finished_evaluation_does_not_hold_back_the_next_one(
    db_session: AsyncSession, db_engine: AsyncEngine, receivers: None
) -> None:
    failed = OutboxItem(
        platform="wecom", kind="notify", dedupe_key="x", target={}, payload={}, status="failed"
    )
    db_session.add(failed)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    # 上一轮的连接还开着（回到连接池里就是这样），下一轮在别的连接上照样评估。
    async with db_engine.connect() as conn, factory(bind=conn) as first:
        await alerts.tick(first, NOW)
        await first.commit()
        failed.status = "sent"
        await db_session.commit()
        async with factory() as later:
            await alerts.tick(later, NOW + timedelta(minutes=1))
            await later.commit()
    assert await state(db_session, "outbox") == (False, False, 1)
    assert await notices(db_session, "outbox") == [(1, False)] * 3 + [(1, True)] * 3


async def test_a_recovery_noticed_from_two_places_is_announced_once(
    db_session: AsyncSession, db_engine: AsyncEngine, receivers: None
) -> None:
    node = await add_node(db_session)
    key = alerts.release_switch_key(node.id)
    await alerts.observe_release_switch(db_session, node, "failed", "没有切成", NOW)
    node.is_active = False
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        # 巡检清掉已停用节点的告警时，节点最后一次心跳也正好报来「已切好」。
        await alerts.tick(first, NOW)
        _, waited = await alongside(
            db_engine,
            first,
            lambda s: alerts.observe_release_switch(s, node, "switched", "", NOW),
        )
    assert waited
    assert await state(db_session, key) == (False, False, 1)
    assert await notices(db_session, key) == [(1, False)] * 3 + [(1, True)] * 3


# ---- 运行时探测 -------------------------------------------------------------


async def test_a_runtime_being_probed_is_skipped_while_the_others_are_not(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy = await add_node_relay(db_session, name="busy", health_checked_at=None)
    idle = await add_node_relay(db_session, name="idle", health_checked_at=NOW - timedelta(days=1))
    await db_session.commit()
    probed: list[Any] = []
    reached, go = asyncio.Event(), asyncio.Event()

    async def read(relay: RelayServer) -> tuple[str, int]:
        probed.append(relay.id)
        if len(probed) == 1:
            reached.set()
            await go.wait()
        return "healthy", 5

    monkeypatch.setattr(relay_health, "read_health", read)
    factory = make_session_factory(db_engine)
    slow = asyncio.create_task(relay_health.tick(factory, NOW))
    try:
        async with asyncio.timeout(TIMEOUT):
            await reached.wait()
            assert await relay_health.tick(factory, NOW) == 1
            assert probed == [busy.id, idle.id]
            go.set()
            assert await slow == 1
    finally:
        slow.cancel()
        await asyncio.gather(slow, return_exceptions=True)
    # 另一个已经由别人探过，慢的那一轮不再探。
    assert probed == [busy.id, idle.id]


async def test_a_finished_probe_does_not_hold_back_the_next_one(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay = await add_node_relay(db_session, health_checked_at=None)
    await db_session.commit()
    seen = iter([("healthy", 5), ("down", 7)])

    async def read(_: RelayServer) -> tuple[str, int]:
        return next(seen)

    monkeypatch.setattr(relay_health, "read_health", read)
    factory = make_session_factory(db_engine)
    async with db_engine.connect() as conn:
        held = make_session_factory(db_engine)
        held.configure(bind=conn)
        assert await relay_health.tick(held, NOW) == 1
        # 上一轮的连接还开着，三小时后别的连接照样能探。
        assert await relay_health.tick(factory, NOW + timedelta(hours=3)) == 1
    await db_session.refresh(relay)
    assert (relay.health_status, relay.health_fail_count) == ("down", 1)


async def edited(session: AsyncSession, relay_id: Any) -> None:
    row = await session.get(RelayServer, relay_id)
    assert row is not None
    row.name = "changed"


async def reported(session: AsyncSession, relay_id: Any) -> None:
    # 各进程时钟可能差一点：上报时间略早于这一轮探测的时间，也仍是更新的结果。
    await session.execute(
        update(RelayServer)
        .where(RelayServer.id == relay_id)
        .values(health_checked_at=NOW - timedelta(seconds=1))
    )


async def switched_off(session: AsyncSession, relay_id: Any) -> None:
    await session.execute(
        update(RelayServer).where(RelayServer.id == relay_id).values(is_active=False)
    )


@pytest.mark.parametrize("change", [edited, reported, switched_off])
async def test_a_probe_overtaken_by_a_change_is_not_recorded(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[AsyncSession, Any], Awaitable[None]],
) -> None:
    node = await add_node(db_session)
    relay = await add_node_relay(db_session, node=node, health_status="unknown")
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def read(snapshot: RelayServer) -> tuple[str, int]:
        async with factory() as session:
            await change(session, snapshot.id)
            await session.commit()
        return "down", 5

    monkeypatch.setattr(relay_health, "read_health", read)
    assert await relay_health.tick(factory, NOW) == 0
    await db_session.refresh(relay)
    assert (relay.health_status, relay.health_fail_count) == ("unknown", 0)
