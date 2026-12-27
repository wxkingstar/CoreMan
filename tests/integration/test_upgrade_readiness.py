"""升级脚本停旧实例之前靠 `python -m coreman.operations` 把关：替身没就绪、没接手完就必须失败。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman import operations
from coreman.core.bus import instances, tasks
from coreman.core.db.models import Bot, BotLease, ProcessInstance
from coreman.core.db.session import make_session_factory
from coreman.operations import drain, ready, wait_ready
from tests.integration.test_gateway_wecom import _bot

OLD, NEW = "gateway-wecom-a:old:", "gateway-wecom-b:new:"


class Clock:
    """假时钟：等待不花真时间，只把时刻往前拨；`during` 在第几次等待时改库由用例决定。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits = 0
        self.during: Callable[[int], Awaitable[None]] | None = None

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.waits += 1
        if self.during:
            await self.during(self.waits)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(operations, "time", fake)
    monkeypatch.setattr(
        operations,
        "asyncio",
        SimpleNamespace(run=asyncio.run, timeout=asyncio.timeout, sleep=fake.sleep),
    )
    return fake


async def join(session: AsyncSession, instance_id: str) -> ProcessInstance:
    row = await instances.register(
        session, instance_id=instance_id, service="demo", version="v", capacity=1
    )
    await session.commit()
    return row


async def draining(session: AsyncSession) -> list[str]:
    stmt = select(ProcessInstance.id).where(ProcessInstance.drain_requested_at.is_not(None))
    return list(await session.scalars(stmt.order_by(ProcessInstance.id)))


def stale() -> datetime:
    """心跳停了一会儿，但还没久到被标记为已停止。"""
    return datetime.now(UTC) - timedelta(seconds=45)


