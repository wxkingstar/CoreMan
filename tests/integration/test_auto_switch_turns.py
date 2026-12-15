"""自动切换在对话里的两个触发点：开轮前先换，轮中撞限后换完自动续上。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act, switch_relay
from coreman.core.bus import tasks
from coreman.core.chat import interactions, sessions
from coreman.core.db.models import (
    AutoSwitchEvent,
    ChatSession,
    InteractionState,
    OutboxItem,
    RuntimeAccount,
    RuntimeNode,
    Task,
)
from coreman.core.i18n.messages import msg
from coreman.core.relay import accounts, seat_probe
from coreman.runtime.worker.chat import capacity
from coreman.runtime.worker.chat.capacity import (
    CONTINUE_NOTE,
    INTERRUPTED_NOTE,
)
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.fakes import fake_relay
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
# 撞限、没有自动切换接手时正文里的说明（假运行时的告示没写时区，不带恢复时间）：
# 没有切换权限的人一句，有权限的人一句。
LIMITED = msg("quota_exhausted") + msg("quota_exhausted_next")
LIMITED_ADMIN = msg("quota_exhausted") + msg("quota_exhausted_next_admin")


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
    # 同会话的普通消息：事件已有（first 为假），照样要告诉发消息的人一次，而且说恢复时间——
    # 它自己还没听过。
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    (text,) = await sent(db_session)
    assert text.startswith("各运行时的额度都用完了，预计") and text != msg(
        "auto_switch_still_waiting"
    )
    # 再被认领：不重复说。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert await sent(db_session) == [text]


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
    assert one.startswith("各运行时的额度都用完了，预计")
    assert two.startswith("各运行时的额度都用完了，预计")
    assert fake.requests == []


async def test_waiting_behind_a_switch_for_more_than_seven_days_gives_up(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    t = await chat_task(db_session, bot, "你好")
    row = await task_row(db_session, t.id)
    since = datetime.now(UTC) - timedelta(days=30)
    row.payload = {**row.payload, "quota_wait_since": since.isoformat()}
    # 换实例的作业一直没做完。
    await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="relay_switch"))
    await db_session.commit()
    t.payload = dict(row.payload)
    fake = FakeRelay("normal")
    await run(db_engine, t, fake)
    assert fake.requests == []
    done = await task_row(db_session, t.id)
    assert (done.status, done.error_code) == ("failed", "quota_wait_expired")
    assert await sent(db_session) == [msg("auto_switch_wait_expired")]


async def test_message_that_waited_behind_a_switch_is_told_once_when_it_waits_for_quota(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 先等换实例的作业：不说什么，但从这时起算等了多久。
    waiting = await task_row(db_session, t.id)
    assert waiting.status == "queued" and waiting.payload["quota_wait_since"]
    assert await sent(db_session) == []
    # 作业没换成，别处也没地方了：改为等额度，告诉发消息的人一次。
    switch = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert switch is not None
    await tasks.finish(db_session, switch.id, status="cancelled")
    spare.is_active = False
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, t.id), fake)
    (text,) = await sent(db_session)
    assert text.startswith("各运行时的额度都用完了，预计")
    after = await task_row(db_session, t.id)
    assert after.payload["quota_wait_since"] == waiting.payload["quota_wait_since"]
    # 再被认领：不再说。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert await sent(db_session) == [text] and fake.requests == []


async def _queued_switch_job(session: AsyncSession, bot_id: uuid.UUID, payload: dict) -> Task:
    """这位员工排着、还没开始做的一个切换作业。"""
    job = await tasks.enqueue(
        session,
        tasks.NewTask(bot_id=bot_id, kind="relay_switch", lane="normal", payload=payload),
    )
    assert job is not None
    await session.commit()
    return job


async def test_message_waiting_for_a_queued_evacuation_job_is_told_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import evacuate

    bot, _, node, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    # 管理员在迁出这台节点：这位员工的作业排在别人后面，还没开始。
    await _queued_switch_job(
        db_session, bot.id, {"origin": evacuate.ORIGIN, evacuate.NODE_KEY: str(node.id)}
    )
    await run(db_engine, t, fake)
    # 照旧排在后面等作业（不插队），但告诉发消息的人一次：在等着迁到别的运行时。
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert await sent(db_session) == [msg("auto_switch_waiting_evacuation")]
    # 再被认领、接着等：不再说第二遍。
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert await sent(db_session) == [msg("auto_switch_waiting_evacuation")]
    # 没有另排作业。
    rows = await db_session.scalars(select(Task.id).where(Task.kind == "relay_switch"))
    assert len(list(rows)) == 1


async def test_message_waiting_for_another_switch_job_is_not_told(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch)
    await other_relay(db_session, "node-2")
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    # 管理台发起的切换排着：和以前一样不出声地等。
    await _queued_switch_job(db_session, bot.id, {"origin": "admin"})
    await run(db_engine, t, fake)
    await run(db_engine, await reclaim(db_session, t.id), fake)
    assert fake.requests == [] and (await task_row(db_session, t.id)).status == "queued"
    assert await sent(db_session) == []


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
    assert CONTINUE_NOTE in turn_block(body) and INTERRUPTED_NOTE not in turn_block(body)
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


async def test_message_continued_three_times_gets_the_usual_limit_output(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    row = await task_row(db_session, t.id)
    row.payload = {**row.payload, "continue_after_limit": auto_switch_act.MAX_SWITCHES}
    await db_session.commit()
    t.payload = dict(row.payload)
    await run(db_engine, t, FakeRelay("rate_limit"))
    # 已经自动续跑了三次：即使还有空席位也不再换、不再续跑，照旧给额度用完的说明
    # （发消息的人没有切换权限，不附额度表）。
    assert agent.calls == [] and await outcomes(db_session) == []
    s = await stream_of(db_session, t.id)
    assert s.final_text.endswith(LIMITED) and TABLE not in s.final_text
    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
    assert queued.scalars().all() == []


class SeatSwitchingRelay(FakeRelay):
    """撞限的一轮进行中，节点的当前席位被换成了 S1（旧节点不在流里报席位）。"""

    def __init__(self, engine: AsyncEngine, node_id: uuid.UUID) -> None:
        super().__init__("rate_limit")
        self.engine, self.node_id = engine, node_id

    async def _handle(self, request):  # type: ignore[no-untyped-def]
        if request.url.path == "/v1/chat/completions":
            async with AsyncSession(self.engine, expire_on_commit=False) as other:
                node = await other.get(RuntimeNode, self.node_id)
                assert node is not None
                listed = [seat("default", "a@example.com"), seat(S1, "b@example.com", active=True)]
                await bring_online(other, node, {"claude": backend(*listed), "codex": backend()})
                await other.commit()
        return await super()._handle(request)


async def test_limit_hit_without_a_seat_frame_marks_the_seat_the_turn_started_on(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, node, _ = await scene(
        db_session, monkeypatch, seat(S1, "b@example.com"), mode="observe", exhausted=False
    )
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, SeatSwitchingRelay(db_engine, node.id))
    rows = {
        row.account: row
        for row in await db_session.scalars(
            select(RuntimeAccount).execution_options(populate_existing=True)
        )
    }
    # 撞限的是开流时的席位（a），不是这一轮进行中换上来的新席位（b）。
    assert rows["a@example.com"].exhausted_until is not None
    assert rows["b@example.com"].exhausted_until is None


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
    # 与没有自动切换时一样：额度用完的说明、额度表，管理员收到切换卡；不换、不续跑。
    assert LIMITED_ADMIN in s.final_text and TABLE in s.final_text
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
    # 自动切换换了模型之后（换了底座，或目标实例不提供原来的模型），这个会话被标记；记的是
    # 换完之后员工用的模型。
    assert msg("auto_switch_model_changed", model="codex/demo") == (
        "额度原因，已改用 codex/demo 接着处理"
    )
    await sessions.mark_switch_notice(db_session, bot.id, bot.model)
    await db_session.commit()
    second = await chat_task(db_session, bot, "接着说")
    await run(db_engine, second, FakeRelay("normal"))
    s = await stream_of(db_session, second.id)
    line = msg("auto_switch_model_changed", model=bot.model)
    assert s.final_text.endswith("\n\n" + line + msg("done_suffix"))
    third = await chat_task(db_session, bot, "再说")
    await run(db_engine, third, FakeRelay("normal"))
    assert line not in (await stream_of(db_session, third.id)).final_text


async def test_notice_naming_a_model_this_turn_did_not_run_on_is_dropped_silently(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    await db_session.commit()
    first = await chat_task(db_session, bot, "你好")
    await run(db_engine, first, FakeRelay("normal"))
    # 记下之后员工又被换了模型（比如管理员手动换回来）：那句话已经不对了。
    await sessions.mark_switch_notice(db_session, bot.id, "codex/other")
    await db_session.commit()
    second = await chat_task(db_session, bot, "接着说")
    await run(db_engine, second, FakeRelay("normal"))
    s = await stream_of(db_session, second.id)
    assert "codex/other" not in s.final_text and s.final_text.endswith(msg("done_suffix"))
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None and row.switch_notice is None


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
    # 自动切换没给出结论：和没开时一样，额度用完的说明、额度表、切换卡，一样不少。
    s = await stream_of(db_session, t.id)
    assert LIMITED_ADMIN in s.final_text and TABLE in s.final_text
    assert s.pending_card is not None
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and st.state["target_relay_id"] == str(idle.id)
    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
    assert queued.scalars().all() == []
    await asyncio.sleep(0.5)


async def test_continuation_that_cannot_be_queued_falls_back_to_the_usual_limit_output(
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
    # 席位换了，但续跑没排上：不能告诉使用者「接着做」，照旧给额度用完的说明
    # （发消息的人没有切换权限，不附额度表）。
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    s = await stream_of(db_session, t.id)
    assert s.final_text.endswith(LIMITED) and TABLE not in s.final_text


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


# ---- 续跑的上限、带不过去会话的续跑、队列状态 ----


async def _hit_then_claim_continuation(
    db_engine: AsyncEngine, db_session: AsyncSession, t: Task
) -> Task:
    await run(db_engine, t, FakeRelay("rate_limit"))
    more = await continuation(db_session, t)
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    return claimed


async def test_healthy_outcome_reruns_the_message_at_most_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节点一直报告平台不认的席位：每次撞限都得 healthy，只能重跑一次，不能无限立即重排。"""
    bot, _, _, agent = await scene(db_session, monkeypatch, exhausted=False)
    idle = await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)

    async def always_healthy(*args: object, **kwargs: object) -> auto_switch_act.Act:
        return auto_switch_act.Act("healthy")

    monkeypatch.setattr(auto_switch_act, "ensure_capacity", always_healthy)
    t = await chat_task(db_session, bot, "跑一下报表")
    second = await _hit_then_claim_continuation(db_engine, db_session, t)
    assert second.payload["continue_after_limit"] == 1
    await run(db_engine, second, FakeRelay("rate_limit"))
    # 第二次撞限：今天的输出（额度用完的说明、额度表、切换卡），不再另排。
    s = await stream_of(db_session, second.id)
    assert LIMITED_ADMIN in s.final_text and TABLE in s.final_text
    assert s.pending_card is not None
    st = await interactions.get_open(
        db_session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
    )
    assert st is not None and st.state["target_relay_id"] == str(idle.id)
    queued = await db_session.execute(
        select(Task.id).where(Task.dedupe_key == f"auto-continue:{second.id}")
    )
    assert queued.scalars().all() == [] and agent.calls == []


