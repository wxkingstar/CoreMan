"""席位暂停服务：当前席位暂停后实例不再接新员工，上面的员工经自动切换换走，留下记录。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch, auto_switch_act, switch_relay
from coreman.core.bots.auto_switch_act import Act, ensure_capacity
from coreman.core.bots.relay_policy import backend_unavailable_reason
from coreman.core.crypto import Cipher
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, Task
from coreman.core.db.session import make_session_factory
from coreman.core.relay import accounts, seat_probe
from coreman.core.settings_store import SettingsStore
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.worker_helpers import MASTER, seed_bot

S1 = "aaaaaaaaaaaa"


@pytest.fixture(autouse=True)
def no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def scene(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict):  # type: ignore[no-untyped-def]
    """员工在 node-1 / claude 上，当前席位 default 的账号 a@example.com 有余量，然后被暂停。"""
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), *seats]
    await bring_online(session, node, {"claude": backend(*listed), "codex": backend()})
    await account_quota(session, "claude", "a@example.com")
    relay.paused_seats = ["default"]
    await set_mode(session, "on")
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, relay, node, agent


def deps(db_engine: AsyncEngine):  # type: ignore[no-untyped-def]
    factory = make_session_factory(db_engine)
    return factory, SettingsStore(factory), Cipher(MASTER)


async def move_off(db_engine: AsyncEngine, relay: RelayServer) -> None:
    await auto_switch_act.move_off_paused(*deps(db_engine), relay_id=relay.id)


async def pre_turn(db_engine: AsyncEngine, bot: Bot) -> Act:
    return await ensure_capacity(
        *deps(db_engine), bot_id=bot.id, trigger="pre_turn", now=datetime.now(UTC)
    )


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(
        select(AutoSwitchEvent)
        .order_by(AutoSwitchEvent.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars())


async def test_paused_seat_moves_the_node_to_another_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, relay, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await db_session.commit()
    await move_off(db_engine, relay)
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1
    (row,) = await events(db_session)
    assert (row.trigger, row.outcome, row.kind, row.target_seat_id) == (
        "seat_paused",
        "switched",
        "seat",
        S1,
    )
    # 换到了没暂停的席位：实例又能接员工了。
    await db_session.refresh(relay)
    assert backend_unavailable_reason(relay, node) is None


async def test_paused_seat_is_never_a_candidate_and_paused_runtime_takes_no_bots(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, node, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    relay.paused_seats = ["default", S1]
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    assert backend_unavailable_reason(relay, node) == "seat_paused"
    plan = await auto_switch.plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.kind, c.relay_id) for c in plan] == [("relay", spare.id)]
    # 别的员工排方案时，当前席位暂停了的实例不在候选里。
    other = Bot(
        bot_key="other-bot",
        platform="wecom",
        name="other-bot",
        created_by=bot.created_by,
        relay_server_id=spare.id,
        model=bot.model,
        working_dir="/data/skills/other-bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(other)
    await db_session.commit()
    plan = await auto_switch.plan_switch(db_session, other, datetime.now(UTC))
    assert relay.id not in {c.relay_id for c in plan}


async def test_paused_seat_queues_a_relay_switch_that_waits_for_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await move_off(db_engine, relay)
    (task,) = list(await db_session.scalars(select(Task).where(Task.kind == "relay_switch")))
    assert task.payload["target_relay_server_id"] == str(spare.id)
    assert task.payload["auto"]["trigger"] == "seat_paused"
    assert task.payload["auto"]["hit"] is False
    # 作业开始时席位还暂停着：照常换（账号其实有余量）。
    store = SettingsStore(make_session_factory(db_engine))
    now = datetime.now(UTC)
    await auto_switch_act.recheck(db_session, store, bot, task.payload, now)
    # 排着的时候恢复了服务：不用换了。
    relay.paused_seats = []
    await db_session.commit()
    with pytest.raises(auto_switch_act.Superseded):
        await auto_switch_act.recheck(db_session, store, bot, task.payload, now)


async def test_nowhere_to_go_keeps_working_and_is_recorded_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, agent = await scene(db_session, monkeypatch)
    await db_session.commit()
    await move_off(db_engine, relay)
    assert agent.calls == []
    (row,) = await events(db_session)
    assert (row.trigger, row.outcome, row.kind) == ("seat_paused", "skipped", None)
    assert row.error == auto_switch_act.NOWHERE + auto_switch_act.STAYS
    # 之后每一轮照常跑，不等、不再记。
    assert await pre_turn(db_engine, bot) == Act("healthy")
    assert len(await events(db_session)) == 1


async def test_bot_that_opted_out_stays_with_a_record(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    bot.auto_switch = "off"
    await db_session.commit()
    await move_off(db_engine, relay)
    (row,) = await events(db_session)
    assert (row.trigger, row.outcome) == ("seat_paused", "skipped")
    assert row.error.startswith("这位员工设为不自动换运行时")
    assert list(await db_session.scalars(select(Task).where(Task.kind == "relay_switch"))) == []