async def test_only_one_live_instance_that_is_staying_counts_as_ready(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    factory = make_session_factory(db_engine)
    assert not await ready(factory, NEW)
    row = await join(db_session, NEW + "1")
    # 同类的另一侧、名字相近的主机都不算在内。
    await join(db_session, OLD + "1")
    await join(db_session, "gateway-wecom-b:newer:1")
    assert await ready(factory, NEW)
    # 两种网关的前缀都认。
    await join(db_session, "gateway-feishu-a:host.1:1")
    assert await ready(factory, "gateway-feishu-a:host.1:")

    now = datetime.now(UTC)
    # 心跳本来就隔一会儿才来一次，晚了十几秒还算在。
    row.heartbeat_at = now - timedelta(seconds=15)
    await db_session.commit()
    assert await ready(factory, NEW)
    for change, restore in (
        ({"heartbeat_at": stale()}, {"heartbeat_at": now}),
        ({"drain_requested_at": now}, {"drain_requested_at": None}),
        ({"stopped_at": now}, {"stopped_at": None}),
    ):
        for values, expected in ((change, False), (restore, True)):
            for name, value in values.items():
                setattr(row, name, value)
            await db_session.commit()
            assert await ready(factory, NEW) is expected, values

    # 同一侧冒出两个进程，说明上一个还没退干净。
    await join(db_session, NEW + "2")
    assert not await ready(factory, NEW)


async def test_readiness_is_polled_until_the_deadline(
    db_engine: AsyncEngine, db_session: AsyncSession, clock: Clock
) -> None:
    factory = make_session_factory(db_engine)
    with pytest.raises(TimeoutError):
        await wait_ready(factory, NEW, 180)
    assert clock.now >= 180

    clock.waits = 0

    async def starts_late(wait: int) -> None:
        if wait == 3:
            await join(db_session, NEW + "1")

    clock.during = starts_late
    await wait_ready(factory, NEW, 180)
    assert clock.waits == 3


@pytest.mark.usefixtures("runtime_settings")
async def test_exit_code_tells_the_script_whether_to_go_on(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    clock: Clock,
) -> None:
    async def run(*argv: str) -> tuple[int, dict[str, str]]:
        def call() -> int:
            try:
                operations.main()
            except SystemExit as exc:
                return int(exc.code or 0)
            return 0

        monkeypatch.setattr("sys.argv", ["operations", *argv])
        # 命令入口自己开事件循环，放到线程里跑。
        code = await asyncio.to_thread(call)
        return code, json.loads(capsys.readouterr().out)

    ready_new = ("ready", "--prefix", NEW, "--timeout", "180")
    drain_old = ("drain", "--prefix", OLD, "--replacement", NEW, "--timeout", "180")

    code, out = await run(*ready_new)
    assert code == 1 and out == {"status": "failed", "operation": "ready", "error": "TimeoutError"}
    # 等满了脚本给的时间才放弃。
    assert clock.now == 180

    # 替身没就绪：拒绝，也不去碰旧实例。
    old = await join(db_session, OLD + "1")
    code, out = await run(*drain_old)
    assert code == 1 and out["status"] == "failed" and out["operation"] == "drain"
    assert await draining(db_session) == []

    await join(db_session, NEW + "1")
    assert await run(*ready_new) == (0, {"status": "ok", "operation": "ready"})

    # 旧实例到点还没退：失败，脚本不会往下停掉它。
    code, out = await run(*drain_old)
    assert code == 1 and out["error"] == "TimeoutError" and clock.now == 360
    assert await draining(db_session) == [OLD + "1"]

    old.stopped_at = datetime.now(UTC)
    await db_session.commit()
    assert await run(*drain_old) == (0, {"status": "ok", "operation": "drain"})


async def lease(session: AsyncSession, bot_id: object, holder: str | None, state: str) -> None:
    row = await session.get(BotLease, bot_id, populate_existing=True)
    if row is None:
        row = BotLease(bot_id=bot_id, platform="wecom")
        session.add(row)
    row.holder_instance, row.connection_state = holder, state
    await session.commit()


async def test_gateway_drain_waits_until_the_new_side_receives_messages(
    db_engine: AsyncEngine, db_session: AsyncSession, clock: Clock
) -> None:
    factory = make_session_factory(db_engine)
    bot = await _bot(db_session)
    second, off = (
        Bot(
            bot_key=key,
            platform="wecom",
            name=key,
            created_by=bot.created_by,
            model=bot.model,
            working_dir=f"/d/{key}",
            credentials_enc="",
        )
        for key in ("second_bot", "off_bot")
    )
    db_session.add_all([second, off])
    await db_session.commit()
    bot_id, second_id, off_id = bot.id, second.id, off.id
    old = await join(db_session, OLD + "1")
    await join(db_session, NEW + "1")
    # 同类的又一个实例，不是这次要接手的替身。
    await join(db_session, "gateway-wecom-a:other:1")

    async def old_side_serves() -> None:
        old.stopped_at = None
        for held in (bot_id, second_id, off_id):
            await lease(db_session, held, OLD + "1", "subscribed")

    steps: list[int] = []

    async def handoff(wait: int) -> None:
        steps.append(wait)
        if wait == 1:
            old.stopped_at = datetime.now(UTC)
            for held in (bot_id, second_id):
                await lease(db_session, held, None, "disconnected")
        elif wait == 2:
            await lease(db_session, bot_id, NEW + "1", "connecting")
            await lease(db_session, second_id, NEW + "1", "subscribed")
        elif wait == 3:
            await lease(db_session, bot_id, NEW + "1", "subscribed")
            await lease(db_session, second_id, NEW + "1", "connecting")
        elif wait == 4:
            await lease(db_session, second_id, NEW + "1", "subscribed")
        elif wait == 5:
            await lease(db_session, off_id, None, "disconnected")
            await lease(db_session, second_id, "gateway-wecom-a:other:1", "subscribed")
        elif wait == 6:
            await lease(db_session, second_id, NEW + "1", "subscribed")

    # 停用的员工没人会接手，不能让它拖住整次发布。
    off.enabled = False
    await old_side_serves()
    clock.during = handoff
    await drain(factory, OLD, 180, NEW)
    # 每个员工都由新侧真正连上、旧侧手里一个租约都不剩，才算交接完：只连上一个、
    # 旧侧还占着停用员工的租约、被别的实例接走，都要继续等。
    assert steps == [1, 2, 3, 4, 5, 6]

    # 新侧一直接不上：到点报失败，不能当作交接完了。
    await old_side_serves()

    async def never_connected(wait: int) -> None:
        if wait == 1:
            await handoff(1)
            await handoff(2)
            await lease(db_session, off_id, None, "disconnected")

    clock.waits, clock.during = 0, never_connected
    with pytest.raises(TimeoutError):
        await drain(factory, OLD, 5, NEW)


async def test_worker_drain_waits_for_tasks_the_old_side_still_holds(
    db_engine: AsyncEngine, db_session: AsyncSession, clock: Clock
) -> None:
    bot = await _bot(db_session)
    old = await join(db_session, "worker-a:old:1")
    await join(db_session, "worker-b:new:1")
    task = await tasks.enqueue(
        db_session, tasks.NewTask(bot_id=bot.id, kind="chat", session_key="demo")
    )
    task.claimed_by, task.status = "worker-a:old:1", "claimed"
    await db_session.commit()

    async def finish(wait: int) -> None:
        if wait == 1:
            old.stopped_at = datetime.now(UTC)
        else:
            task.status = "running" if wait == 2 else "succeeded"
        await db_session.commit()

    clock.during = finish
    await drain(make_session_factory(db_engine), "worker-a:old:", 180, "worker-b:new:")
    # 进程登记了停止、名下的任务还没收尾时不算完。
    assert clock.waits == 3


async def test_drain_fails_when_the_replacement_dies_meanwhile(
    db_engine: AsyncEngine, db_session: AsyncSession, clock: Clock
) -> None:
    factory = make_session_factory(db_engine)
    old = await join(db_session, "worker-a:old:1")
    new = await join(db_session, "worker-b:new:1")

    async def both_gone(_: int) -> None:
        old.stopped_at, new.heartbeat_at = datetime.now(UTC), stale()
        await db_session.commit()

    clock.during = both_gone
    with pytest.raises(RuntimeError, match="replacement"):
        await drain(factory, "worker-a:old:", 180, "worker-b:new:")


@pytest.mark.parametrize(
    "prefix", ["", "worker-", "worker-a", "worker-a:", "worker-a:old", "scheduler:old:"]
)
async def test_incomplete_prefix_never_reaches_other_instances(
    prefix: str, db_engine: AsyncEngine, db_session: AsyncSession, clock: Clock
) -> None:
    factory = make_session_factory(db_engine)
    for instance_id in ("worker-a:old:1", "worker-a:older:1", "worker-b:new:1", "scheduler:old:1"):
        await join(db_session, instance_id)
    # 写短了的前缀会匹配到同类的全部实例。
    with pytest.raises(ValueError, match="prefix"):
        await ready(factory, prefix)
    with pytest.raises(ValueError, match="prefix"):
        await drain(factory, prefix, 5, "worker-b:new:")
    # 自己不能当自己的替身。
    with pytest.raises(ValueError):
        await drain(factory, "worker-b:new:", 5, "worker-b:new:")
    assert await draining(db_session) == []
