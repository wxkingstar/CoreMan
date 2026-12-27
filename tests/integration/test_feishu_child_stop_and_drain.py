"""飞书 supervisor 停子进程：机器人停用、单机器人排空、整实例排空、子进程不肯退、一时拉不起来。"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import signal
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import update

from coreman.core.bus import instances, leases
from coreman.core.db.models import Bot, BotLease, ProcessInstance, User
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import ForkedProcess, GatewayFeishuService
from tests.integration.test_feishu_supervisor import FakeProcess

pytestmark = pytest.mark.usefixtures("runtime_settings")

# 不理会 SIGTERM 的进程：信号屏蔽好之后才报就绪。
DEAF = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "ready.set()\n"
    "time.sleep(60)\n"
)


class StubbornProcess(FakeProcess):
    """收到 SIGTERM 不退，强杀才退。"""

    def __init__(self) -> None:
        super().__init__()
        self._exited = asyncio.Event()

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        super().kill()
        self._exited.set()

    async def wait(self) -> int | None:
        await self._exited.wait()
        return self.returncode


class ShortWaits:
    """只把 `wait_for` 的时限缩短，其余照旧用 asyncio：不真等 10 秒。"""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def wait_for(self, awaitable: Any, timeout: float) -> Any:
        return asyncio.wait_for(awaitable, min(timeout, 0.1))


async def _bot(session: Any) -> Bot:
    owner = User(login_name=f"u{uuid.uuid4().hex[:8]}", display_name="张三")
    session.add(owner)
    await session.flush()
    bot = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=owner.id,
        model="m",
        working_dir="/d",
        credentials_enc="unused",
    )
    session.add(bot)
    await session.commit()
    return bot


def _record_spawns(
    monkeypatch: pytest.MonkeyPatch, service: GatewayFeishuService, kind: type[FakeProcess]
) -> list[FakeProcess]:
    spawned: list[FakeProcess] = []

    async def spawn(_key: uuid.UUID, _child: Any) -> FakeProcess:
        spawned.append(kind())
        return spawned[-1]

    monkeypatch.setattr(service, "spawn", spawn)
    return spawned


async def _start(service: GatewayFeishuService) -> None:
    """起服务并等后台的第一轮扫描做完：之后只有用例自己在扫描，不和它抢。"""
    first, real = asyncio.Event(), service.reconcile

    async def once() -> None:
        try:
            await real()
        finally:
            first.set()

    service.reconcile = once  # type: ignore[method-assign]
    await service.on_start()
    await asyncio.wait_for(first.wait(), 10)
    service.reconcile = real  # type: ignore[method-assign]


async def _lease(session: Any, bot_id: uuid.UUID) -> BotLease:
    lease = await session.get(BotLease, bot_id, populate_existing=True)
    await session.commit()
    return lease


async def test_disabling_a_bot_stops_its_child_and_gives_the_lease_back(db_session, monkeypatch):
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    spawned = _record_spawns(monkeypatch, service, FakeProcess)
    await _start(service)
    try:
        assert (await _lease(db_session, bot.id)).holder_instance == service.instance_id
        bot.enabled = False
        await db_session.commit()
        await service.reconcile()
        assert spawned[0].terminated and bot.id not in service.children
        assert (await _lease(db_session, bot.id)).holder_instance is None
        # 还停用着：后面的扫描不会又把它连上。
        await service.reconcile()
        assert len(spawned) == 1
    finally:
        await service.on_shutdown()


async def test_bot_disabled_while_being_claimed_never_gets_a_child(
    db_session, db_engine, monkeypatch
):
    """扫描刚列出它、还没认领，管理员就停用了：不起子进程，租约当场交回。"""
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    spawned = _record_spawns(monkeypatch, service, FakeProcess)
    store = service.lease_loop.store
    listed = store.acquirable

    async def disabled_right_after_listing(session: Any) -> list[uuid.UUID]:
        keys = await listed(session)
        async with make_session_factory(db_engine)() as admin:
            await admin.execute(update(Bot).where(Bot.id == bot.id).values(enabled=False))
            await admin.commit()
        return keys

    monkeypatch.setattr(store, "acquirable", disabled_right_after_listing)
    await _start(service)
    try:
        lease = await _lease(db_session, bot.id)
        assert lease.generation == 1 and lease.holder_instance is None
        assert spawned == [] and service.children == {}
    finally:
        await service.on_shutdown()


async def test_claiming_a_lease_again_stops_the_previous_child_first(db_session, monkeypatch):
    """租约被交回、同一轮又认领到新一代：旧子进程先停掉，两代不能同时连着。"""
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    spawned = _record_spawns(monkeypatch, service, FakeProcess)
    await _start(service)
    try:
        generation = (await _lease(db_session, bot.id)).generation
        await leases.release(
            db_session, bot_id=bot.id, instance_id=service.instance_id, generation=generation
        )
        await db_session.commit()
        await service.reconcile()
        assert [process.terminated for process in spawned] == [True, False]
        lease = await _lease(db_session, bot.id)
        assert lease.holder_instance == service.instance_id and lease.generation == generation + 1
    finally:
        await service.on_shutdown()


async def test_draining_one_bot_replaces_its_child_under_a_new_lease(db_session, monkeypatch):
    """管理员点单个机器人的「排空」：停掉旧连接、交回租约，随后换一代重新连上。"""
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    spawned = _record_spawns(monkeypatch, service, FakeProcess)
    await _start(service)
    try:
        before = (await _lease(db_session, bot.id)).generation
        await leases.request_drain(db_session, bot.id, "admin")
        await db_session.commit()
        await service.reconcile()
        assert spawned[0].terminated and bot.id not in service.children
        lease = await _lease(db_session, bot.id)
        assert lease.holder_instance is None and lease.drain_requested_by is None
        await service.reconcile()
        lease = await _lease(db_session, bot.id)
        assert lease.holder_instance == service.instance_id and lease.generation == before + 1
        assert len(spawned) == 2 and service.children[bot.id].process is spawned[1]
    finally:
        await service.on_shutdown()


async def test_draining_the_instance_makes_the_service_exit(db_session, db_engine, monkeypatch):
    """管理员点「排空实例」：心跳看到标记后服务自己收尾退出，不用再发信号。"""
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=0.05)
    spawned = _record_spawns(monkeypatch, service, FakeProcess)
    runner = asyncio.create_task(service.run())
    try:
        for _ in range(500):
            if bot.id in service.children and service.children[bot.id].process:
                break
            await asyncio.sleep(0.02)
        assert len(spawned) == 1 and not runner.done()
        async with make_session_factory(db_engine)() as session:
            assert await instances.request_drain(session, service.instance_id)
            await session.commit()
        await asyncio.wait({runner}, timeout=8)
        assert runner.done(), "排空请求没有让服务停下来"
        assert spawned[0].terminated
        assert (await _lease(db_session, bot.id)).holder_instance is None
        instance = await db_session.get(ProcessInstance, service.instance_id)
        assert instance.stopped_at is not None
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 15)


async def test_child_ignoring_sigterm_is_killed_before_the_lease_is_released(
    db_session, monkeypatch
):
    bot = await _bot(db_session)
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    process = context.Process(target=exec, args=(DEAF, {"ready": ready}), daemon=True)
    service = GatewayFeishuService(port=0, interval=30)

    async def spawn(_key: uuid.UUID, _child: Any) -> ForkedProcess:
        process.start()
        return ForkedProcess(process)

    monkeypatch.setattr(service, "spawn", spawn)
    monkeypatch.setattr(feishu_service, "asyncio", ShortWaits())
    release = service.lease_loop.release
    exit_codes: list[int | None] = []

    async def released(*args: Any) -> None:
        exit_codes.append(child.returncode if child else None)
        await release(*args)

    monkeypatch.setattr(service.lease_loop, "release", released)
    await _start(service)
    child = service.children[bot.id].process
    try:
        assert await asyncio.to_thread(ready.wait, 30)
        bot.enabled = False
        await db_session.commit()
        async with asyncio.timeout(5):
            await service.reconcile()
        # 交租约时旧进程已经没了：别的网关接手后，不会两边同时连着。
        assert exit_codes == [-signal.SIGKILL]
        assert (await _lease(db_session, bot.id)).holder_instance is None
    finally:
        with contextlib.suppress(ValueError):  # 已经回收的进程对象不能再操作
            process.kill()
        await service.on_shutdown()


@pytest.mark.parametrize(
    ("limit", "seconds"),
    [
        ("SHUTDOWN_HARD_SECONDS", 0.2),  # 等它退出等到了总时限
        ("SHUTDOWN_DRAIN_SECONDS", 0.0),  # 时间已经用完，还没轮到它
    ],
)
async def test_shutdown_kills_children_left_over_at_the_time_limit(
    db_session, monkeypatch, limit, seconds
):
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    spawned = _record_spawns(monkeypatch, service, StubbornProcess)
    monkeypatch.setattr(feishu_service, limit, seconds)
    await _start(service)
    assert bot.id in service.children
    async with asyncio.timeout(5):
        await service.on_shutdown()
    assert spawned[0].returncode == -9
    instance = await db_session.get(ProcessInstance, service.instance_id)
    assert instance.stopped_at is not None


async def test_child_that_cannot_be_started_is_retried_with_backoff(db_session, monkeypatch):
    """一时拉不起子进程（如句柄用尽）：租约留着，隔 5 秒、10 秒再试，起来之后照常服务。"""
    bot = await _bot(db_session)
    service = GatewayFeishuService(port=0, interval=30)
    started = time.monotonic()
    clock = SimpleNamespace(now=started)
    attempts: list[float] = []

    async def spawn(_key: uuid.UUID, _child: Any) -> FakeProcess:
        attempts.append(round(clock.now - started))
        if len(attempts) < 3:
            raise OSError("resource temporarily unavailable")
        return FakeProcess()

    monkeypatch.setattr(service, "spawn", spawn)
    monkeypatch.setattr(feishu_service, "time", SimpleNamespace(monotonic=lambda: clock.now))
    await _start(service)
    try:
        for elapsed in (4, 5, 14, 15, 16):
            clock.now = started + elapsed
            await service.reconcile()
            assert (await _lease(db_session, bot.id)).holder_instance == service.instance_id
        assert attempts == [0, 5, 15]
        assert service.children[bot.id].process is not None
    finally:
        await service.on_shutdown()