async def test_continuation_does_not_get_a_fresh_switch_budget_before_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await other_relay(db_session, "node-2")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    row = await task_row(db_session, t.id)
    row.payload = {**row.payload, "continue_after_limit": auto_switch_act.MAX_SWITCHES}
    await db_session.commit()
    await run(db_engine, await task_row(db_session, t.id), FakeRelay("normal"))
    # 当前账号用完、别处有席位也有实例：这条消息已续跑三次，只等不换。
    assert agent.calls == []
    jobs = await db_session.execute(select(Task.id).where(Task.kind == "relay_switch"))
    assert jobs.scalars().all() == []


async def _interrupt(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    partial: str,
    *,
    native: bool,
) -> Task:
    """撞限的一轮：后端先回了 `partial`，再回额度告示。返回已经认领的续跑任务。
    `native=False` 时会话带不过去（换了底座）。"""
    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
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
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "partial_then_limit",
        lambda: [
            *([fake_relay._text(partial)] if partial else []),
            fake_relay._text("\nYou've hit your limit · resets 3pm"),
            fake_relay.FINISH,
            fake_relay.DONE,
        ],
    )
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay("partial_then_limit"))
    assert (await stream_of(db_session, t.id)).final_text == msg("auto_switch_continuing")
    if not native:
        await db_session.execute(
            update(ChatSession)
            .where(ChatSession.bot_id == bot.id)
            .values(inherited_from=uuid.uuid4())
        )
        await db_session.commit()
    more = await continuation(db_session, t)
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    return claimed


