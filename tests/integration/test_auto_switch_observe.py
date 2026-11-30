"""只记录档位：撞限的一轮照旧收尾（额度表、切换卡），另外记下一条「此刻会换到哪」。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.db.models import AutoSwitchEvent, Setting, Task
from coreman.runtime.worker.chat import finalize
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_rate_limit_switch import _creator_identity
from tests.integration.worker_helpers import seed_bot


async def set_mode(session: AsyncSession, value: str) -> None:
    session.add(Setting(key="auto_switch_mode", value=value))
    await session.commit()


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(select(AutoSwitchEvent).order_by(AutoSwitchEvent.id))
    return list(rows.scalars())


async def limit_hit(db_engine: AsyncEngine, session: AsyncSession, bot, text: str = "跑一下"):  # type: ignore[no-untyped-def]
    task = await chat_task(session, bot, text)
    await run(db_engine, task, FakeRelay("rate_limit"))
    return await stream_of(session, task.id)


async def test_default_mode_records_the_plan_and_changes_nothing_else(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)
    stream = await limit_hit(db_engine, db_session, bot)
    # 用户看到的和以前一样：额度表照附，管理员照旧收到切换卡。
    assert "**📊 服务器额度总览**" in stream.final_text
    assert stream.pending_card is not None
    (row,) = await events(db_session)
    assert (row.bot_id, row.trigger, row.mode, row.outcome) == (
        bot.id,
        "limit_hit",
        "observe",
        "observed",
    )
    assert (row.from_relay_id, row.from_seat_id) == (relay.id, "default")
    assert (row.tier, row.kind, row.target_relay_id) == (3, "relay", spare.id)
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    # 同一个账号接着撞限：十分钟内不再记。
    await limit_hit(db_engine, db_session, bot, "再跑一下")
    assert len(await events(db_session)) == 1


async def test_employee_that_cannot_be_planned_for_records_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await other_relay(db_session, "node-2")
    bot.workspace_state = "migrating"
    await db_session.commit()
    now = datetime.now(UTC)
    assert not auto_switch.plannable(bot)
    assert (
        await auto_switch.observe(
            db_session,
            bot,
            relay_id=relay.id,
            seat_id=None,
            trigger="limit_hit",
            mode="observe",
            now=now,
        )
        is None
    )
    assert await events(db_session) == []


async def test_ready_employee_with_nowhere_to_go_still_records_an_empty_plan(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await db_session.commit()
    assert auto_switch.plannable(bot)
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    assert row is not None and row.detail["plan"] == [] and row.tier is None
    assert len(await events(db_session)) == 1


async def test_mode_off_records_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await other_relay(db_session, "node-2")
    await set_mode(db_session, "off")
    calls: list[int] = []

    async def spy(*args: object, **kwargs: object) -> None:
        calls.append(1)

    monkeypatch.setattr(auto_switch, "observe", spy)
    stream = await limit_hit(db_engine, db_session, bot)
    assert calls == []
    assert "**📊 服务器额度总览**" in stream.final_text
    assert await events(db_session) == []


async def test_mode_on_still_only_records_in_this_version(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await other_relay(db_session, "node-2")
    await set_mode(db_session, "on")
    await _creator_identity(db_session, bot)
    stream = await limit_hit(db_engine, db_session, bot)
    assert "**📊 服务器额度总览**" in stream.final_text and stream.pending_card is not None
    (row,) = await events(db_session)
    assert (row.mode, row.outcome) == ("on", "observed")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


async def test_turn_that_did_not_hit_the_limit_records_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("normal"))
    assert await events(db_session) == []


async def test_failing_record_does_not_fail_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def boom(*args: object, **kwargs: object) -> None:
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "observe", boom)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, task, FakeRelay("rate_limit"))
    assert calls
    row = await db_session.get(Task, task.id, populate_existing=True)
    assert row is not None and row.status == "failed" and row.error_code == "rate_limited"
    stream = await stream_of(db_session, task.id)
    assert "**📊 服务器额度总览**" in stream.final_text
    assert await events(db_session) == []


async def test_slow_record_times_out_and_does_not_delay_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def slow(*args: object, **kwargs: object) -> None:
        calls.append(1)
        await asyncio.sleep(30)

    monkeypatch.setattr(auto_switch, "observe", slow)
    monkeypatch.setattr(finalize, "OBSERVE_TIMEOUT_SECONDS", 0.05)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "跑一下")
    await asyncio.wait_for(run(db_engine, task, FakeRelay("rate_limit")), timeout=10)
    assert calls
    stream = await stream_of(db_session, task.id)
    assert "**📊 服务器额度总览**" in stream.final_text
    assert await events(db_session) == []


async def _user_visible(session: AsyncSession, bot, stream) -> dict:  # type: ignore[no-untyped-def]
    from coreman.core.chat import interactions
    from coreman.core.db.models import InteractionState

    st = await interactions.get_open(
        session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and stream.pending_card is not None
    # 每次撞限都会生成新的前缀、时间戳和流编号：这些本来就不同。
    drop = {"id", "task_id_prefix", "expires_at", "created_at", "updated_at"}
    state = {k: v for k, v in st.state.items() if k not in drop}
    await session.execute(InteractionState.__table__.delete())
    await session.commit()
    # 终稿开头的「实时聊天记录」链接带本轮的会话编号，每轮都不同。
    # 额度表里的倒计时（带 ↳ 的行）随分钟跳动，也不参与比较。
    text = "\n".join(
        line
        for line in stream.final_text.splitlines()
        if not line.startswith("📎") and "↳" not in line
    ).strip()
    return {"text": text, "card": stream.pending_card, "state": state}


async def test_observe_changes_nothing_the_user_sees(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 卡片里的任务编号由秒级时间算出，冻结后两轮才可比。
    real_prefix = finalize.make_ratelimit_prefix
    monkeypatch.setattr(
        finalize, "make_ratelimit_prefix", lambda *a, **k: real_prefix(*a, **{**k, "now": 1000.0})
    )
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)
    await set_mode(db_session, "off")
    off = await _user_visible(db_session, bot, await limit_hit(db_engine, db_session, bot))
    setting = await db_session.get(Setting, "auto_switch_mode")
    assert setting is not None
    setting.value = "observe"
    await db_session.commit()
    seen = await _user_visible(db_session, bot, await limit_hit(db_engine, db_session, bot))
    assert len(await events(db_session)) == 1
    assert seen == off
