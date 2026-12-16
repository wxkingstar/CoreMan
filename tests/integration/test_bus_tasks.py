import asyncio
import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Bot, ProcessInstance, Task, User
from coreman.core.db.session import make_session_factory

# 一个明显早于「现在」的心跳时间：用例把它写进任务行，再看这次心跳有没有把它刷新。
STALE = datetime(2020, 1, 1, tzinfo=UTC)


async def _bot(session: AsyncSession, key: str = "b1") -> Bot:
    user = User(login_name=f"c-{key}", display_name="c")
    session.add(user)
    await session.flush()
    bot = Bot(
        bot_key=key,
        platform="wecom",
        name=key,
        created_by=user.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    session.add(bot)
    await session.commit()
    return bot


async def _instance(session: AsyncSession, name: str = "worker-a:h:1:1") -> ProcessInstance:
    inst = await instances.register(
        session, instance_id=name, service="worker", version="dev", capacity=30
    )
    await session.commit()
    return inst


async def test_enqueue_dedupe_and_claim_order(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    inst = await _instance(db_session)
    low = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={"n": 1}, session_key="u1")
    )
    high = await tasks.enqueue(
        db_session,
        NewTask(bot_id=bot.id, kind="chat", payload={"n": 2}, priority=5, session_key="u2"),
    )
    fast = await tasks.enqueue(
        db_session,
        NewTask(bot_id=bot.id, kind="command", lane="fast", payload={"n": 3}, dedupe_key="k1"),
    )
    assert (
        await tasks.enqueue(
            db_session,
            NewTask(bot_id=bot.id, kind="command", lane="fast", payload={}, dedupe_key="k1"),
        )
        is None
    )
    await db_session.commit()
    assert low and high and fast
    first = await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    await db_session.commit()
    assert (
        first is not None
        and first.id == high.id
        and first.status == "claimed"
        and first.attempts == 1
    )
    assert first.claimed_by == inst.id and first.claimed_at is not None
    second = await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    await db_session.commit()
    assert second is not None and second.id == low.id
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id) is None
    f = await tasks.claim(db_session, lane="fast", instance_id=inst.id)
    assert f is not None and f.id == fast.id
    await db_session.commit()
    assert await tasks.queue_depth(db_session) == {"normal": 0, "fast": 0}


async def test_claim_is_exclusive_across_sessions(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    inst = await _instance(db_session)
    for i in range(4):
        await tasks.enqueue(
            db_session, NewTask(bot_id=bot.id, kind="chat", payload={"i": i}, session_key=str(i))
        )
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def grab() -> int | None:
        async with factory() as s:
            t = await tasks.claim(s, lane="normal", instance_id=inst.id)
            await asyncio.sleep(0.05)
            await s.commit()
            return t.id if t else None

    ids = await asyncio.gather(*(grab() for _ in range(4)))
    assert (
        sorted(i for i in ids if i) == sorted(set(i for i in ids if i))
        and len([i for i in ids if i]) == 4
    )


async def test_lifecycle_cancel_and_supersede(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    inst = await _instance(db_session)
    old = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="u1")
    )
    other = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="u2")
    )
    assert old and other
    await db_session.commit()
    claimed = await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    assert claimed and claimed.id == old.id
    await tasks.start(db_session, old.id)
    await db_session.commit()
    active = await tasks.active_for_session(db_session, bot.id, "u1")
    assert [t.id for t in active] == [old.id] and active[0].status == "running"
    assert await tasks.heartbeat(db_session, old.id) == (tasks.Heartbeat.OK, None)
    new = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="u1")
    )
    assert new
    assert await tasks.supersede(db_session, bot.id, "u1", except_task_id=new.id) == [old.id]
    await db_session.commit()
    assert await tasks.heartbeat(db_session, old.id) == (tasks.Heartbeat.CANCELLED, "superseded")
    assert (
        await tasks.finish(
            db_session, old.id, status="cancelled", error_code="superseded", only_active=True
        )
        is True
    )
    await db_session.commit()
    row = await tasks.get(db_session, old.id)
    assert (
        row
        and row.status == "cancelled"
        and row.finished_at is not None
        and row.error_code == "superseded"
    )
    # 行已不在 ACTIVE（这里是持有者自己按被替代结掉的，不是 reaper 收的尸）：心跳读出来是
    # ENDED 而不是失联，收尾的 finish 也要被守卫挡住，绝不能把终态改回去。
    assert await tasks.heartbeat(db_session, old.id) == (tasks.Heartbeat.ENDED, None)
    assert await tasks.finish(db_session, old.id, status="succeeded", only_active=True) is False
    await db_session.commit()
    row = await tasks.get(db_session, old.id)
    assert row and row.status == "cancelled" and row.error_code == "superseded"
    assert await tasks.request_cancel(db_session, old.id, "user_stop") is False  # 已结束
    assert await tasks.request_cancel(db_session, other.id, "user_stop") is True
    await db_session.commit()
    o = await tasks.get(db_session, other.id)
    assert o and o.cancel_reason == "user_stop" and o.cancel_requested_at is not None
    await instances.heartbeat(db_session, inst.id, running=1)
    assert await instances.request_drain(db_session, inst.id) is True
    await db_session.commit()
    assert await instances.heartbeat(db_session, inst.id, running=1) is True
    await instances.mark_stopped(db_session, inst.id)
    await db_session.commit()
    inst_row = (await db_session.execute(select(ProcessInstance))).scalar_one()
    assert inst_row.stopped_at is not None and inst_row.running == 1