async def _interrupted_run(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    partial: str,
    *,
    native: bool,
) -> tuple[Task, FakeRelay]:
    """撞限一轮之后，把续跑那一轮真的跑起来。"""
    claimed = await _interrupt(db_session, db_engine, monkeypatch, partial, native=native)
    fake = FakeRelay("normal")
    await run(db_engine, claimed, fake)
    return claimed, fake


async def test_continuation_that_cannot_resume_the_session_hears_what_was_already_said(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed, fake = await _interrupted_run(
        db_engine, db_session, monkeypatch, "已写入 3 条记录", native=False
    )
    block = turn_block(fake.requests[0])
    # 带的是被打断那一轮真的回过的话，不是使用者看到的那行状态。
    assert INTERRUPTED_NOTE in block and "已写入 3 条记录" in block
    assert msg("auto_switch_continuing") not in block
    assert CONTINUE_NOTE not in block and "You've hit your limit" not in block
    assert (await task_row(db_session, claimed.id)).status == "succeeded"


async def test_interrupted_text_is_cut_to_its_last_2000_characters(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fake = await _interrupted_run(
        db_engine, db_session, monkeypatch, "A" * 1500 + "B" * 2000, native=False
    )
    block = turn_block(fake.requests[0])
    assert "B" * 2000 in block and "B" * 2001 not in block and "A" * 50 not in block


async def test_unreadable_interrupted_text_leaves_the_note_alone_and_the_turn_runs(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    claimed = await _interrupt(db_session, db_engine, monkeypatch, "已写入 3 条记录", native=False)
    monkeypatch.setattr(capacity, "select", broken)
    fake = FakeRelay("normal")
    await run(db_engine, claimed, fake)
    block = turn_block(fake.requests[0])
    assert INTERRUPTED_NOTE in block and "已写入 3 条记录" not in block
    assert (await task_row(db_session, claimed.id)).status == "succeeded"


async def test_continuation_runs_as_its_own_turn_after_a_message_sent_meanwhile(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker.chat.capacity import CapacityStage
    from tests.integration.test_busy_merge import _claim, _say

    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    original = CapacityStage._continue_after_limit
    meanwhile: list[Task] = []

    async def with_a_message_meanwhile(self, ctx, pre, verdict, out):  # type: ignore[no-untyped-def]
        # 被打断的那一轮还在跑时，同一个人又发了一条。
        meanwhile.append(await _say(db_session, bot, "另外再查一下库存"))
        return await original(self, ctx, pre, verdict, out)

    monkeypatch.setattr(CapacityStage, "_continue_after_limit", with_a_message_meanwhile)
    first = await _say(db_session, bot, "先跑一下报表")
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == first.id
    await run(db_engine, claimed, FakeRelay("rate_limit"))
    monkeypatch.setattr(CapacityStage, "_continue_after_limit", original)
    more = await continuation(db_session, first)
    (later,) = meanwhile
    assert later.id < more.id
    # 先跑中途发来的那条，自己一轮，不把续跑并进来。
    turn = await _claim(db_session)
    assert turn is not None and turn.id == later.id
    fake = FakeRelay("normal")
    await run(db_engine, turn, fake)
    (body,) = fake.requests
    assert "先跑一下报表" not in str(body["messages"][1]["content"])
    # 再跑续跑：单独一轮，带着续跑的说明。
    again = await _claim(db_session)
    assert again is not None and again.id == more.id
    fake = FakeRelay("normal")
    await run(db_engine, again, fake)
    (body,) = fake.requests
    block = turn_block(body)
    assert CONTINUE_NOTE in block or INTERRUPTED_NOTE in block
    assert "另外再查一下库存" not in str(body["messages"][1]["content"])
    errors = await db_session.execute(select(Task.error_code).where(Task.kind == "chat"))
    assert "merged" not in list(errors.scalars())


async def test_continuation_leaves_the_queue_state_of_the_original_behind(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    row = await task_row(db_session, t.id)
    row.payload = {
        **row.payload,
        "busy_offer": True,
        "interrupted_previous_task": 7,
        "background_waited": True,
        "background_hold": "12",
        "background_offer": True,
        "queued_migrating": True,
    }
    await db_session.commit()
    t.payload = dict(row.payload)
    await run(db_engine, t, FakeRelay("rate_limit"))
    more = await continuation(db_session, t)
    for key in (
        "busy_offer",
        "interrupted_previous_task",
        "background_waited",
        "background_hold",
        "background_offer",
        "queued_migrating",
    ):
        assert key not in more.payload
    assert more.payload["message"] == t.payload["message"]


async def test_wecom_continuation_reply_is_pushed_to_the_user(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    claimed, _ = await _interrupted_run(db_engine, db_session, monkeypatch, "", native=True)
    reply = await stream_of(db_session, claimed.id)
    assert reply.delivery_mode == "proactive"
    pushed = [
        i for i in (await db_session.execute(select(OutboxItem))).scalars() if i.platform == "wecom"
    ]
    assert any(
        reply.final_text.split(msg("done_suffix"))[0].strip()[:20]
        in str(i.payload.get("markdown") or i.payload.get("text") or "")
        for i in pushed
    ), [i.payload for i in pushed]


async def test_continuation_carries_the_messages_merged_into_the_interrupted_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.test_busy_merge import _claim, _say

    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    first = await _say(db_session, bot, "先跑一下报表")
    second = await _say(db_session, bot, "顺便把汇总也发我")
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == first.id
    await run(db_engine, claimed, FakeRelay("rate_limit"))
    # 第二条并进了被打断的那一轮。
    merged = await task_row(db_session, second.id)
    assert (merged.status, merged.error_code) == ("cancelled", "merged")
    more = await continuation(db_session, first)
    assert [m["text"] for m in more.payload["merged"]] == ["顺便把汇总也发我"]
    again = await _claim(db_session)
    assert again is not None and again.id == more.id
    fake = FakeRelay("normal")
    await run(db_engine, again, fake)
    (body,) = fake.requests
    text = str(body["messages"][1]["content"])
    assert "先跑一下报表" in text and "顺便把汇总也发我" in text


async def test_continuation_takes_only_the_batching_keys_from_the_task_row(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, seat(S1, "b@example.com"), exhausted=False)
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    # 认领时的那份载荷留在手上；认领之后这一轮在库里记下的：并进来的消息，和协作工具的计数
    # （只属于这一轮）。
    claimed_payload = dict(t.payload)
    db_session.expunge(t)
    at = datetime.now(UTC).isoformat()
    await db_session.execute(
        update(Task)
        .where(Task.id == t.id)
        .values(
            payload={
                **claimed_payload,
                "capacity_deferrals": 2,
                "merged": [{"text": "顺便把汇总也发我", "at": at}],
                "collaboration_budget": {"calls": 3},
                "collaboration_attempt_error": "boom",
                # 真的交接出去的一轮不会按撞限收尾，这里只看这个键不被带走。
                "collaboration_handoff": False,
            }
        )
    )
    await db_session.commit()
    assert t.payload == claimed_payload
    await run(db_engine, t, FakeRelay("rate_limit"))
    more = await continuation(db_session, t)
    assert [m["text"] for m in more.payload["merged"]] == ["顺便把汇总也发我"]
    for key in (
        "collaboration_budget",
        "collaboration_attempt_error",
        "collaboration_handoff",
        "capacity_deferrals",
    ):
        assert key not in more.payload


async def test_capacity_deferrals_do_not_use_up_the_session_busy_retries(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    # 上一轮一直停不下来（认领着却没人收尾）。
    await chat_task(db_session, bot, "first")
    t = await chat_task(db_session, bot, "second")
    fake = FakeRelay("normal")
    await run(db_engine, t, fake)
    for _ in range(2):
        await run(db_engine, await reclaim(db_session, t.id), fake)
    assert (await task_row(db_session, t.id)).payload["capacity_deferrals"] == 3
    # 额度恢复了，可上一轮还没停：和没等过额度的消息一样放回队列再等，不按会话忙失败。
    row = await db_session.get(RuntimeAccount, ("claude", "a@example.com"))
    assert row is not None
    row.exhausted_until = None
    await db_session.commit()
    again = await reclaim(db_session, t.id)
    assert again.attempts == 4
    handler = ChatTaskHandler()
    handler.SUPERSEDE_WAIT_SECONDS = 0.2
    handler.SUPERSEDE_RETRY_SECONDS = 600
    ctx = build_ctx(db_engine, again, relay_client_factory=lambda _r: fake.client())
    await handler.run(ctx)
    await ctx.chat_logs.drain(5)
    done = await task_row(db_session, t.id)
    assert done.status == "queued" and done.error_code is None
    assert fake.requests == []


async def test_card_submission_is_never_deferred_for_capacity(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.test_choice_submit import _run, _submit_task, _submitted_state

    bot, relay, _, agent = await scene(db_session, monkeypatch)
    await db_session.commit()
    st, _ = await _submitted_state(db_session, bot, relay)
    t = await _submit_task(db_session, bot, st)
    fake = FakeRelay("submit_round")
    await _run(db_engine, t, fake)
    # 账号用完、哪儿都没余量：提交不放回队列，这一轮照旧开，答案只处理一次。
    assert len(fake.requests) == 1 and agent.calls == []
    assert (await task_row(db_session, t.id)).status == "succeeded"
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    assert msg("choice_duplicate") not in await sent(db_session)
    assert not any("额度都用完了" in s for s in await sent(db_session))


async def test_card_submission_still_switches_seat_before_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.integration.test_choice_submit import _run, _submit_task, _submitted_state

    bot, relay, _, agent = await scene(db_session, monkeypatch, seat(S1, "b@example.com"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    st, _ = await _submitted_state(db_session, bot, relay)
    t = await _submit_task(db_session, bot, st)
    fake = FakeRelay("submit_round")
    await _run(db_engine, t, fake)
    assert agent.calls == [("seat-activate", {"seat_id": S1})]
    assert len(fake.requests) == 1 and (await task_row(db_session, t.id)).status == "succeeded"


async def test_non_plain_chat_turn_is_never_deferred_for_capacity(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch)
    await db_session.commit()
    t = await chat_task(db_session, bot, "接着做这件事")
    row = await task_row(db_session, t.id)
    row.payload = {**row.payload, "work_task_id": str(uuid.uuid4())}
    await db_session.commit()
    t.payload = dict(row.payload)
    intake = SimpleNamespace(bot=bot, session_key=t.session_key)
    held = await ChatTaskHandler()._capacity_before_turn(build_ctx(db_engine, t), intake)  # type: ignore[arg-type]
    # 任务会话的一轮：不放回队列、不发说明，照旧开（撞限就按原来的方式收尾）。
    assert held is False
    assert (await task_row(db_session, t.id)).status == "claimed"
    assert await sent(db_session) == []


async def test_waiting_longer_than_a_week_after_a_limit_hit_says_so_and_stops(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    await db_session.commit()
    t = await chat_task(db_session, bot, "跑一下报表")
    row = await task_row(db_session, t.id)
    since = datetime.now(UTC) - auto_switch_act.WAIT_MAX - timedelta(hours=1)
    row.payload = {**row.payload, "quota_wait_since": since.isoformat()}
    await db_session.commit()
    t.payload = dict(row.payload)
    await run(db_engine, t, FakeRelay("rate_limit"))
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("auto_switch_wait_expired") and s.pending_card is None
    queued = await db_session.execute(select(Task.id).where(Task.id != t.id))
    assert queued.scalars().all() == []


# ---- 只改绑定：目标看得到同一份工作目录 ----

STATUS = "session-mirror-status"
COPY = ["ping", "ping", "session-export", "session-read", "session-import"]


def acknowledged(monkeypatch: pytest.MonkeyPatch, scenario: str) -> str:
    """同一个场景，但节点在流的第一帧里确认这一轮结束后会做状态镜像。返回新场景的名字。"""
    first = fake_relay._chunk(
        None, usage=None, extra={"x_runtime": {"seat_id": "default", "state_mirror": True}}
    )
    name = f"{scenario}_mirrored"
    monkeypatch.setitem(
        fake_relay.SCENARIOS, name, lambda: [first, *fake_relay.SCENARIOS[scenario]()]
    )
    return name


async def test_exhausted_account_rebinds_and_the_turn_runs_at_once_on_the_new_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.db.models import ChatLog
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)
    fake = FakeRelay("normal")
    t = await chat_task(db_session, bot, "你好")
    await run(db_engine, t, fake)
    # 没有放回队列、没有排切换作业：改了绑定，这一轮当场在新实例上跑完。
    assert len(fake.requests) == 1
    done = await task_row(db_session, t.id)
    assert done.status == "succeeded" and done.payload["auto_switches"] == 1
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == t.id))
    assert log is not None and log.relay_server_id == spare.id
    assert await outcomes(db_session) == ["switched"] and await sent(db_session) == []


@pytest.mark.parametrize("carried", ["mirror", "copy", "text"])
async def test_limit_hit_rebinds_and_the_continuation_follows_the_session(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    carried: str,
) -> None:
    """撞限后当场改绑定，续跑马上开始。会话怎么带过去有三种：两头节点当场确认了镜像（直接续）；
    没有镜像，续跑开轮前照原来的方式把会话文件搬过来（照样原生续）；搬不过来（换新会话、带上
    原对话，并告诉模型上一次做到一半）。"""
    from coreman.core.db.models import ChatLog
    from tests.integration.auto_switch_helpers import mirror_ready

    bot, relay, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    nodes = await mirror_ready(db_session, monkeypatch, relay, spare)
    await _creator_identity(db_session, bot)
    mirrored = carried == "mirror"
    normal = acknowledged(monkeypatch, "normal") if mirrored else "normal"
    hit = acknowledged(monkeypatch, "rate_limit") if mirrored else "rate_limit"
    # 先正常聊过一轮，再撞限。
    await run(db_engine, await chat_task(db_session, bot, "先问一句"), FakeRelay(normal))
    row = await db_session.scalar(select(ChatSession).where(ChatSession.bot_id == bot.id))
    assert row is not None
    native = row.relay_session_id
    if carried == "copy":
        nodes.files = {native: b'{"type":"user"}\n'}
    t = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, t, FakeRelay(hit))
    s = await stream_of(db_session, t.id)
    assert s.final_text == msg("auto_switch_continuing")
    await db_session.refresh(bot)
    assert bot.relay_server_id == spare.id
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
    probed = nodes.calls[:5]
    # 改绑时：做过镜像的会话当场问了两头节点；没做过的不问。
    assert nodes.calls[5:] == ([STATUS, STATUS] if mirrored else [])
    # 续跑马上可以认领（下面当场就认领到了）：不用等切换作业。
    more = await continuation(db_session, t)
    fake = FakeRelay("normal")
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == more.id
    await run(db_engine, claimed, fake)
    (body,) = fake.requests
    block = turn_block(body)
    if carried == "text":
        # 搬不过来：换新会话，首轮带上原对话，并告诉模型上一次做到一半。
        assert body["session_id"] != str(native)
        assert INTERRUPTED_NOTE in block and CONTINUE_NOTE not in block
        assert "先问一句" in block and not body.get("resume_fallback")
        assert nodes.calls == [*probed, *COPY[:3]]
    else:
        # 同一个原生会话在新实例上接着做；原对话只交给驱动备用，不进本轮说明。
        assert body["session_id"] == str(native)
        assert CONTINUE_NOTE in block and INTERRUPTED_NOTE not in block
        assert "先问一句" in body["resume_fallback"] and "先问一句" not in block
        # 当场确认过的续跑时不再连节点；没镜像的在续跑开轮前搬了一次。
        assert nodes.calls == [*probed, *([STATUS, STATUS] if mirrored else COPY)]
    assert (await task_row(db_session, more.id)).status == "succeeded"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == more.id))
    assert log is not None and log.relay_server_id == spare.id


async def test_next_turn_of_a_session_waits_for_the_previous_one_still_running_on_the_old_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只改绑定不等手上这一轮；同一个会话的下一轮开轮前照旧先等它结束（按会话串行，与员工绑定
    在哪个实例上无关），所以不会有两台实例同时写同一个原生会话。"""
    from coreman.core.db.models import ChatLog
    from coreman.runtime.worker.chat_handler import ChatTaskHandler

    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    # 这个会话的上一轮已被认领、正在原实例上跑。
    earlier = await chat_task(db_session, bot, "一个要跑很久的任务")
    # 员工这时被改绑到另一个实例（只改绑定：不隔离，也不等上一轮）。
    bot.relay_server_id = spare.id
    await db_session.commit()
    later = await chat_task(db_session, bot, "顺便问一下")
    fake = FakeRelay("normal")
    handler = ChatTaskHandler()
    handler.SUPERSEDE_WAIT_SECONDS = 0.3
    ctx = build_ctx(db_engine, later, relay_client_factory=lambda _r: fake.client())
    await handler.run(ctx)
    # 上一轮还没结束：这一轮没有开，放回队列稍后再认领。
    assert fake.requests == []
    assert (await task_row(db_session, later.id)).status == "queued"
    # 上一轮结束之后，这一轮才开，落在新实例上。
    await tasks.finish(db_session, earlier.id, status="cancelled")
    await db_session.commit()
    await run(db_engine, await reclaim(db_session, later.id), fake)
    assert len(fake.requests) == 1
    assert (await task_row(db_session, later.id)).status == "succeeded"
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == later.id))
    assert log is not None and log.relay_server_id == spare.id


# ---- 被打断那一轮做过什么：续跑的一轮看得到它的工具轨迹；与接续摘要并存时不重复 ----


async def _traced(db_session: AsyncSession, claimed: Task, trace: list[dict] | None) -> None:
    """给被打断的那一轮的对话记录补上（或去掉）工具轨迹。"""
    from coreman.core.db.models import ChatLog

    origin = int(str(claimed.dedupe_key).removeprefix("auto-continue:"))
    await db_session.execute(
        update(ChatLog).where(ChatLog.task_id == origin).values(tool_trace=trace)
    )
    await db_session.commit()


async def test_continuation_hears_which_tools_the_interrupted_turn_had_called(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker.chat.capacity import INTERRUPTED_TRACE

    claimed = await _interrupt(db_session, db_engine, monkeypatch, "已写入 3 条记录", native=False)
    calls = [{"tool": "Bash", "target": f"python load.py --part {i}"} for i in range(25)]
    await _traced(db_session, claimed, calls)
    fake = FakeRelay("normal")
    await run(db_engine, claimed, fake)
    block = turn_block(fake.requests[0])
    # 紧跟在中断前已回复的内容后面；太长只留最后 20 次。
    assert f"已写入 3 条记录\n{INTERRUPTED_TRACE}（更早的 5 次调用略）；" in block
    assert "Bash（python load.py --part 24）" in block and "--part 4）" not in block


async def test_continuation_without_a_trace_gets_the_same_note_as_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """被打断的那一轮没调过工具（或记录上没有轨迹，比如旧版本写的）：说明和以前一字不差。"""
    from coreman.runtime.worker.chat.capacity import INTERRUPTED_TRACE

    claimed = await _interrupt(db_session, db_engine, monkeypatch, "已写入 3 条记录", native=False)
    await _traced(db_session, claimed, None)
    fake = FakeRelay("normal")
    await run(db_engine, claimed, fake)
    block = turn_block(fake.requests[0])
    # 说明后面紧接着的是本轮块里的下一条（或块的结尾），没有多出来的一行。
    after = block.split(f"{INTERRUPTED_NOTE}\n已写入 3 条记录\n", 1)[1]
    assert after.startswith(("- ", "[/SYS_TURN"))
    assert INTERRUPTED_TRACE not in block


async def test_continuation_on_another_backend_gets_the_summary_and_the_interrupted_note_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换了底座后的续跑：接续摘要和中断说明各说各的，各出现一次；「不要重做」只由中断说明讲。"""
    from coreman.runtime.worker.chat.capacity import INTERRUPTED_TRACE
    from coreman.runtime.worker.chat_handler import ChatTaskHandler
    from tests.integration.handoff_helpers import SUMMARY, StubSummarizer

    claimed = await _interrupt(db_session, db_engine, monkeypatch, "已写入 3 条记录", native=False)
    await _traced(db_session, claimed, [{"tool": "Bash", "target": "python load.py"}])
    behind = uuid.uuid4()
    await db_session.execute(
        update(ChatSession)
        .where(ChatSession.bot_id == claimed.bot_id)
        .values(
            inherited_from=behind,
            lineage=[{"id": str(behind), "backend": "codex"}],
            handoff_summary=SUMMARY,
            handoff_summary_for=behind,
        )
    )
    await db_session.commit()
    fake = FakeRelay("normal")
    # 部署配了摘要模型（摘要已经写好，这一轮不会再去问它）。
    stub = StubSummarizer()
    ctx = build_ctx(
        db_engine,
        claimed,
        relay_client_factory=lambda _r: fake.client(),
        handoff_summarizer=stub,
    )
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    assert stub.transcripts == []
    block = turn_block(fake.requests[0])
    assert f"<handoff_summary>\n{SUMMARY}\n</handoff_summary>" in block
    assert block.count(INTERRUPTED_NOTE) == 1 and CONTINUE_NOTE not in block
    assert block.index("</handoff_summary>") < block.index(INTERRUPTED_NOTE)
    assert f"已写入 3 条记录\n{INTERRUPTED_TRACE}Bash（python load.py）" in block
    assert block.count("不要重做") == 1
    assert (await task_row(db_session, claimed.id)).status == "succeeded"
