"""两个进程同时改同一行：后到的等先到的提交，再按最新状态办，不盖掉人家的结果。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, outbox, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import BotLease, OutboxItem, ProcessInstance, Task, TaskStream
from coreman.core.db.session import make_session_factory
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.worker_helpers import seed_bot

Write = Callable[[AsyncSession], Awaitable[Any]]


async def in_turn(engine: AsyncEngine, first: Write, second: Write) -> Any:
    """`first` 写完还没提交时 `second` 动手，等它停在锁上再提交 `first`；返回 `second` 的结果。"""
    factory = make_session_factory(engine)

    async def later() -> Any:
        async with factory() as session:
            result = await second(session)
            await session.commit()
            return result

    async with asyncio.timeout(TIMEOUT), factory() as earlier:
        await first(earlier)
        running = asyncio.create_task(later())
        try:
            await waiting_on_locks(engine, [running])
            await earlier.commit()
            return await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def _fresh(session: AsyncSession, model: Any, key: Any) -> Any:
    await session.rollback()
    return await session.get(model, key, populate_existing=True)


async def _bot_id(session: AsyncSession) -> uuid.UUID:
    bot, _, _ = await seed_bot(session)
    await session.commit()
    return bot.id


# ---- 待发消息 ------------------------------------------------------------------------


async def _add(session: AsyncSession, bot_id: uuid.UUID, key: str) -> OutboxItem | None:
    return await outbox.add(
        session,
        bot_id=bot_id,
        platform="wecom",
        kind="send",
        dedupe_key=key,
        target={"chat_id": "c"},
        payload={"markdown": key},
    )


async def _item(session: AsyncSession, bot_id: uuid.UUID, key: str, **values: Any) -> int:
    item = await _add(session, bot_id, key)
    assert item is not None
    for name, value in values.items():
        setattr(item, name, value)
    await session.commit()
    return item.id


async def test_the_same_message_queued_by_two_processes_is_kept_once(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot_id = await _bot_id(db_session)

    async def queue_both(session: AsyncSession) -> list[bool]:
        return [await _add(session, bot_id, key) is not None for key in ("7:send:0", "7:send:1")]

    added = await in_turn(db_engine, lambda s: _add(s, bot_id, "7:send:0"), queue_both)
    # 撞上的那条不再入队，同一个事务里的另一条照常入队。
    assert added == [False, True]
    keys = select(OutboxItem.dedupe_key).order_by(OutboxItem.dedupe_key)
    assert list(await db_session.scalars(keys)) == ["7:send:0", "7:send:1"]


@pytest.mark.parametrize(
    "late",
    [
        pytest.param(lambda s, i: outbox.unknown_attempt(s, i, "no ack"), id="no-ack"),
        pytest.param(lambda s, i: outbox.fail(s, i, "bad token"), id="failed-for-good"),
        pytest.param(lambda s, i: outbox.defer(s, i, 60), id="held-by-rate-limit"),
    ],
)
async def test_a_message_just_confirmed_as_sent_is_not_sent_again(
    db_session: AsyncSession, db_engine: AsyncEngine, late: Callable[[AsyncSession, int], Any]
) -> None:
    item_id = await _item(db_session, await _bot_id(db_session), "7:send:0", status="sending")
    outcome = await in_turn(
        db_engine, lambda s: outbox.mark_sent(s, item_id), lambda s: late(s, item_id)
    )
    assert outcome is None
    item = await _fresh(db_session, OutboxItem, item_id)
    assert (item.status, item.attempts, item.last_error) == ("sent", 0, None)
    assert item.sent_at is not None


@pytest.mark.parametrize(
    ("first", "late"),
    [
        pytest.param(
            lambda s, i: outbox.unknown_attempt(s, i, "lost"),
            lambda s, i: outbox.unknown_attempt(s, i, "no ack"),
            id="put-back-then-no-ack",
        ),
        pytest.param(
            lambda s, i: outbox.unknown_attempt(s, i, "lost"),
            lambda s, i: outbox.defer(s, i, 3600),
            id="put-back-then-held",
        ),
        pytest.param(
            lambda s, i: outbox.fail(s, i, "bad token"),
            lambda s, i: outbox.fail(s, i, "bad params"),
            id="failed-twice",
        ),
    ],
)
async def test_an_attempt_already_settled_is_settled_only_once(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    first: Callable[[AsyncSession, int], Any],
    late: Callable[[AsyncSession, int], Any],
) -> None:
    """同一次尝试已经有了结论：后到的不再计一次、不改原因，也不推后下一次重发。"""
    item_id = await _item(db_session, await _bot_id(db_session), "7:send:0", status="sending")
    settled: list[Any] = []

    def seen(item: OutboxItem) -> tuple[Any, ...]:
        return item.status, item.attempts, item.last_error, item.not_before

    async def settle(session: AsyncSession) -> None:
        await first(session, item_id)
        row = await session.get(OutboxItem, item_id, populate_existing=True)
        assert row is not None and row.attempts == 1
        settled.append(seen(row))

    assert await in_turn(db_engine, settle, lambda s: late(s, item_id)) is None
    assert [seen(await _fresh(db_session, OutboxItem, item_id))] == settled


@pytest.mark.parametrize(
    ("retry_after", "status"), [(None, "failed"), (60, "pending")], ids=["dead", "queued-again"]
)
async def test_the_second_of_two_rejections_changes_nothing(
    db_session: AsyncSession, db_engine: AsyncEngine, retry_after: float | None, status: str
) -> None:
    """先到的退回已经判死或重新排队：后到的不能把它救活，也不再计一次。"""
    item_id = await _item(db_session, await _bot_id(db_session), "7:send:0", status="sent")
    outcome = await in_turn(
        db_engine,
        lambda s: outbox.rejected(s, item_id, error="first", retry_after=retry_after),
        lambda s: outbox.rejected(s, item_id, error="second", retry_after=5),
    )
    assert outcome is None
    item = await _fresh(db_session, OutboxItem, item_id)
    assert (item.status, item.attempts, item.last_error) == (status, 1, "first")


async def test_recovery_steps_around_a_message_being_confirmed(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """一条正在收尾：回收不停下等它，照样捡起别的；两个调度器同时回收，每条只算一次。"""
    bot_id = await _bot_id(db_session)
    lost = {"status": "sending", "not_before": datetime.now(UTC) - timedelta(hours=1)}
    confirmed = await _item(db_session, bot_id, "7:send:0", **lost)
    abandoned = await _item(db_session, bot_id, "8:send:0", **lost)
    factory = make_session_factory(db_engine)
    async with asyncio.timeout(TIMEOUT), factory() as gateway, factory() as one, factory() as two:
        for scheduler in (one, two):
            # 真停下等了就在这里报锁超时。
            await scheduler.execute(text("SET LOCAL lock_timeout = '1s'"))
        await outbox.mark_sent(gateway, confirmed)
        assert await outbox.recover_abandoned(one) == 1
        assert await outbox.recover_abandoned(two) == 0
        await gateway.commit()
        await one.commit()
        await two.commit()
    sent = await _fresh(db_session, OutboxItem, confirmed)
    assert (sent.status, sent.attempts) == ("sent", 0)
    again = await db_session.get(OutboxItem, abandoned, populate_existing=True)
    assert (again.status, again.attempts) == ("pending", 1)


# ---- 任务与回复流 ----------------------------------------------------------------------


async def _task(session: AsyncSession, bot_id: uuid.UUID, status: str) -> int:
    task = await tasks.enqueue(session, NewTask(bot_id=bot_id, kind="chat", session_key="u1"))
    assert task is not None
    task.status = status
    await session.commit()
    return task.id


async def test_the_same_task_queued_by_two_processes_is_kept_once(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot_id = await _bot_id(db_session)

    def queue(session: AsyncSession, key: str) -> Awaitable[Task | None]:
        return tasks.enqueue(session, NewTask(bot_id=bot_id, kind="chat", dedupe_key=key))

    async def queue_both(session: AsyncSession) -> list[bool]:
        return [await queue(session, key) is not None for key in ("k1", "k2")]

    assert await in_turn(db_engine, lambda s: queue(s, "k1"), queue_both) == [False, True]
    keys = select(Task.dedupe_key).order_by(Task.dedupe_key)
    assert list(await db_session.scalars(keys)) == ["k1", "k2"]


async def test_a_task_that_just_finished_is_neither_cancelled_nor_queued_again(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot_id = await _bot_id(db_session)
    late: tuple[Callable[[AsyncSession, int], Awaitable[bool]], ...] = (
        lambda s, i: tasks.request_cancel(s, i, "user_stop"),
        lambda s, i: tasks.defer(s, i, seconds=5),
    )
    for act in late:
        task_id = await _task(db_session, bot_id, "running")
        hit = await in_turn(
            db_engine,
            lambda s, i=task_id: tasks.finish(s, i, status="succeeded"),
            lambda s, i=task_id, act=act: act(s, i),
        )
        assert hit is False
        task = await _fresh(db_session, Task, task_id)
        assert (task.status, task.cancel_requested_at) == ("succeeded", None)


async def test_a_stop_that_landed_first_is_kept(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """刚被叫停：后来的取消不改原因，放回队列也不成，留着按取消收尾。"""
    bot_id = await _bot_id(db_session)
    late: tuple[Callable[[AsyncSession, int], Awaitable[bool]], ...] = (
        lambda s, i: tasks.request_cancel(s, i, "superseded"),
        lambda s, i: tasks.defer(s, i, seconds=5),
    )
    for act in late:
        task_id = await _task(db_session, bot_id, "running")
        hit = await in_turn(
            db_engine,
            lambda s, i=task_id: tasks.request_cancel(s, i, "user_stop"),
            lambda s, i=task_id, act=act: act(s, i),
        )
        assert hit is False
        task = await _fresh(db_session, Task, task_id)
        assert (task.status, task.cancel_reason) == ("running", "user_stop")


async def test_a_task_just_put_back_can_be_stopped_but_not_put_back_again(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    task_id = await _task(db_session, await _bot_id(db_session), "running")

    def put_back(seconds: float) -> Write:
        return lambda s: tasks.defer(s, task_id, seconds=seconds)

    assert await in_turn(db_engine, put_back(3600), put_back(0)) is False
    task = await _fresh(db_session, Task, task_id)
    # 等多久以先到的为准，没有被后到的提前。
    assert task.status == "queued" and task.run_after > datetime.now(UTC) + timedelta(minutes=30)

    task.status = "running"
    await db_session.commit()
    stopped = await in_turn(
        db_engine, put_back(3600), lambda s: tasks.request_cancel(s, task_id, "user_stop")
    )
    assert stopped is True
    task = await _fresh(db_session, Task, task_id)
    assert (task.status, task.cancel_reason) == ("queued", "user_stop")


async def _stream(session: AsyncSession) -> int:
    bot_id = await _bot_id(session)
    task_id = await _task(session, bot_id, "running")
    await streams.create(
        session,
        task_id=task_id,
        bot_id=bot_id,
        platform="wecom",
        stream_id="s1",
        reply_context={},
        lease_generation=1,
        running_since=datetime.now(UTC),
    )
    await session.commit()
    return task_id


async def test_a_reply_completed_first_stays_with_the_gateway(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """终稿抢先写好：网关改成另行发送不成，据此知道终稿得由自己送出去。"""
    task_id = await _stream(db_session)
    outcome = await in_turn(
        db_engine,
        lambda s: streams.complete(s, task_id, final_text="好了"),
        lambda s: streams.switch_to_proactive(s, task_id, state={"offset": 3}),
    )
    assert outcome is None
    row = await _fresh(db_session, TaskStream, task_id)
    assert (row.is_complete, row.final_text) == (True, "好了")
    assert (row.delivery_mode, row.background_state) == ("stream", {})


async def test_a_reply_completed_second_learns_it_must_be_sent_separately(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """网关抢先改成另行发送：写终稿的一方当场得知，从已送到的位置接着发。"""
    task_id = await _stream(db_session)
    done = await in_turn(
        db_engine,
        lambda s: streams.switch_to_proactive(s, task_id, state={"offset": 3}),
        lambda s: streams.complete(s, task_id, final_text="好了"),
    )
    assert (done.delivery_mode, done.offset) == ("proactive", 3)


async def test_an_older_push_finishing_late_does_not_move_progress_back(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    task_id = await _stream(db_session)
    for _ in range(3):
        await streams.update(db_session, task_id, pending_text="写着")
    await db_session.commit()
    row = await _fresh(db_session, TaskStream, task_id)
    version, bot_id = row.version, row.bot_id
    # 推的时候内容又长了：只记到推出去的那一版，剩下的仍算待推。
    await streams.mark_pushed(db_session, task_id, version - 2)
    await db_session.commit()
    assert (await _fresh(db_session, TaskStream, task_id)).pushed_version == version - 2
    assert [s.task_id for s in await streams.pending_for_bot(db_session, bot_id)] == [task_id]
    await in_turn(
        db_engine,
        lambda s: streams.mark_pushed(s, task_id, version),
        lambda s: streams.mark_pushed(s, task_id, version - 1),
    )
    assert (await _fresh(db_session, TaskStream, task_id)).pushed_version == version


# ---- 租约与进程实例 --------------------------------------------------------------------


async def _gateway(session: AsyncSession, name: str, version: str = "v1") -> ProcessInstance:
    return await instances.register(
        session, instance_id=name, service="gateway-wecom", version=version, capacity=None
    )


async def _leased(session: AsyncSession) -> uuid.UUID:
    """两个网关都在，机器人的租约行还没人持有。"""
    bot_id = await _bot_id(session)
    for name in ("gw-a", "gw-b"):
        await _gateway(session, name)
    await leases.ensure_rows(session, "wecom")
    await session.commit()
    return bot_id


def _acquire(bot_id: uuid.UUID, name: str) -> Write:
    return lambda s: leases.acquire(s, bot_id=bot_id, platform="wecom", instance_id=name)


async def test_two_gateways_starting_together_leave_one_lease_row(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot_id = await _bot_id(db_session)

    async def fill(session: AsyncSession) -> list[uuid.UUID]:
        await leases.ensure_rows(session, "wecom")
        return await leases.acquirable(session, "wecom")

    assert await in_turn(db_engine, fill, fill) == [bot_id]
    assert await db_session.scalar(select(func.count()).select_from(BotLease)) == 1


async def test_a_gateway_starting_late_keeps_the_bot_already_taken(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """补行撞上时，先到的那个网关已经接走了机器人：保持原样，不清掉人家的持有。"""
    bot_id = await _bot_id(db_session)
    await _gateway(db_session, "gw-a")
    await db_session.commit()

    async def fill_and_take(session: AsyncSession) -> None:
        await leases.ensure_rows(session, "wecom")
        assert await _acquire(bot_id, "gw-a")(session) is not None

    await in_turn(db_engine, fill_and_take, lambda s: leases.ensure_rows(s, "wecom"))
    lease = await _fresh(db_session, BotLease, bot_id)
    assert (lease.holder_instance, lease.generation) == ("gw-a", 1)
    assert await leases.acquirable(db_session, "wecom") == []


@pytest.mark.parametrize("before", ["free", "holder-died", "handing-over"])
async def test_only_one_gateway_gets_a_bot_when_two_reach_for_it(
    db_session: AsyncSession, db_engine: AsyncEngine, before: str
) -> None:
    bot_id = await _leased(db_session)
    if before != "free":
        await _gateway(db_session, "gw-old")
        lease = await _acquire(bot_id, "gw-old")(db_session)
        if before == "holder-died":
            lease.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
        else:
            assert await leases.request_handoff(db_session, "gw-old") == 1
        await db_session.commit()
    late = await in_turn(db_engine, _acquire(bot_id, "gw-a"), _acquire(bot_id, "gw-b"))
    assert late is None
    lease = await _fresh(db_session, BotLease, bot_id)
    assert (lease.holder_instance, lease.generation) == ("gw-a", 1 if before == "free" else 2)


async def test_a_stopping_gateway_does_not_offer_a_bot_already_taken_over(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """停机的网关心跳早过期、机器人刚被接走：不能把别人的连接标成「可以接手」。"""
    bot_id = await _leased(db_session)
    lease = await _acquire(bot_id, "gw-a")(db_session)
    lease.heartbeat_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    offered = await in_turn(
        db_engine, _acquire(bot_id, "gw-b"), lambda s: leases.request_handoff(s, "gw-a")
    )
    assert offered == 0
    lease = await _fresh(db_session, BotLease, bot_id)
    assert (lease.holder_instance, lease.handoff_requested_at) == ("gw-b", None)
    assert await leases.acquirable(db_session, "wecom") == []


async def test_a_process_registered_twice_starts_a_new_round(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    async def used_up(session: AsyncSession) -> None:
        await _gateway(session, "gw-a")
        await instances.heartbeat(session, "gw-a", running=4)
        await instances.request_drain(session, "gw-a")
        await instances.mark_stopped(session, "gw-a")
        row = await session.get(ProcessInstance, "gw-a", populate_existing=True)
        assert row is not None
        row.started_at = row.heartbeat_at = long_ago

    long_ago = datetime.now(UTC) - timedelta(hours=1)
    await in_turn(db_engine, used_up, lambda s: _gateway(s, "gw-a", "v2"))
    (row,) = await instances.list_instances(db_session)
    assert row.version == "v2" and min(row.started_at, row.heartbeat_at) > long_ago
    assert (row.running, row.drain_requested_at, row.stopped_at) == (0, None, None)


async def test_a_heartbeat_learns_of_a_drain_request_landing_beside_it(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await _gateway(db_session, "gw-a")
    await db_session.commit()
    draining = await in_turn(
        db_engine,
        lambda s: instances.request_drain(s, "gw-a"),
        lambda s: instances.heartbeat(s, "gw-a", running=2),
    )
    assert draining is True
    row = await _fresh(db_session, ProcessInstance, "gw-a")
    assert row.drain_requested_at is not None and row.running == 2


async def test_a_process_that_just_stopped_is_not_asked_to_drain(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await _gateway(db_session, "gw-a")
    await db_session.commit()
    asked = await in_turn(
        db_engine,
        lambda s: instances.mark_stopped(s, "gw-a"),
        lambda s: instances.request_drain(s, "gw-a"),
    )
    assert asked is False
    row = await _fresh(db_session, ProcessInstance, "gw-a")
    assert row.stopped_at is not None and row.drain_requested_at is None