async def test_list_active_and_unknown_task(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    inst = await _instance(db_session)
    t = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="u1")
    )
    await db_session.commit()
    assert t and (await tasks.claim(db_session, lane="normal", instance_id=inst.id)) is not None
    await db_session.commit()
    assert [x.id for x in await tasks.list_active(db_session)] == [t.id]
    assert await tasks.get(db_session, 999999) is None
    assert await tasks.heartbeat(db_session, 999999) == (tasks.Heartbeat.LOST, None)
    assert uuid.UUID(str(bot.id))


async def _running(session: AsyncSession, count: int) -> list[int]:
    """`count` 个已认领并开始执行的任务，心跳时间做旧，方便看这次有没有写。"""
    bot = await _bot(session)
    inst = await _instance(session)
    ids = []
    for i in range(count):
        task = await tasks.enqueue(
            session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key=f"u{i}")
        )
        assert task
        ids.append(task.id)
    await session.commit()
    for _ in ids:
        claimed = await tasks.claim(session, lane="normal", instance_id=inst.id)
        assert claimed
        await tasks.start(session, claimed.id)
    await session.execute(update(Task).values(heartbeat_at=STALE))
    await session.commit()
    return ids


async def _beats(session: AsyncSession, ids: list[int]) -> list[datetime | None]:
    rows = await session.execute(select(Task.id, Task.heartbeat_at).where(Task.id.in_(ids)))
    found = {row[0]: row[1] for row in rows}
    return [found.get(i) for i in ids]


async def test_heartbeat_many_tells_each_task_what_heartbeat_would(
    db_session: AsyncSession,
) -> None:
    """整批心跳对每个任务的结论与逐个心跳相同：正常、被请求取消、被按失联收走、行不存在、
    持有者自己结掉、持有者放回队列。"""
    ok, stopped, reaped, deleted, done, deferred = await _running(db_session, 6)
    assert await tasks.request_cancel(db_session, stopped, "user_stop")
    await tasks.finish(db_session, reaped, status="failed", error_code=tasks.LOST_ERROR_CODE)
    await db_session.execute(delete(Task).where(Task.id == deleted))
    await tasks.finish(db_session, done, status="succeeded", only_active=True)
    assert await tasks.defer(db_session, deferred, seconds=60)
    await db_session.commit()
    ids = [ok, stopped, reaped, deleted, done, deferred]

    states = await tasks.heartbeat_many(db_session, ids)
    await db_session.commit()

    assert states == {
        ok: (tasks.Heartbeat.OK, None),
        stopped: (tasks.Heartbeat.CANCELLED, "user_stop"),
        reaped: (tasks.Heartbeat.LOST, None),
        deleted: (tasks.Heartbeat.LOST, None),
        # 自己结掉的、放回队列的不是失联：协程还在收尾时不该被当成被收了尸。
        done: (tasks.Heartbeat.ENDED, None),
        deferred: (tasks.Heartbeat.ENDED, None),
    }
    # 只有还在 ACTIVE 的行写了心跳；已经结掉的那一行不能被碰。
    fresh_ok, fresh_stopped, untouched, gone, *_ = await _beats(db_session, ids)
    assert fresh_ok and fresh_ok > STALE and fresh_stopped and fresh_stopped > STALE
    assert untouched == STALE and gone is None
    for task_id in ids:
        assert await tasks.heartbeat(db_session, task_id) == states[task_id]


async def test_heartbeat_many_does_not_wait_for_a_row_locked_elsewhere(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """别的事务锁着一行时整批心跳不等它：其余任务照写，被锁的那一行这一轮不给结论。

    等下去的话，这条语句会攥着已经写过的那些行的锁，把别的任务对自己任务行的写入一起堵住。
    """
    held, free = await _running(db_session, 2)
    async with make_session_factory(db_engine)() as other:
        await other.execute(select(Task.id).where(Task.id == held).with_for_update())
        states = await asyncio.wait_for(tasks.heartbeat_many(db_session, [held, free]), 5)
        await db_session.commit()
        assert states == {free: (tasks.Heartbeat.OK, None)}
        stale, fresh = await _beats(db_session, [held, free])
        assert stale == STALE and fresh and fresh > STALE
        await other.rollback()
        # 开轮事务对自己的任务行一直持有 FOR KEY SHARE（挡收尸用）：它不妨碍心跳，不能被当成锁着。
        await other.execute(
            select(Task.id).where(Task.id == held).with_for_update(read=True, key_share=True)
        )
        states = await asyncio.wait_for(tasks.heartbeat_many(db_session, [held, free]), 5)
        await db_session.commit()
        assert states == {held: (tasks.Heartbeat.OK, None), free: (tasks.Heartbeat.OK, None)}
