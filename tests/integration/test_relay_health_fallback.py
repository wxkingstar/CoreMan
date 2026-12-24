from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from coreman.core.db.models import RelayServer
from coreman.core.db.session import make_session_factory
from coreman.core.observability import relay_health
from tests.fakes.runtime_node import attach_node
from tests.integration.worker_helpers import seed_bot


async def test_health_fallback_skips_fresh_and_does_not_overwrite_new_report(
    db_engine, db_session, monkeypatch
):
    _, relay, _ = await seed_bot(db_session)
    standalone = RelayServer(name="standalone", model_provider="claude")
    db_session.add(standalone)
    await attach_node(db_session, relay)
    now = datetime.now(UTC)
    relay.health_checked_at = now
    await db_session.commit()
    factory = make_session_factory(db_engine)
    calls = []

    async def healthy(snapshot):
        calls.append(snapshot.id)
        return "healthy", 5

    monkeypatch.setattr(relay_health, "read_health", healthy)
    assert await relay_health.tick(factory, now) == 0 and not calls
    # 未绑定节点的独立实例不再参与兜底探测。
    assert await relay_health.tick(factory, now + timedelta(hours=3)) == 1 and calls == [relay.id]
    await db_session.refresh(relay)
    assert relay.health_status == "healthy"

    async def raced(snapshot):
        async with factory() as session:
            await session.execute(
                update(RelayServer)
                .where(RelayServer.id == snapshot.id)
                .values(health_checked_at=now + timedelta(hours=6), health_status="auth_fail")
            )
            await session.commit()
        return "healthy", 8

    monkeypatch.setattr(relay_health, "read_health", raced)
    assert await relay_health.tick(factory, now + timedelta(hours=6)) == 0
    await db_session.refresh(relay)
    assert relay.health_status == "auth_fail"


async def test_a_live_driver_does_not_clear_a_failed_model_check(
    db_engine, db_session, monkeypatch
):
    from coreman.core.relay.observations import HealthObservation, save_health

    _, relay, _ = await seed_bot(db_session)
    await attach_node(db_session, relay)
    now = datetime.now(UTC)
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="down", detail="Model unavailable", check_kind="model", observed_at=now
        ),
    )
    await db_session.commit()
    factory = make_session_factory(db_engine)
    answer = "healthy"

    async def read(snapshot):
        return answer, 5

    monkeypatch.setattr(relay_health, "read_health", read)

    async def tick(hours: int) -> tuple[str, str | None]:
        assert await relay_health.tick(factory, now + timedelta(hours=hours)) == 1
        await db_session.refresh(relay)
        return relay.health_status, relay.health_detail

    assert await tick(3) == ("down", "Model unavailable")
    assert relay.driver_health["status"] == "healthy"
    # 驱动一度连不上又恢复：仍按模型那次失败算。
    answer = "timeout"
    assert await tick(6) == ("timeout", None)
    answer = "healthy"
    assert await tick(9) == ("down", "Model unavailable")
    # 模型最近一次是成功的：驱动恢复就算恢复。
    relay.model_health = {**relay.model_health, "status": "healthy", "detail": None}
    await db_session.commit()
    assert await tick(12) == ("healthy", None)
    assert relay.health_fail_count == 0


async def test_a_driver_only_failure_still_recovers(db_engine, db_session, monkeypatch):
    _, relay, _ = await seed_bot(db_session)
    await attach_node(db_session, relay)
    now = datetime.now(UTC)
    relay.health_status, relay.health_checked_at = "timeout", now
    await db_session.commit()

    async def healthy(snapshot):
        return "healthy", 5

    monkeypatch.setattr(relay_health, "read_health", healthy)
    factory = make_session_factory(db_engine)
    assert await relay_health.tick(factory, now + timedelta(hours=3)) == 1
    await db_session.refresh(relay)
    assert relay.health_status == "healthy"
