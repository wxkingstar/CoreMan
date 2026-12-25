"""额度按账号记：上报写账号行，再投到当前席位是这个账号的实例上。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeAccount, RuntimeAccountReading, RuntimeNode
from coreman.core.relay import accounts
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


async def test_report_from_a_node_whose_heartbeat_stopped_is_ignored(db_session):
    """心跳停了、守护进程还在定时上报：清单里还是旧账号，读数可能已经是别的账号的。"""
    stale = await relay_on(db_session, "a", caps("ops@example.com"))
    live = await relay_on(db_session, "b", caps("ops@example.com"))
    node = await db_session.get(RuntimeNode, stale.runtime_node_id)
    node.heartbeat_at = datetime.now(UTC) - timedelta(days=2)
    await db_session.flush()
    await save_quota(db_session, live.id, Quota(seven_day=QuotaWindow(used_percentage=3)))
    wrote = await save_quota(
        db_session, stale.id, Quota(seat_id="default", seven_day=QuotaWindow(used_percentage=90))
    )
    assert wrote is False
    for relay in (stale, live):
        await db_session.refresh(relay)
        assert relay.rate_limit_7d_used_pct == 3
    row = await account(db_session, "ops@example.com")
    assert row is not None and row.seven_day_used_pct == 3
    # 心跳恢复后照常记。
    node.heartbeat_at = datetime.now(UTC)
    await db_session.flush()
    assert await save_quota(db_session, stale.id, Quota(seven_day=QuotaWindow(used_percentage=4)))
    await db_session.refresh(live)
    assert live.rate_limit_7d_used_pct == 4


async def test_reported_account_wins_over_the_heartbeat(db_session):
    """节点刚换了登录、心跳还没跟上：读数记到上报的账号，不动心跳里那个账号。"""
    switched = await relay_on(db_session, "a", caps("old@example.com"))
    new = await relay_on(db_session, "b", caps("new@example.com"))
    await save_quota(db_session, switched.id, Quota(seven_day=QuotaWindow(used_percentage=3)))
    node = await db_session.get(RuntimeNode, switched.runtime_node_id)
    node.heartbeat_at = datetime.now(UTC) - timedelta(days=2)
    await db_session.flush()
    assert await save_quota(
        db_session,
        switched.id,
        Quota(account="New@Example.com", seven_day=QuotaWindow(used_percentage=90)),
    )
    await db_session.refresh(switched)
    await db_session.refresh(new)
    assert switched.rate_limit_7d_used_pct == 3
    assert new.rate_limit_7d_used_pct == 90
    old_row = await account(db_session, "old@example.com")
    new_row = await account(db_session, "new@example.com")
    assert old_row is not None and old_row.seven_day_used_pct == 3
    assert new_row is not None and new_row.seven_day_used_pct == 90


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


async def test_limit_hit_marks_the_account_exhausted_until_the_window_resets(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    now = datetime.now(UTC)
    reset = now + timedelta(hours=2)
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=now - timedelta(seconds=5),
            five_hour=QuotaWindow(used_percentage=100, resets_at=reset),
            seven_day=QuotaWindow(used_percentage=40, resets_at=now + timedelta(days=3)),
        ),
    )
    await accounts.note_limit_hit(db_session, relay.id, None)
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until == reset
    assert row.last_limit_hit_at is not None and row.last_limit_hit_at >= now
    # 撞限之前观测到的数值再报一次（驱动缓存），不算恢复。
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=now - timedelta(seconds=1),
            five_hour=QuotaWindow(used_percentage=10),
            seven_day=QuotaWindow(used_percentage=40),
        ),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until == reset
    # 撞限之后观测到两个窗口都低于 90%：清掉。
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=datetime.now(UTC),
            five_hour=QuotaWindow(used_percentage=3),
            seven_day=QuotaWindow(used_percentage=41),
        ),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is None and row.last_limit_hit_at is not None


async def test_limit_hit_without_a_window_to_blame_retries_in_half_an_hour(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    before = datetime.now(UTC)
    await accounts.note_limit_hit(db_session, relay.id, None)
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is not None
    assert timedelta(minutes=29) < row.exhausted_until - before < timedelta(minutes=31)
    # 只有一个窗口有数：不清，等它自己过期。
    await save_quota(
        db_session,
        relay.id,
        Quota(observed_at=datetime.now(UTC), seven_day=QuotaWindow(used_percentage=5)),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is not None


async def test_limit_hit_on_a_standby_seat_and_unknown_accounts(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com", "b@example.com"))
    await accounts.note_limit_hit(db_session, relay.id, SEAT)
    assert (await account(db_session, "b@example.com")).exhausted_until is not None
    assert await account(db_session, "a@example.com") is None
    plain = await add_node_relay(db_session, name="plain", provider="codex")
    await accounts.note_limit_hit(db_session, plain.id, None)
    assert await account_keys(db_session) == {("codex", "b@example.com")}


async def test_limit_hit_on_one_opencode_seat_leaves_other_seats_and_nodes_alone(db_session):
    def opencode(active: str = "default") -> dict:
        seats = [
            {"id": "default", "account": "opencode-go", "login": "ready"},
            {"id": SEAT, "account": "opencode-go", "login": "ready"},
        ]
        return {
            "opencode": {
                "installed": True,
                "login": "ready",
                "account": "opencode-go",
                "seats": [{**s, "active": s["id"] == active} for s in seats],
            }
        }

    one = await add_node(db_session, name="a", capabilities=opencode())
    other = await add_node(db_session, name="b", capabilities=opencode())
    relay = await add_node_relay(db_session, node=one, provider="opencode")
    await add_node_relay(db_session, node=other, provider="opencode")
    await accounts.note_limit_hit(db_session, relay.id, None)
    # 同名的服务商，只有撞限的那个席位算用完：键里带着节点和席位。
    rows = (await db_session.scalars(select(RuntimeAccount))).all()
    assert [(r.provider, r.account) for r in rows] == [
        ("opencode", f"opencode-go#{one.id}:default")
    ]
    assert rows[0].exhausted_until is not None
    assert accounts.seat_ref(one, "opencode", SEAT).account != rows[0].account
    assert accounts.seat_ref(other, "opencode", None).account != rows[0].account


async def test_limit_hit_recording_failure_is_swallowed(db_session, monkeypatch):
    relay = await relay_on(db_session, "a", caps("a@example.com"))

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(accounts, "lock", boom)
    await accounts.note_limit_hit(db_session, relay.id, None)
    assert await account_keys(db_session) == set()


async def test_account_bookkeeping_failure_does_not_break_the_report(db_session, monkeypatch):
    relay = await relay_on(db_session, "a", caps("a@example.com"))

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("coreman.core.relay.quota._write_account", boom)
    stored = await save_quota(
        db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=23))
    )
    await db_session.commit()
    await db_session.refresh(relay)
    # 上报实例自己的列照常写，账号行没有数据，调用方的事务还能提交。
    assert stored is True and relay.rate_limit_7d_used_pct == 23
    row = await account(db_session, "a@example.com")
    assert row is None or row.observation is None


async def test_failing_sql_in_the_account_write_rolls_back_only_that_step(db_session, monkeypatch):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    peer = await relay_on(db_session, "b", caps("a@example.com"))
    real_store = accounts.store

    def broken_store(row, state, now):
        real_store(row, state, now)
        # 账号行写了一半，再让数据库报错：保存点回滚后这半步不能留下。
        row.observation = {"x": 1}
        row.five_hour_used_pct = Decimal("1000000")  # 超出 numeric(5,2)

    monkeypatch.setattr(accounts, "store", broken_store)
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=23)))
    # 保存点之外的事务没有被中止：还能继续执行语句并提交。
    await db_session.execute(select(RuntimeAccount))
    await db_session.commit()
    await db_session.refresh(relay)
    await db_session.refresh(peer)
    assert relay.rate_limit_7d_used_pct == 23
    assert peer.rate_limit_7d_used_pct is None
    row = await account(db_session, "a@example.com")
    assert row is None or (row.observation is None and row.seven_day_used_pct is None)


async def readings(session: AsyncSession) -> list[tuple[Decimal | None, Decimal | None]]:
    rows = await session.scalars(select(RuntimeAccountReading).order_by(RuntimeAccountReading.id))
    return [(r.five_hour_used_pct, r.seven_day_used_pct) for r in rows]


async def test_report_keeps_a_reading_in_the_account_history(db_session):
    relay = await relay_on(db_session, "a", caps("solo@example.com"))
    now = datetime.now(UTC)
    quota = Quota(
        observed_at=now,
        five_hour=QuotaWindow(used_percentage=41, resets_at=now + timedelta(hours=3)),
        seven_day=QuotaWindow(used_percentage=12),
    )
    await save_quota(db_session, relay.id, quota)
    # 同样的数再报一次不另记。
    await save_quota(
        db_session, relay.id, quota.model_copy(update={"observed_at": now + timedelta(seconds=5)})
    )
    row = (await db_session.scalars(select(RuntimeAccountReading))).one()
    assert (row.provider, row.account) == ("codex", "solo@example.com")
    assert (row.five_hour_used_pct, row.seven_day_used_pct) == (41, 12)
    assert row.five_hour_resets_at == now + timedelta(hours=3)


async def test_history_keeps_changes_not_every_report(db_session):
    """动了不到一个百分点、离上一条又不到 10 分钟的不记；换了窗口一定记。"""
    now = datetime.now(UTC)
    reset = now + timedelta(hours=3)
    row = RuntimeAccount(provider="codex", account="a@example.com")
    db_session.add(row)

    async def report(five: str | None, seven: str | None, at: datetime, resets: datetime) -> bool:
        row.five_hour_used_pct = Decimal(five) if five is not None else None
        row.seven_day_used_pct = Decimal(seven) if seven is not None else None
        row.five_hour_resets_at = resets
        return await accounts.record_reading(db_session, row, at)

    assert not await report(None, None, now, reset)  # 两个窗口都没有数
    assert await report("10", "5", now, reset)
    assert not await report("10", "5", now + timedelta(hours=1), reset)  # 没变
    assert not await report("10.5", "5", now + timedelta(minutes=5), reset)  # 动得少、离得近
    assert await report("10.5", "5", now + timedelta(minutes=11), reset)  # 动得少，但过了 10 分钟
    assert await report("12", "5", now + timedelta(minutes=12), reset)  # 动了一个百分点以上
    # 重置时间差几秒是同一个窗口；差出一个窗口是新窗口，数没变也记。
    assert not await report("12", "5", now + timedelta(minutes=13), reset + timedelta(seconds=4))
    assert await report("12", "5", now + timedelta(minutes=14), reset + timedelta(hours=5))
    assert await readings(db_session) == [
        (Decimal("10"), Decimal("5")),
        (Decimal("10.5"), Decimal("5")),
        (Decimal("12"), Decimal("5")),
        (Decimal("12"), Decimal("5")),
    ]
