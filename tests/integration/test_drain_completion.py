"""旧实例什么时候算排空：手上的机器人全部由接手方连好、租约都放开、对话都跑完，缺一不可。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman import operations
from coreman.core.bus import instances, tasks
from coreman.core.db.models import Bot, BotLease, ProcessInstance
from coreman.core.db.session import make_session_factory
from tests.integration.test_gateway_wecom import _bot

OLD, NEW = "gateway-wecom-a:old:", "gateway-wecom-b:new:"


async def join(session: AsyncSession, instance_id: str) -> ProcessInstance:
    row = await instances.register(
        session, instance_id=instance_id, service="demo", version="v", capacity=1
    )
    await session.commit()
    return row


async def hold(session: AsyncSession, bot: Bot, holder: str, state: str = "subscribed") -> None:
    row = await session.get(BotLease, bot.id)
    if row is None:
        row = BotLease(bot_id=bot.id, platform="wecom")
        session.add(row)
    row.holder_instance, row.connection_state = holder, state
    await session.commit()


async def waits_before_done(
    monkeypatch: pytest.MonkeyPatch,
    engine: AsyncEngine,
    old: str,
    new: str,
    steps: list[Callable[[], Awaitable[object]]],
) -> int:
    """排空工具每等一次就走一步，返回它报完成之前等了几次；时钟是假的，不花真时间。"""
    now, waits = 0.0, 0

    async def sleep(seconds: float) -> None:
        nonlocal now, waits
        now += seconds
        waits += 1
        if waits <= len(steps):
            await steps[waits - 1]()

    with monkeypatch.context() as patched:
        patched.setattr(operations, "time", SimpleNamespace(monotonic=lambda: now))
        patched.setattr(operations, "asyncio", SimpleNamespace(sleep=sleep))
        async with asyncio.timeout(30):
            await operations.drain(make_session_factory(engine), old, 20, new)
    return waits


async def test_every_bot_must_be_connected_by_the_replacement(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _bot(db_session)
    second = Bot(
        bot_key="second_bot",
        platform="wecom",
        name="第二个",
        created_by=first.created_by,
        model=first.model,
        working_dir="/d/second",
        credentials_enc="",
    )
    db_session.add(second)
    await db_session.commit()
    old = await join(db_session, OLD + "1")
    await join(db_session, NEW + "1")
    await join(db_session, "gateway-wecom-b:other:1")
    for bot in (first, second):
        await hold(db_session, bot, OLD + "1")

    # 只连好一个不算完，先后哪一个没连好都一样。
    async def only_second_is_connected() -> None:
        old.stopped_at = datetime.now(UTC)
        await hold(db_session, first, NEW + "1", "connecting")
        await hold(db_session, second, NEW + "1")

    async def only_first_is_connected() -> None:
        await hold(db_session, second, NEW + "1", "connecting")
        await hold(db_session, first, NEW + "1")

    # 连上的是别的进程，也不是这次要换上的那一个。
    async def someone_else_took_the_second() -> None:
        await hold(db_session, second, "gateway-wecom-b:other:1")

    async def replacement_has_both() -> None:
        await hold(db_session, second, NEW + "1")

    steps = [
        only_second_is_connected,
        only_first_is_connected,
        someone_else_took_the_second,
        replacement_has_both,
    ]
    assert await waits_before_done(monkeypatch, db_engine, OLD, NEW, steps) == 4


async def test_a_disabled_bot_must_still_be_released(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """停用的员工没人接手，不必等它连上；但旧实例还占着租约时不算退干净。"""
    bot = await _bot(db_session)
    bot.enabled = False
    old = await join(db_session, OLD + "1")
    await join(db_session, NEW + "1")
    await hold(db_session, bot, OLD + "1")

    async def exits_without_releasing() -> None:
        old.stopped_at = datetime.now(UTC)
        await db_session.commit()

    async def releases() -> None:
        lease = await db_session.get_one(BotLease, bot.id)
        lease.holder_instance, lease.connection_state = None, "disconnected"
        await db_session.commit()

    steps = [exits_without_releasing, releases]
    assert await waits_before_done(monkeypatch, db_engine, OLD, NEW, steps) == 2


async def test_conversations_of_the_old_worker_must_finish(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 worker 已经登记退出，它领走的对话还没有结论：这时报完成，用户那一轮就没人管了。"""
    bot = await _bot(db_session)
    old = await join(db_session, "worker-a:old:1")
    await join(db_session, "worker-b:new:1")
    await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    task = await tasks.claim(db_session, lane="normal", instance_id="worker-a:old:1")
    assert task is not None
    await db_session.commit()

    async def exits() -> None:
        old.stopped_at = datetime.now(UTC)
        await db_session.commit()

    async def runs() -> None:
        await tasks.start(db_session, task.id)
        await db_session.commit()

    async def finishes() -> None:
        await tasks.finish(db_session, task.id, status="succeeded")
        await db_session.commit()

    steps = [exits, runs, finishes]
    waits = await waits_before_done(monkeypatch, db_engine, "worker-a:old:", "worker-b:new:", steps)
    assert waits == 3
