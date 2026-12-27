"""助理共用应用的租约：几个网关同时来抢、来交接时只归一个，也只动得了自己的那份。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import app_leases, instances
from coreman.core.db.models import AppLease, PlatformApp
from coreman.core.db.session import make_session_factory
from tests.integration.queued_behind import commit_once_blocked


async def _apps(session: AsyncSession, count: int = 1, *, rows: bool = True) -> list[PlatformApp]:
    apps = [
        PlatformApp(
            platform="feishu",
            name=f"个人助理 {n}",
            capabilities=["assistant"],
            app_id=f"cli_example_{n}",
            secret_enc="x",
        )
        for n in range(count)
    ]
    session.add_all(apps)
    for name in ("gw-a", "gw-b", "gw-c"):
        await instances.register(
            session, instance_id=name, service="gateway-feishu", version="dev", capacity=None
        )
    await session.flush()
    if rows:
        await app_leases.ensure_rows(session)
    await session.commit()
    return apps


async def _row(session: AsyncSession, app: PlatformApp) -> AppLease:
    row = await session.get(AppLease, app.id, populate_existing=True)
    assert row is not None
    return row


async def test_two_gateways_adding_the_missing_row_leave_one(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两个网关同时发现新应用还没有租约行：后一个照常往下走，不能因为撞上就整轮失败。"""
    (app,) = await _apps(db_session, rows=False)
    factory = make_session_factory(db_engine)

    async def second() -> int | None:
        async with factory() as session:
            await app_leases.ensure_rows(session)
            generation = await app_leases.acquire(session, app.id, "gw-b")
            await session.commit()
            return generation

    async with factory() as ahead:
        await app_leases.ensure_rows(ahead)
        assert await commit_once_blocked(db_engine, ahead, second()) == 1
    assert await db_session.scalar(select(func.count()).select_from(AppLease)) == 1


async def test_only_one_of_two_gateways_gets_the_lease(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    (app,) = await _apps(db_session)
    factory = make_session_factory(db_engine)

    async def second() -> int | None:
        async with factory() as session:
            generation = await app_leases.acquire(session, app.id, "gw-b")
            await session.commit()
            return generation

    async with factory() as ahead:
        assert await app_leases.acquire(ahead, app.id, "gw-a") == 1
        assert await commit_once_blocked(db_engine, ahead, second()) is None
    row = await _row(db_session, app)
    assert (row.holder_instance, row.generation) == ("gw-a", 1)


async def test_a_stopping_gateway_offers_only_its_own_apps(db_session: AsyncSession) -> None:
    mine, other = await _apps(db_session, 2)
    assert await app_leases.acquire(db_session, mine.id, "gw-a") == 1
    assert await app_leases.acquire(db_session, other.id, "gw-b") == 1
    await db_session.commit()

    assert await app_leases.request_handoff(db_session, "gw-a") == 1
    await db_session.commit()

    assert await app_leases.acquirable(db_session) == [mine.id]
    # 正在停的网关自己不能又接回去；别人正用着的那条连接谁也抢不走。
    assert await app_leases.acquire(db_session, mine.id, "gw-a") is None
    assert await app_leases.acquire(db_session, other.id, "gw-c") is None
    assert await app_leases.acquire(db_session, mine.id, "gw-b") == 2
    await db_session.commit()
    # 接走之后就不再待交接：第三个网关来不会再抢一次。
    assert await app_leases.acquirable(db_session) == []
    assert await app_leases.acquire(db_session, mine.id, "gw-c") is None


async def test_a_gateway_cannot_release_what_another_one_holds(db_session: AsyncSession) -> None:
    (app,) = await _apps(db_session)
    generation = await app_leases.acquire(db_session, app.id, "gw-a")
    assert generation is not None
    await db_session.commit()

    # 代次对得上，但不是它拿着的。
    await app_leases.release(db_session, app.id, "gw-b", generation)
    await db_session.commit()
    assert (await _row(db_session, app)).holder_instance == "gw-a"

    await app_leases.release(db_session, app.id, "gw-a", generation)
    await db_session.commit()
    assert (await _row(db_session, app)).holder_instance is None
    assert await app_leases.acquirable(db_session) == [app.id]


async def test_a_dead_gateways_app_is_offered_again(db_session: AsyncSession) -> None:
    alive, dead = await _apps(db_session, 2)
    assert await app_leases.acquire(db_session, alive.id, "gw-a") == 1
    assert await app_leases.acquire(db_session, dead.id, "gw-b") == 1
    row = await _row(db_session, dead)
    row.heartbeat_at = datetime.now(UTC) - timedelta(minutes=5)
    row.drain_requested_by = "admin"
    await db_session.commit()

    assert await app_leases.acquirable(db_session) == [dead.id]
    assert await app_leases.acquire(db_session, dead.id, "gw-a") == 2
    await db_session.commit()
    # 心跳从接手这一刻算起，别人不会马上又来抢；留给前一位的排空要求也不带过来。
    assert await app_leases.acquirable(db_session) == []
    assert await app_leases.acquire(db_session, dead.id, "gw-c") is None
    assert (await _row(db_session, dead)).drain_requested_by is None
