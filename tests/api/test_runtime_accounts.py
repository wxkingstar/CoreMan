"""额度按账号记：上报写账号行，再投到当前席位是这个账号的实例上。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeAccount
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from tests.fakes.runtime_node import add_node, add_node_relay

SEAT = "aaaaaaaaaaaa"


def caps(default: str, standby: str | None = None, *, active: str = "default") -> dict:
    seats = [{"id": "default", "account": default, "login": "ready"}]
    if standby is not None:
        seats.append({"id": SEAT, "account": standby, "login": "ready"})
    seats = [{**s, "active": s["id"] == active} for s in seats]
    current = next(s for s in seats if s["active"])
    return {
        "codex": {
            "installed": True,
            "login": "ready",
            "account": current["account"],
            "seat_switch_v1": True,
            "seats": seats,
        }
    }


async def relay_on(session: AsyncSession, name: str, capabilities: dict):
    node = await add_node(session, name=name, capabilities=capabilities)
    return await add_node_relay(session, node=node, provider="codex")


async def account(session: AsyncSession, name: str) -> RuntimeAccount | None:
    return await session.get(RuntimeAccount, ("codex", name), populate_existing=True)


async def account_keys(session: AsyncSession) -> set[tuple[str, str]]:
    return {(r.provider, r.account) for r in await session.scalars(select(RuntimeAccount))}


async def test_account_row_is_keyed_by_provider_and_account(db_session):
    db_session.add(RuntimeAccount(provider="codex", account="a@example.com"))
    db_session.add(RuntimeAccount(provider="claude", account="a@example.com"))
    await db_session.flush()
    row = await account(db_session, "a@example.com")
    assert row is not None and row.updated_at is not None
    assert row.observation is None and row.exhausted_until is None
    assert await account_keys(db_session) == {
        ("codex", "a@example.com"),
        ("claude", "a@example.com"),
    }


async def test_single_seat_report_fills_the_instance_as_before_and_the_account_row(db_session):
    relay = await relay_on(db_session, "a", caps("Solo@Example.com"))
    now = datetime.now(UTC)
    reset = now + timedelta(hours=3)
    await save_quota(
        db_session,
        relay.id,
        Quota(
            plan_type="pro",
            observed_at=now,
            five_hour=QuotaWindow(used_percentage=41, resets_at=reset),
            seven_day=QuotaWindow(used_percentage=12),
        ),
    )
    await db_session.refresh(relay)
    assert (relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct) == (41, 12)
    assert relay.rate_limit_5h_resets_at == reset and relay.rate_limit_probed_at == now
    assert relay.quota_observation["read_status"] == "observed"
    assert relay.quota_observation["shared_from"] is None
    row = await account(db_session, "solo@example.com")
    assert row is not None and row.plan_type == "pro"
    assert (row.five_hour_used_pct, row.seven_day_used_pct) == (41, 12)
    assert row.five_hour_resets_at == reset
    assert row.five_hour_observed_at == now and row.seven_day_observed_at == now
    assert row.probed_at == now and row.exhausted_until is None


async def test_report_without_a_known_account_only_updates_the_instance(db_session):
    relay = await add_node_relay(db_session, provider="codex")
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=23)))
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == 23
    assert await account_keys(db_session) == set()


async def test_two_nodes_on_the_same_account_show_the_same_numbers(db_session):
    a = await relay_on(db_session, "a", caps("Ops@Example.com"))
    b = await relay_on(db_session, "b", caps("ops@example.com"))
    other = await relay_on(db_session, "c", caps("dev@example.com"))
    now = datetime.now(UTC)
    await save_quota(
        db_session,
        a.id,
        Quota(
            observed_at=now,
            five_hour=QuotaWindow(used_percentage=41),
            seven_day=QuotaWindow(used_percentage=12),
        ),
    )
    await save_quota(
        db_session,
        b.id,
        Quota(observed_at=now + timedelta(seconds=5), seven_day=QuotaWindow(used_percentage=13)),
    )
    for relay in (a, b, other):
        await db_session.refresh(relay)
    # 第二次上报只带 7 天窗口：两台都是 7 天 13%，5 小时那一列按「这次没给」一起清掉。
    assert (a.rate_limit_5h_used_pct, a.rate_limit_7d_used_pct) == (None, 13)
    assert (b.rate_limit_5h_used_pct, b.rate_limit_7d_used_pct) == (None, 13)
    assert a.quota_observation["windows"] == b.quota_observation["windows"]
    assert a.quota_observation["shared_from"] == str(b.id)
    assert b.quota_observation["shared_from"] is None
    assert other.rate_limit_7d_used_pct is None
    assert await account_keys(db_session) == {("codex", "ops@example.com")}


async def test_standby_seat_report_updates_its_account_not_the_reporting_instance(db_session):
    a = await relay_on(db_session, "a", caps("a@example.com", "b@example.com"))
    b = await relay_on(db_session, "b", caps("b@example.com"))
    await save_quota(db_session, a.id, Quota(seven_day=QuotaWindow(used_percentage=7)))
    await save_quota(
        db_session, a.id, Quota(seat_id=SEAT, seven_day=QuotaWindow(used_percentage=88))
    )
    await db_session.refresh(a)
    await db_session.refresh(b)
    # 上报节点的当前席位是另一个账号：它的实例不动；当前席位是这个账号的别的节点跟着变。
    assert a.rate_limit_7d_used_pct == 7
    assert b.rate_limit_7d_used_pct == 88 and b.quota_observation["shared_from"] == str(a.id)
    row = await account(db_session, "b@example.com")
    assert row is not None and row.seven_day_used_pct == 88


async def test_first_report_after_upgrade_continues_from_the_instance_numbers(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    older = datetime.now(UTC) - timedelta(hours=1)
    relay.rate_limit_5h_used_pct, relay.rate_limit_probed_at = Decimal("30"), older
    await db_session.flush()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=9)))
    row = await account(db_session, "a@example.com")
    assert row is not None and row.seven_day_used_pct == 9
    # 实例上原有的 5 小时数值作为历史留在账号行里，不是从空白开始。
    assert row.observation["windows"]["five_hour"]["used_percentage"] == 30
    assert row.observation["windows"]["five_hour"]["status"] == "not_provided"


async def test_failed_read_stays_on_the_reporting_instance(db_session):
    a = await relay_on(db_session, "a", caps("ops@example.com"))
    b = await relay_on(db_session, "b", caps("ops@example.com"))
    await save_quota(db_session, b.id, Quota(seven_day=QuotaWindow(used_percentage=30)))
    await save_quota(db_session, a.id, Quota(read_status="error", error_code="probe_failed"))
    await db_session.refresh(a)
    await db_session.refresh(b)
    assert a.quota_observation["read_status"] == "error" and a.rate_limit_7d_used_pct == 30
    assert b.quota_observation["read_status"] == "observed"
    row = await account(db_session, "ops@example.com")
    assert row is not None and row.observation["read_status"] == "observed"
