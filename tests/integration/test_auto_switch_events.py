"""自动切换记录：只记录档位下，撞限时记下「此刻会换到哪」。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.db.models import AutoSwitchEvent, RelayServer, RuntimeNode
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
)
from tests.integration.worker_helpers import seed_bot

S1 = "aaaaaaaaaaaa"


async def seated(session: AsyncSession, relay: RelayServer) -> RuntimeNode:
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    return await bring_online(
        session,
        node,
        {
            "claude": backend(
                seat("default", "a@example.com", active=True), seat(S1, "b@example.com")
            )
        },
    )


async def test_observe_records_where_the_bot_would_go(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await seated(db_session, relay)
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    now = datetime.now(UTC)
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=now,
    )
    await db_session.commit()
    assert row is not None
    assert (row.bot_id, row.trigger, row.mode, row.outcome) == (
        bot.id,
        "limit_hit",
        "observe",
        "observed",
    )
    # 从哪：员工所在的实例、当前席位和它的账号。
    assert (row.from_relay_id, row.from_seat_id, row.from_account) == (
        relay.id,
        "default",
        "a@example.com",
    )
    # 到哪：方案的第一项——本机的另一个席位。
    assert (row.tier, row.kind, row.target_relay_id, row.target_seat_id, row.target_account) == (
        1,
        "seat",
        relay.id,
        S1,
        "b@example.com",
    )
    assert row.lossy is False and row.error is None and row.resume_at is None
    assert row.detail["setting"] == "on" and row.detail["candidates"] == 2
    assert [c["relay_id"] for c in row.detail["plan"]] == [str(relay.id), str(spare.id)]


async def test_observe_keeps_one_record_per_account_for_ten_minutes(
    db_session: AsyncSession,
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await seated(db_session, relay)
    await db_session.commit()
    now = datetime.now(UTC)

    async def hit(at: datetime, seat_id: str | None = None, trigger: str = "limit_hit"):  # type: ignore[no-untyped-def]
        row = await auto_switch.observe(
            db_session, bot, relay_id=relay.id, seat_id=seat_id, trigger=trigger, mode="on", now=at
        )
        await db_session.commit()
        return row

    first = await hit(now)
    assert first is not None and first.mode == "on"
    # 备用席位的账号还没有任何观测：照样是候选，标着动手前要先读一次额度。
    assert first.tier == 1 and first.detail["plan"][0]["needs_probe"] is True
    assert await hit(now + timedelta(minutes=9)) is None
    # 换了一个席位（另一个账号）撞限、或另一种触发：各记各的。
    assert await hit(now + timedelta(minutes=9), S1) is not None
    assert await hit(now + timedelta(minutes=9), trigger="pre_turn") is not None
    assert await hit(now + timedelta(minutes=11)) is not None
    rows = (await db_session.execute(select(AutoSwitchEvent))).scalars().all()
    assert len(rows) == 4


async def test_observe_skips_bots_that_opted_out(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    bot.auto_switch = "off"
    await db_session.commit()
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    assert row is None
    assert (await db_session.execute(select(AutoSwitchEvent))).scalars().all() == []


async def test_observe_records_even_when_there_is_nowhere_to_go(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await db_session.commit()
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    assert row is not None and row.outcome == "observed"
    # 选中的那几列为空，方案是空的。
    assert (row.tier, row.kind, row.target_relay_id, row.target_seat_id) == (None, None, None, None)
    assert row.detail["plan"] == [] and row.detail["candidates"] == 0
    assert (row.from_seat_id, row.from_account) == ("default", "")
