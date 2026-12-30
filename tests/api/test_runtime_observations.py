import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay.observations import HealthObservation, save_health
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from tests.fakes.runtime_node import add_node, add_node_relay


@pytest.mark.parametrize("kind", ["model", "conversation"])
@pytest.mark.parametrize("code", [None, "model_request_failed"])
async def test_claude_limit_is_classified_at_ingest(db_session, kind, code):
    relay = await add_node_relay(db_session)
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="down",
            check_kind=kind,
            error_code=code,
            detail="You've hit your limit · resets 6pm (Asia/Shanghai)",
        ),
    )
    await db_session.refresh(relay)
    assert relay.model_health["error_code"] == "quota_limited"
    assert relay.last_model_failure["error_code"] == "quota_limited"


async def test_driver_success_cannot_overwrite_model_failure(db_session: AsyncSession):
    relay = await add_node_relay(db_session)
    now = datetime.now(UTC)
    failed = now - timedelta(minutes=2)
    version = relay.version
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="auth_fail",
            check_kind="model",
            observed_at=failed,
            detail="Your Claude session has expired. Sign in again to continue",
            driver_status="healthy",
        ),
    )
    await db_session.refresh(relay)
    assert relay.driver_health["status"] == "healthy"
    assert relay.model_health["status"] == "auth_fail"
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="healthy", check_kind="driver", observed_at=now, reply_verified=True
        ),
    )
    await db_session.refresh(relay)
    assert relay.driver_health["status"] == "healthy"
    assert relay.driver_health["reply_verified"] is False
    assert relay.model_health["status"] == "auth_fail"
    assert relay.last_model_failure["observed_at"] == failed.isoformat()
    assert relay.version == version
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="healthy", check_kind="conversation", observed_at=now, reply_verified=True
        ),
    )
    await db_session.refresh(relay)
    assert relay.model_health["reply_verified"] is True
    assert relay.last_model_failure["error_code"] == "session_expired"


async def test_late_health_report_does_not_replace_newer_model_result(db_session):
    relay = await add_node_relay(db_session)
    now = datetime.now(UTC)
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="healthy", check_kind="conversation", observed_at=now, reply_verified=True
        ),
    )
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="down", check_kind="model", observed_at=now - timedelta(minutes=1)
        ),
    )
    await db_session.refresh(relay)
    assert relay.model_health["status"] == "healthy"
    assert relay.last_model_failure is None


@pytest.mark.parametrize(
    "provider,plan,verified",
    [
        ("codex", "pro", None),
        ("codex", "pro_100", None),
        ("codex", "pro_200", None),
        ("codex", "pro_500", None),
        ("claude", "ultra", True),
        ("claude", "ultra", False),
        ("claude", "max_20x", True),
        ("claude", "max", True),
    ],
)
async def test_missing_window_remains_unknown_despite_plan_aliases(
    db_session, provider, plan, verified
):
    relay = await add_node_relay(db_session, provider=provider)
    await save_quota(
        db_session,
        relay.id,
        Quota(plan_type=plan, account_verified=verified, seven_day=QuotaWindow(used_percentage=17)),
    )
    await db_session.refresh(relay)
    assert relay.quota_observation["windows"]["five_hour"]["applicability"] == "unknown"
    assert relay.rate_limit_5h_used_pct is None
    assert relay.rate_limit_7d_used_pct == 17


async def test_real_window_wins_over_explicit_applicability_and_has_own_time(db_session):
    relay = await add_node_relay(db_session, provider="codex")
    now = datetime.now(UTC)
    older = now - timedelta(minutes=30)
    await save_quota(
        db_session,
        relay.id,
        Quota(
            plan_type="pro",
            window_applicability={"five_hour": "not_applicable"},
            observed_at=now,
            five_hour=QuotaWindow(used_percentage=4, observed_at=older),
            seven_day=QuotaWindow(used_percentage=0),
        ),
    )
    await db_session.refresh(relay)
    windows = relay.quota_observation["windows"]
    assert windows["five_hour"]["applicability"] == "applicable"
    assert windows["five_hour"]["observed_at"] == older.isoformat()
    assert windows["seven_day"]["observed_at"] == now.isoformat()
    assert windows["seven_day"]["used_percentage"] == 0
    assert relay.rate_limit_probed_at == older
    assert relay.quota_observation["last_success_at"] == now.isoformat()


async def test_only_explicit_upstream_policy_marks_window_not_applicable(db_session):
    relay = await add_node_relay(db_session, provider="codex")
    await save_quota(
        db_session, relay.id, Quota(window_applicability={"five_hour": "not_applicable"})
    )
    await db_session.refresh(relay)
    assert relay.quota_observation["windows"]["five_hour"]["applicability"] == "not_applicable"
    assert relay.rate_limit_5h_used_pct is None


