"""自动切换在对话里的两个触发点：开轮前先换，轮中撞限后换完自动续上。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AutoSwitchEvent,
    OutboxItem,
    RuntimeAccount,
    RuntimeNode,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.core.relay import accounts, seat_probe
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot

S1 = "aaaaaaaaaaaa"
TABLE = "**📊 服务器额度总览**"


@pytest.fixture(autouse=True)
def _skip_memory_transfer(monkeypatch: pytest.MonkeyPatch) -> None:
    """这里只看触发与续跑；搬文件、搬记忆另有用例覆盖，不连节点。"""

    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *seats: dict,
    mode: str = "on",
    exhausted: bool = True,
):
    """员工在 node-1 / claude 上，当前席位的账号是 a@example.com；`exhausted` 时它已知用完。"""
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), *seats]
    await bring_online(session, node, {"claude": backend(*listed), "codex": backend()})
    await account_quota(
        session,
        "claude",
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2) if exhausted else None,
    )
    await set_mode(session, mode)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, relay, node, agent


async def reclaim(session: AsyncSession, task_id: int) -> Task:
    """把放回队列的任务当作已经到点、又被认领了一次。"""
    await session.execute(
        update(Task)
        .where(Task.id == task_id, Task.status == "queued")
        .values(
            status="claimed",
            claimed_by="worker-test",
            run_after=datetime.now(UTC),
            attempts=Task.attempts + 1,
        )
    )
    await session.commit()
    row = await session.get(Task, task_id, populate_existing=True)
    assert row is not None and row.status == "claimed"
    return row


async def task_row(session: AsyncSession, task_id: int) -> Task:
    row = await session.get(Task, task_id, populate_existing=True)
    assert row is not None
    return row


async def outcomes(session: AsyncSession) -> list[str]:
    rows = await session.execute(select(AutoSwitchEvent.outcome).order_by(AutoSwitchEvent.id))
    return list(rows.scalars())


async def sent(session: AsyncSession) -> list[str]:
    rows = await session.execute(select(OutboxItem).order_by(OutboxItem.id))
    return [str(i.payload.get("markdown") or i.payload.get("text")) for i in rows.scalars()]


# ---- 开轮前 ----


async def test_exhausted_account_switches_seat_before_the_turn_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 先换了席位，这一轮照常跑完：使用者看不到任何失败。
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert len(fake.requests) == 1
    done = await task_row(db_session, t.id)
    assert done.status == "succeeded" and done.payload["auto_switches"] == 1
    s = await stream_of(db_session, t.id)
    assert s.final_text.endswith(msg("done_suffix")) and "额度" not in s.final_text
    assert await outcomes(db_session) == ["switched"]
    await db_session.refresh(node)
    assert accounts.active_seat(node, "claude") == S1


async def test_turn_waits_behind_the_relay_switch_then_runs_on_the_new_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    before = datetime.now(UTC)
    await run(db_engine, t, fake)
    # 这一轮没有开：放回队列等换实例的作业，不在已经用完的实例上跑。
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    assert waiting.status == "queued" and waiting.run_after > before + timedelta(seconds=10)
    assert waiting.payload["auto_switches"] == 1 and waiting.payload["queued_migrating"] is True
    assert await sent(db_session) == []
    switch = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert switch is not None and switch.payload["origin"] == "auto"
    # 作业还没开始时这条又被认领了：接着等，不再排第二个作业。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert (await task_row(db_session, t.id)).payload["auto_switches"] == 1
    count = await db_session.scalar(
        select(Task.id).where(Task.kind == "relay_switch", Task.id != switch.id)
    )
    assert count is None
    # 作业跑完，员工换到了新实例；这条再被认领时照常跑。
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == switch.id
    await RelaySwitchHandler().run(build_ctx(db_engine, claimed))
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id and relay.id != spare.id
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert len(fake.requests) == 1
    assert (await task_row(db_session, t.id)).status == "succeeded"
    assert await outcomes(db_session) == ["switched"]


async def test_no_capacity_anywhere_waits_and_tells_the_session_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    before = datetime.now(UTC)
    await run(db_engine, t, fake)
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    # 等到账号预计恢复的时间（两小时后）。
    assert waiting.status == "queued"
    assert timedelta(minutes=115) < waiting.run_after - before < timedelta(minutes=125)
    assert waiting.payload["quota_wait_since"] and waiting.payload["queued_migrating"] is True
    (text,) = await sent(db_session)
    assert text.startswith("各运行时的额度都用完了，预计 1h5") and text.endswith("不用重发")
    assert await outcomes(db_session) == ["waiting"]
    # 没到恢复时间又被认领：接着等，不再说第二遍。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and len(await sent(db_session)) == 1
    assert await outcomes(db_session) == ["waiting"]
    # 额度恢复了：照常跑。
    row = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"


async def test_waiting_longer_than_seven_days_gives_up(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    row = await task_row(db_session, t.id)
    since = datetime.now(UTC) - timedelta(days=7, minutes=1)
    row.payload = {**row.payload, "quota_wait_since": since.isoformat()}
    await db_session.commit()
    t.payload = dict(row.payload)
    fake = FakeRelay("normal")
    await run(db_engine, t, fake)
    assert fake.requests == []
    done = await task_row(db_session, t.id)
    assert (done.status, done.error_code) == ("failed", "quota_wait_expired")
    assert await sent(db_session) == [msg("auto_switch_wait_expired")]


async def test_interjection_and_dispatch_turns_are_not_put_back_in_the_queue(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    for origin in ("observe", "dispatch"):
        t = await chat_task(db_session, bot, f"群里有人在聊 {origin}")
        row = await task_row(db_session, t.id)
        row.payload = {**row.payload, "origin": origin}
        await db_session.commit()
        t.payload = dict(row.payload)
        intake = SimpleNamespace(bot=bot, session_key="zs")
        held = await ChatTaskHandler()._capacity_before_turn(build_ctx(db_engine, t), intake)  # type: ignore[arg-type]
        # 旁听插话、调度过后再说就不合时宜：不等额度，这一轮照旧开。
        assert held is False
        assert (await task_row(db_session, t.id)).status == "claimed"
    assert await sent(db_session) == []


@pytest.mark.parametrize("mode", ["off", "observe"])
async def test_known_exhausted_account_still_runs_the_turn_when_not_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert len(fake.requests) == 1 and agent.calls == []
    assert (await task_row(db_session, t.id)).status == "succeeded"
    assert await outcomes(db_session) == []


async def test_failing_switch_does_not_stop_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"


async def test_slow_switch_does_not_hold_the_turn_past_its_budget(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def slow(*args: object, **kwargs: object) -> auto_switch_act.Act:
        await asyncio.sleep(0.4)
        return auto_switch_act.Act("wait", resume_at=datetime.now(UTC) + timedelta(hours=1))

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", slow)
    monkeypatch.setattr(auto_switch_act, "TURN_BUDGET_SECONDS", 0.05)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await asyncio.wait_for(run(db_engine, t, fake), timeout=10)
    # 等过了预算就照旧开这一轮，不干等；迟到的结论（这里是「放回去等」）不再作数。
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"
    await asyncio.sleep(0.5)
    assert (await task_row(db_session, t.id)).status == "succeeded"


async def test_turn_that_cannot_be_put_back_runs_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(tasks, "defer", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 哪儿都没余量、又没能放回队列：任务还在手上，照旧开这一轮，不能让这条消息没了下文。
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"
    assert await sent(db_session) == []


async def test_failing_to_tell_the_session_leaves_the_turn_waiting(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker.chat.capacity import CapacityStage

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(CapacityStage, "_say_waiting", boom)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 已经放回队列的任务不能再在这一轮里跑一遍：说明没发出去只记日志。
    assert fake.requests == []
    waiting = await task_row(db_session, t.id)
    assert waiting.status == "queued" and waiting.payload["quota_wait_since"]


@pytest.mark.usefixtures("assistant_master")
async def test_silent_assistant_turn_also_switches_seat_before_it_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不出声的平台轮次（这里是个人助理的子任务）走同一个开轮前检查：助理只跟着换席位。"""
    from coreman.core.db.models import RelayServer
    from tests.integration.test_assistant_subtask_handler import run_as, started

    bot, _, _, task = await started(db_session)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), seat(S1, "b@example.com")]
    provider = relay.model_provider
    await bring_online(
        db_session,
        node,
        {
            **node.capabilities,
            provider: {**node.capabilities[provider], **backend(*listed)},
        },
    )
    await account_quota(
        db_session,
        provider,
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2),
    )
    await account_quota(db_session, provider, "b@example.com")
    await set_mode(db_session, "on")
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    done, fake = await run_as(db_engine, db_session, task)
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert done.status == "succeeded" and len(fake.requests) == 1
    assert await outcomes(db_session) == ["switched"]
    # 不出声的轮次不往会话里发任何说明。
    assert await sent(db_session) == []
