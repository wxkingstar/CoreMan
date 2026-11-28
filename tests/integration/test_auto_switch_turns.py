"""自动切换在对话里的两个触发点：开轮前先换，轮中撞限后换完自动续上。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bus import tasks
from coreman.core.chat import interactions, sessions
from coreman.core.db.models import (
    AutoSwitchEvent,
    InteractionState,
    OutboxItem,
    RuntimeAccount,
    RuntimeNode,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.core.relay import accounts, seat_probe
from coreman.runtime.worker.chat.capacity import CONTINUE_NOTE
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
from tests.integration.test_rate_limit_switch import _creator_identity
from tests.integration.worker_helpers import build_ctx, seed_bot, turn_block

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


async def continuation(session: AsyncSession, origin: Task) -> Task:
    row = await session.scalar(
        select(Task)
        .where(Task.dedupe_key == f"auto-continue:{origin.id}")
        .execution_options(populate_existing=True)
    )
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


async def test_message_in_an_already_waiting_session_is_still_told_it_is_waiting(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    # 先由一条旁听插话记下这个会话的「等额度」事件（它自己照旧开轮，不发说明）。
    o = await chat_task(db_session, bot, "群里有人在聊")
    row = await task_row(db_session, o.id)
    row.payload = {**row.payload, "origin": "observe"}
    await db_session.commit()
    o.payload = dict(row.payload)
    intake = SimpleNamespace(bot=bot, session_key=o.session_key)
    assert await ChatTaskHandler()._capacity_before_turn(build_ctx(db_engine, o), intake) is False  # type: ignore[arg-type]
    assert await outcomes(db_session) == ["waiting"] and await sent(db_session) == []
    # 同会话的普通消息：事件已有（first 为假），照样要告诉发消息的人一次，说「还没恢复」。
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert await sent(db_session) == [msg("auto_switch_still_waiting")]
    # 再被认领：不重复说。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert await sent(db_session) == [msg("auto_switch_still_waiting")]


async def test_each_plain_message_in_a_waiting_session_gets_one_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    fake = FakeRelay("normal")
    first = await chat_task(db_session, bot, "第一条")
    await run(db_engine, first, fake)
    second = await chat_task(db_session, bot, "第二条")
    await run(db_engine, second, fake)
    one, two = await sent(db_session)
    assert one.startswith("各运行时的额度都用完了，预计") and two == msg(
        "auto_switch_still_waiting"
    )
    assert fake.requests == []


async def test_turn_cancelled_before_it_is_put_back_finishes_as_cancelled(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()

    async def not_deferred(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr(tasks, "defer", not_deferred)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    done = await task_row(db_session, t.id)
    assert fake.requests == [] and done.status == "cancelled"
    assert await sent(db_session) == []


async def test_feishu_notice_quotes_the_message_with_text_not_markdown(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    intake = SimpleNamespace(
        bot=SimpleNamespace(id=bot.id, platform="feishu"),
        chat_id="oc_li",
        inbound=SimpleNamespace(reply_context={"message_id": "om_1"}),
    )
    await ChatTaskHandler()._say_waiting(db_session, build_ctx(db_engine, t), intake, "稍等")  # type: ignore[arg-type]
    await db_session.commit()
    item = await db_session.scalar(select(OutboxItem))
    assert item is not None
    assert item.payload == {"text": "稍等", "_reply": True}
    assert item.target == {"chat_id": "oc_li", "message_id": "om_1"}


async def test_api_client_turn_is_never_put_back_and_gets_no_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    row = await task_row(db_session, t.id)
    row.payload = {**row.payload, "api_client": "intake"}
    await db_session.commit()
    t.payload = dict(row.payload)
    fake = FakeRelay("normal")
    await run(db_engine, t, fake)
    # 业务系统的任务不在这里换：账号已知用完也照旧开这一轮。
    assert agent.calls == [] and len(fake.requests) == 1
    assert await sent(db_session) == [] and await outcomes(db_session) == []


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


# ---- 轮中撞限 ----


async def test_limit_hit_switches_seat_and_continues_the_same_message(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    await _creator_identity(db_session, bot)
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay("rate_limit"))
    # 这一轮的回复位置只有一行状态：没有英文告示、额度表和切换卡。
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("auto_switch_continuing") and s.pending_card is None
    assert TABLE not in s.final_text
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    failed = await task_row(db_session, t.id)
    assert (failed.status, failed.error_code) == ("failed", "rate_limited")
    # 换了席位。
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert await outcomes(db_session) == ["switched"]
    # 同一个会话里另排了一轮，带着原消息。
    more = await continuation(db_session, t)
    assert (more.kind, more.status, more.session_key) == ("chat", "queued", t.session_key)
    assert more.inbound_event_id == t.inbound_event_id
    assert more.payload["continue_after_limit"] == 1 and more.payload["serialize_session"] is True
    assert more.payload["message"] == t.payload["message"]
    assert more.run_after <= datetime.now(UTC) + timedelta(seconds=1)
    # 续跑的一轮：原生会话还在，本轮说明告诉模型接着做；这一轮正常回答。
    fake = FakeRelay("normal")
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    await run(db_engine, claimed, fake)
    (body,) = fake.requests
    assert CONTINUE_NOTE in turn_block(body)
    assert (await task_row(db_session, more.id)).status == "succeeded"
    reply = await stream_of(db_session, more.id)
    # 企业微信上原消息的 req_id 已被上一轮用掉：续跑的回复走主动推送。
    assert reply.delivery_mode == "proactive"
    assert reply.final_text.endswith(msg("done_suffix"))


async def test_limit_hit_with_another_runtime_queues_the_switch_and_the_continuation(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    before = datetime.now(UTC)
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("auto_switch_continuing")
    switch = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert switch is not None and switch.payload["target_relay_server_id"] == str(spare.id)
    assert switch.payload["auto"]["trigger"] == "limit_hit"
    more = await continuation(db_session, t)
    # 续跑排在换实例之后：先等一小会儿，员工进入迁移后任务本来就不会被认领。
    assert more.run_after > before + timedelta(seconds=10)
    assert more.payload["continue_after_limit"] == 1
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


async def test_limit_hit_with_nowhere_to_go_waits_and_says_when(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    before = datetime.now(UTC)
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    # 撞限后账号记了半小时后再试（没有哪个窗口到 90%）。
    assert s.final_text.startswith("各运行时的额度都用完了，预计 2") and TABLE not in s.final_text
    assert s.final_text.endswith("不用重发") and s.pending_card is None
    more = await continuation(db_session, t)
    assert timedelta(minutes=28) < more.run_after - before < timedelta(minutes=32)
    assert more.payload["quota_wait_since"]
    assert await outcomes(db_session) == ["waiting"]
    # 到点续跑又撞限：同一次事件不再报时间，只说还在等。
    await db_session.execute(
        update(Task).where(Task.id == more.id).values(run_after=datetime.now(UTC))
    )
    row = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    await run(db_engine, claimed, FakeRelay("rate_limit"))
    again = await stream_of(db_session, more.id)
    assert again.final_text == msg("auto_switch_still_waiting")
    third = await continuation(db_session, more)
    assert third.payload["continue_after_limit"] == 2
    assert third.payload["quota_wait_since"] == more.payload["quota_wait_since"]


async def test_continuation_that_keeps_hitting_the_limit_stops_switching(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    row = await task_row(db_session, t.id)
    row.payload = {**row.payload, "continue_after_limit": 3}
    await db_session.commit()
    t.payload = dict(row.payload)
    await run(db_engine, t, FakeRelay("rate_limit"))
    # 这条消息已经换过三次：不再换，只等。
    assert agent.calls == []
    s = await stream_of(db_session, t.id)
    assert s.final_text.startswith("各运行时的额度都用完了")
    more = await continuation(db_session, t)
    assert more.payload["continue_after_limit"] == 4
    assert more.run_after > datetime.now(UTC) + timedelta(minutes=20)


@pytest.mark.parametrize("mode", ["off", "observe"])
async def test_limit_hit_keeps_the_table_and_card_when_not_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    bot, _, _, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), mode=mode, exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    idle = await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    # 与没有自动切换时一样：英文告示、额度表，管理员收到切换卡；不换、不续跑。
    assert "You've hit your limit" in s.final_text and TABLE in s.final_text
    assert s.pending_card is not None
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and st.state["target_relay_id"] == str(idle.id)
    assert agent.calls == []
    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
    assert queued.scalars().all() == []
    assert await outcomes(db_session) == ([] if mode == "off" else ["observed"])


async def test_bot_that_opted_out_keeps_the_card_even_when_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await other_relay(db_session, "node-2")
    bot.auto_switch = "off"
    await db_session.commit()
    await _creator_identity(db_session, bot)
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    assert TABLE in s.final_text and s.pending_card is not None
    assert agent.calls == [] and await outcomes(db_session) == []


async def test_first_reply_after_a_switch_that_changed_the_model_names_it_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    await db_session.commit()
    first = await chat_task(db_session, bot, "你好")
    await run(db_engine, first, FakeRelay("normal"))
    # 自动切换换了模型之后（换了底座，或目标实例不提供原来的模型），这个会话被标记。
    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
    await db_session.commit()
    second = await chat_task(db_session, bot, "接着说")
    await run(db_engine, second, FakeRelay("normal"))
    s = await stream_of(db_session, second.id)
    line = msg("auto_switch_model_changed", model="codex/demo")
    assert line == "额度原因，已改用 codex/demo 接着处理"
    assert s.final_text.endswith("\n\n" + line + msg("done_suffix"))
    third = await chat_task(db_session, bot, "再说")
    await run(db_engine, third, FakeRelay("normal"))
    assert line not in (await stream_of(db_session, third.id)).final_text


@pytest.mark.usefixtures("assistant_master")
async def test_limit_notice_in_a_sandboxed_assistant_turn_never_switches(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """个人助理的一轮在沙箱里跑：流里的额度告示可能是沙箱里的进程伪造的，不能凭它换席位。"""
    from coreman.core.db.models import RelayServer
    from tests.integration.test_assistant_turn_dispatch import assistant_chat

    bot, task = await assistant_chat(db_session)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    listed = [seat("default", "a@example.com", active=True), seat(S1, "b@example.com")]
    provider = relay.model_provider
    await bring_online(
        db_session,
        node,
        {**node.capabilities, provider: {**node.capabilities[provider], **backend(*listed)}},
    )
    # 两个账号都有余量：开轮前不会换。
    await account_quota(db_session, provider, "a@example.com", used=(40, 40))
    await account_quota(db_session, provider, "b@example.com")
    await set_mode(db_session, "on")
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    fake = FakeRelay("rate_limit")
    await run(db_engine, task, fake)
    assert fake.requests and fake.requests[0]["sandbox"] is True
    failed = await task_row(db_session, task.id)
    assert (failed.status, failed.error_code) == ("failed", "rate_limited")
    # 没有换席位、没有记录、没有另排一轮；这一轮照旧收尾。
    assert agent.calls == [] and await outcomes(db_session) == []
    await db_session.refresh(node)
    assert accounts.active_seat(node, provider) == "default"
    others = await db_session.execute(select(Task.id).where(Task.id != task.id))
    assert others.scalars().all() == []
    s = await stream_of(db_session, task.id)
    assert s.final_text != msg("auto_switch_continuing")


@pytest.mark.parametrize("problem", ["error", "slow"])
async def test_switch_that_fails_or_is_too_slow_falls_back_to_the_table_and_card(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
    await account_quota(db_session, "claude", "b@example.com")
    idle = await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)

    async def broken(*args: object, **kwargs: object) -> auto_switch_act.Act:
        if problem == "error":
            raise RuntimeError("boom")
        await asyncio.sleep(0.4)
        return auto_switch_act.Act("seat")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", broken)
    monkeypatch.setattr(auto_switch_act, "TURN_BUDGET_SECONDS", 0.05)
    t = await chat_task(db_session, bot, "跑一下报表")
    await asyncio.wait_for(run(db_engine, t, FakeRelay("rate_limit")), timeout=10)
    # 自动切换没给出结论：和没开时一样，英文告示、额度表、切换卡，一样不少。
    s = await stream_of(db_session, t.id)
    assert "You've hit your limit" in s.final_text and TABLE in s.final_text
    assert s.pending_card is not None
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and st.state["target_relay_id"] == str(idle.id)
    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
    assert queued.scalars().all() == []
    await asyncio.sleep(0.5)


async def test_continuation_that_cannot_be_queued_falls_back_to_the_table(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(tasks, "enqueue", boom)
    await run(db_engine, t, FakeRelay("rate_limit"))
    # 席位换了，但续跑没排上：不能告诉使用者「接着做」，照旧给告示和额度表。
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    s = await stream_of(db_session, t.id)
    assert s.final_text != msg("auto_switch_continuing") and TABLE in s.final_text


async def test_reply_is_delivered_even_when_the_model_notice_cannot_be_read(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    await db_session.commit()
    first = await chat_task(db_session, bot, "你好")
    await run(db_engine, first, FakeRelay("normal"))
    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
    await db_session.commit()

    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(sessions, "take_switch_notice", boom)
    second = await chat_task(db_session, bot, "接着说")
    await run(db_engine, second, FakeRelay("normal"))
    assert (await task_row(db_session, second.id)).status == "succeeded"
    s = await stream_of(db_session, second.id)
    assert s.final_text.endswith(msg("done_suffix")) and "codex/demo" not in s.final_text