async def test_server_receipt_time_does_not_order_dated_node_windows(db_session):
    relay = await add_node_relay(db_session)
    node_at = datetime.now(UTC) - timedelta(minutes=5)
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=90)))
    await save_quota(
        db_session,
        relay.id,
        Quota(observed_at=node_at, seven_day=QuotaWindow(used_percentage=15)),
    )
    # A late, older upstream window cannot replace the accepted node reading.
    await save_quota(
        db_session,
        relay.id,
        Quota(
            seven_day=QuotaWindow(used_percentage=90, observed_at=node_at - timedelta(seconds=1))
        ),
    )
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == 15
    assert relay.quota_observation["windows"]["seven_day"]["observed_at"] == node_at.isoformat()


async def test_reply_does_not_freshen_a_cached_window_carried_with_a_new_window(db_session):
    relay = await add_node_relay(db_session)
    now = datetime.now(UTC)
    older = now - timedelta(hours=2)
    cached = QuotaWindow(used_percentage=24, observed_at=older)
    await save_quota(db_session, relay.id, Quota(five_hour=cached, observed_at=older))
    await save_quota(
        db_session,
        relay.id,
        Quota(
            five_hour=cached,
            seven_day=QuotaWindow(used_percentage=16),
            observed_at=now,
            source="conversation",
        ),
    )
    await db_session.refresh(relay)
    assert relay.rate_limit_probed_at == older
    assert relay.quota_observation["windows"]["five_hour"]["observed_at"] == older.isoformat()
    assert relay.quota_observation["windows"]["seven_day"]["observed_at"] == now.isoformat()


async def test_empty_and_failed_quota_reads_never_refresh_old_values(db_session):
    relay = await add_node_relay(db_session)
    older = datetime.now(UTC) - timedelta(hours=1)
    await save_quota(
        db_session, relay.id, Quota(observed_at=older, seven_day=QuotaWindow(used_percentage=54))
    )
    await save_quota(
        db_session, relay.id, Quota(read_status="error", error_code="quota_read_failed")
    )
    await db_session.refresh(relay)
    assert relay.rate_limit_probed_at == older
    assert relay.quota_observation["last_success_at"] == older.isoformat()
    assert relay.quota_observation["windows"]["seven_day"]["observed_at"] == older.isoformat()
    assert relay.quota_observation["read_status"] == "error"
    await save_quota(db_session, relay.id, Quota())
    await db_session.refresh(relay)
    assert relay.rate_limit_probed_at == older
    assert relay.rate_limit_7d_used_pct == 54


async def test_retired_seat_cannot_repaint_active_seat(db_session):
    node = await add_node(
        db_session, capabilities={"codex": {"seats": [{"id": "aaaaaaaaaaaa", "active": True}]}}
    )
    relay = await add_node_relay(db_session, node=node, provider="codex")
    await save_quota(
        db_session, relay.id, Quota(seat_id="default", seven_day=QuotaWindow(used_percentage=99))
    )
    await save_health(
        db_session,
        relay.id,
        HealthObservation(
            status="healthy", check_kind="conversation", reply_verified=True, seat_id="default"
        ),
    )
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct is None and relay.model_health is None
    await save_quota(
        db_session,
        relay.id,
        Quota(seat_id="aaaaaaaaaaaa", seven_day=QuotaWindow(used_percentage=12)),
    )
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == 12


@pytest.mark.parametrize("kind", ["legacy", "driver", "model", "conversation"])
async def test_legacy_reports_without_seat_id_work_with_advertised_active_seat(db_session, kind):
    node = await add_node(
        db_session, capabilities={"codex": {"seats": [{"id": "aaaaaaaaaaaa", "active": True}]}}
    )
    relay = await add_node_relay(db_session, node=node, provider="codex")
    await save_health(
        db_session,
        relay.id,
        HealthObservation(status="healthy", check_kind=kind, reply_verified=True),
    )
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=23)))
    await db_session.refresh(relay)
    assert relay.health_status == "healthy"
    assert relay.rate_limit_7d_used_pct == 23
    if kind in {"model", "conversation"}:
        assert relay.model_health["reply_verified"] is True


def _seat_caps(account: str, plan: str = "codex") -> dict:
    return {
        plan: {
            "installed": True,
            "login": "ready",
            "seats": [
                {"id": "default", "account": "", "active": False},
                {"id": "aaaaaaaaaaaa", "account": account, "active": True},
            ],
        }
    }


async def test_quota_refresh_updates_runtimes_logged_into_same_account(db_session):
    a = await add_node_relay(
        db_session,
        node=await add_node(db_session, name="a", capabilities=_seat_caps("Ops@Example.com")),
        provider="codex",
    )
    b = await add_node_relay(
        db_session,
        node=await add_node(db_session, name="b", capabilities=_seat_caps("ops@example.com")),
        provider="codex",
    )
    other = await add_node_relay(
        db_session,
        node=await add_node(db_session, name="c", capabilities=_seat_caps("dev@example.com")),
        provider="codex",
    )
    await save_quota(
        db_session,
        a.id,
        Quota(
            seat_id="aaaaaaaaaaaa",
            five_hour=QuotaWindow(used_percentage=41),
            seven_day=QuotaWindow(used_percentage=12),
        ),
    )
    for relay in (a, b, other):
        await db_session.refresh(relay)
    assert (a.rate_limit_5h_used_pct, a.rate_limit_7d_used_pct) == (41, 12)
    assert (b.rate_limit_5h_used_pct, b.rate_limit_7d_used_pct) == (41, 12)
    assert b.quota_observation["shared_from"] == str(a.id)
    assert a.quota_observation["shared_from"] is None
    assert other.rate_limit_5h_used_pct is None


async def test_shared_quota_skips_failed_reads_stale_values_and_other_plans(db_session):
    now = datetime.now(UTC)
    a = await add_node_relay(
        db_session,
        node=await add_node(db_session, name="a", capabilities=_seat_caps("ops@example.com")),
        provider="codex",
    )
    b = await add_node_relay(
        db_session,
        node=await add_node(db_session, name="b", capabilities=_seat_caps("ops@example.com")),
        provider="codex",
    )
    await save_quota(
        db_session, b.id, Quota(seven_day=QuotaWindow(used_percentage=30), observed_at=now)
    )
    # 一台读失败不连累同账号的另一台。
    await save_quota(db_session, a.id, Quota(read_status="error", error_code="probe_failed"))
    await db_session.refresh(b)
    assert b.quota_observation["read_status"] == "observed"
    # 比对方已有的更旧的结果不覆盖。
    await save_quota(
        db_session,
        a.id,
        Quota(seven_day=QuotaWindow(used_percentage=5), observed_at=now - timedelta(minutes=5)),
    )
    await db_session.refresh(b)
    assert b.rate_limit_7d_used_pct == 30
    # 套餐不同（同一邮箱的另一个工作区）不同步。
    await save_quota(
        db_session, b.id, Quota(plan_type="team", seven_day=QuotaWindow(used_percentage=31))
    )
    await save_quota(
        db_session, a.id, Quota(plan_type="plus", seven_day=QuotaWindow(used_percentage=77))
    )
    await db_session.refresh(b)
    assert b.rate_limit_7d_used_pct == 31


async def test_turn_bookkeeping_and_node_heartbeat_do_not_deadlock(db_engine):
    """收尾先后两次改同一实例行时，第二次会重查外键、要节点行的 KEY SHARE 锁；心跳先锁节点、
    再改这一行。两边都得按「先节点、后实例」加锁，否则互相等成死锁、整轮回复被回滚。"""
    factory = make_session_factory(db_engine)
    async with factory() as setup:
        relay = await add_node_relay(setup)
        await setup.commit()
    relay_id, node_id = relay.id, relay.runtime_node_id
    now = datetime.now(UTC)

    async with factory() as heartbeat, factory() as turn:
        # 心跳：先锁节点行。
        await heartbeat.execute(
            select(RuntimeNode.id).where(RuntimeNode.id == node_id).with_for_update()
        )

        async def finalize() -> None:
            for at in (now - timedelta(seconds=1), now):
                await save_health(
                    turn,
                    relay_id,
                    HealthObservation(
                        status="healthy",
                        check_kind="conversation",
                        observed_at=at,
                        reply_verified=True,
                    ),
                )
            await turn.commit()

        task = asyncio.create_task(finalize())
        await asyncio.sleep(0.3)
        # 心跳：再改这个节点的实例行。
        await heartbeat.execute(
            update(RelayServer)
            .where(RelayServer.runtime_node_id == node_id)
            .values(relay_version="9.9.9")
        )
        await heartbeat.commit()
        await asyncio.wait_for(task, timeout=10)

    async with factory() as check:
        row = await check.get(RelayServer, relay_id)
        assert row.relay_version == "9.9.9"
        assert row.model_health["observed_at"] == now.isoformat()
