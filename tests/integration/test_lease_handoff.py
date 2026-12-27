"""飞书网关先连后断：停机的实例请别的实例接手，旧连接留到接手方连上再断。"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Callable, Collection
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from coreman.core.bus import app_leases, instances, leases
from coreman.core.db.models import AppLease, Bot, BotLease, PlatformApp, User
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_common import drain, lease_loop
from coreman.runtime.gateway_common.lease_loop import LeaseCoordinator
from coreman.runtime.gateway_feishu import child as feishu_child
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService


class Hooks:
    def __init__(self) -> None:
        self.connected: dict[uuid.UUID, int] = {}

    def lease_connected(self) -> Collection[uuid.UUID]:
        return list(self.connected)

    async def lease_connect(self, bot_id: uuid.UUID, generation: int) -> bool:
        self.connected[bot_id] = generation
        return True

    async def lease_orphaned(self, bot_id: uuid.UUID) -> None:
        self.connected.pop(bot_id, None)

    async def lease_drain(self, bot_id: uuid.UUID) -> None:
        generation = self.connected.pop(bot_id)
        await self.coordinator.release(bot_id, generation)

    async def lease_maintain(self, held: list[Any]) -> None:
        return None

    coordinator: LeaseCoordinator


async def _seed(session: AsyncSession) -> tuple[Bot, PlatformApp]:
    owner = User(login_name=f"u{uuid.uuid4().hex[:8]}", display_name="张三")
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_example",
        secret_enc="x",
    )
    session.add_all([owner, app])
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
    for instance_id in ("gw-a", "gw-b"):
        await instances.register(
            session, instance_id=instance_id, service="gateway-feishu", version="dev", capacity=None
        )
    await session.commit()
    return bot, app


def _pair(factory: Any, store: Any) -> tuple[LeaseCoordinator, Hooks, LeaseCoordinator, Hooks]:
    made: list[Any] = []
    for instance_id in ("gw-a", "gw-b"):
        hooks = Hooks()
        coordinator = LeaseCoordinator(
            platform="feishu",
            instance_id=lambda instance_id=instance_id: instance_id,
            factory=factory,
            hooks=hooks,
            store=store,
            await_successor=True,
        )
        hooks.coordinator = coordinator
        made += [coordinator, hooks]
    return made[0], made[1], made[2], made[3]


@pytest.mark.parametrize("kind", ["bot", "app"])
async def test_old_connection_stays_until_the_successor_is_subscribed(
    db_session: AsyncSession, db_engine: AsyncEngine, kind: str
) -> None:
    bot, app = await _seed(db_session)
    store: Any = lease_loop.BotLeases("feishu") if kind == "bot" else app_leases
    key = bot.id if kind == "bot" else app.id
    model: Any = BotLease if kind == "bot" else AppLease
    old, old_hooks, new, new_hooks = _pair(make_session_factory(db_engine), store)

    await old.round()
    await new.round()
    assert old_hooks.connected == {key: 1} and new_hooks.connected == {}  # 心跳新鲜，抢不走

    old.draining = True
    assert await old.request_handoff() == 1
    await new.round()
    assert new_hooks.connected == {key: 2}
    row = await db_session.get(model, key, populate_existing=True)
    assert row.holder_instance == "gw-b" and row.handoff_requested_at is None

    await old.round()
    assert old_hooks.connected == {key: 1}  # 接手方还在连：旧连接留着，事件照收

    async with make_session_factory(db_engine)() as session:
        await (leases if kind == "bot" else app_leases).set_state(
            session, key, "subscribed", instance_id="gw-b"
        )
        await session.commit()
    await old.round()
    assert old_hooks.connected == {}
    row = await db_session.get(model, key, populate_existing=True)
    assert row.holder_instance == "gw-b"  # 断开不释放：租约是接手方的


async def test_orphan_is_cut_when_the_successor_never_connects(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _ = await _seed(db_session)
    old, old_hooks, new, _ = _pair(make_session_factory(db_engine), lease_loop.BotLeases("feishu"))
    await old.round()
    old.draining = True
    await old.request_handoff()
    await new.round()
    await old.round()
    assert old_hooks.connected == {bot.id: 1}
    monkeypatch.setattr(lease_loop, "SUCCESSOR_WAIT_SECONDS", 0.0)
    await old.round()
    assert old_hooks.connected == {}


async def test_without_await_successor_orphans_are_cut_at_once(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """企微：新连接会把旧的踢掉，不等接手方。"""
    bot, _ = await _seed(db_session)
    factory = make_session_factory(db_engine)
    hooks = Hooks()
    old = LeaseCoordinator(
        platform="feishu", instance_id=lambda: "gw-a", factory=factory, hooks=hooks
    )
    hooks.coordinator = old
    await old.round()
    async with factory() as session:
        await session.execute(
            text("UPDATE bot_leases SET holder_instance='gw-b', generation=generation+1")
        )
        await session.commit()
    await old.round()
    assert hooks.connected == {}


async def test_release_clears_the_handoff_request_and_peers_are_counted(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _ = await _seed(db_session)
    old, old_hooks, _, _ = _pair(make_session_factory(db_engine), lease_loop.BotLeases("feishu"))
    await old.round()
    await old.request_handoff()
    await old.release(bot.id, old_hooks.connected.pop(bot.id))
    row = await db_session.get(BotLease, bot.id, populate_existing=True)
    assert row.holder_instance is None and row.handoff_requested_at is None

    assert await instances.live_peers(db_session, "gateway-feishu", "gw-a") == 1
    await instances.request_drain(db_session, "gw-b")
    await db_session.commit()
    assert await instances.live_peers(db_session, "gateway-feishu", "gw-a") == 0


async def test_app_lock_is_waited_for_while_the_old_connection_hands_it_over(
    db_engine: AsyncEngine, runtime_settings: Any
) -> None:
    raw = create_async_engine(db_engine.url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with raw.connect() as holder, raw.connect() as taker:
            assert await feishu_child.take_app_lock(holder, "cli_x", wait=0)
            assert not await feishu_child.take_app_lock(taker, "cli_x", wait=0.2, poll=0.05)

            async def hand_over() -> None:
                await asyncio.sleep(0.2)
                await feishu_child.give_up_app_lock(holder, "cli_x")

            releasing = asyncio.create_task(hand_over())
            assert await feishu_child.take_app_lock(taker, "cli_x", wait=2, poll=0.05)
            await releasing
            await feishu_child.give_up_app_lock(taker, "cli_x")
    finally:
        await raw.dispose()


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int | None:
        return self.returncode


async def _until(pred: Callable[[], bool]) -> None:
    for _ in range(1500):
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("条件未满足")


@contextlib.asynccontextmanager
async def _stopping_gateway(
    monkeypatch: pytest.MonkeyPatch, keys: set[uuid.UUID]
) -> AsyncIterator[SimpleNamespace]:
    """起一个网关，等 `keys` 的子进程都起来再让它停机；`rounds` 数它停机期间扫过几遍租约。"""
    monkeypatch.setattr(feishu_service, "HANDOFF_POLL_SECONDS", 0.02)
    service = GatewayFeishuService(port=0, interval=3600)  # 后台只扫开头那一遍
    gateway = SimpleNamespace(processes={}, rounds=0, instance_id=service.instance_id)

    async def spawn(key: uuid.UUID, child: Any) -> FakeProcess:
        gateway.processes[key] = FakeProcess()
        return gateway.processes[key]

    monkeypatch.setattr(service, "spawn", spawn)
    await service.on_start()
    await _until(lambda: {k for k, c in service.children.items() if c.process} == keys)
    reconcile = service.reconcile

    async def counted() -> None:
        await reconcile()
        gateway.rounds += 1

    monkeypatch.setattr(service, "reconcile", counted)
    async with service.factory() as session:  # 接手方此刻还活着：前面起得慢，登记时的心跳可能已过期
        await instances.heartbeat(session, "gw-b", running=0)
        await session.commit()
    gateway.stopping = asyncio.create_task(service.on_shutdown())

    async def another_round() -> None:
        """从现在起再完整扫过一遍（正在扫的那一遍可能开始得更早，不算）；已经停完就不等了。"""
        target = gateway.rounds + 2
        await _until(lambda: gateway.rounds >= target or gateway.stopping.done())

    gateway.another_round = another_round
    try:
        yield gateway
    finally:
        gateway.stopping.cancel()
        await asyncio.gather(gateway.stopping, return_exceptions=True)


async def test_shutdown_hands_off_to_a_live_peer_before_stopping_children(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    runtime_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """接手方连上一条，旧的才断一条；全部交出去就立刻停完，不等满交接上限。"""
    bot, app = await _seed(db_session)
    second = Bot(
        bot_key="demo-bot-2",
        platform="feishu",
        name="demo-bot-2",
        created_by=bot.created_by,
        model="m",
        working_dir="/d",
        credentials_enc="unused",
    )
    db_session.add(second)
    await db_session.commit()
    # 几个上限都放到等不到：靠它们到点才停下来的，过不了最后那个 wait_for。
    for name in ("HANDOFF_SECONDS", "SHUTDOWN_DRAIN_SECONDS", "SHUTDOWN_HARD_SECONDS"):
        monkeypatch.setattr(feishu_service, name, 3600.0)
    monkeypatch.setattr(lease_loop, "SUCCESSOR_WAIT_SECONDS", 3600.0)
    factory = make_session_factory(db_engine)
    async with _stopping_gateway(monkeypatch, {bot.id, second.id, app.id}) as old:
        # gw-b：两个机器人和个人助理应用各一条租约，看到交接标记就认领，再各自连上。
        waiting: dict[uuid.UUID, Any] = {
            bot.id: lease_loop.BotLeases("feishu"),
            second.id: lease_loop.BotLeases("feishu"),
            app.id: app_leases,
        }
        for _ in range(1500):
            async with factory() as session:  # 旧网关心跳一直新鲜：能接手只因为它标了交接
                for store in waiting.values():
                    await store.heartbeat(session, old.instance_id)
                await session.commit()
            for key, store in list(waiting.items()):
                async with factory() as session:
                    if await store.acquire(session, key, "gw-b") is not None:
                        del waiting[key]
                    await session.commit()
            if not waiting:
                break
            await asyncio.sleep(0.02)
        assert not waiting, "停机的网关没有把租约标成交接"

        await old.another_round()
        # 接手方还没连上：旧连接都留着收事件。
        assert not any(process.terminated for process in old.processes.values())
        async with factory() as session:
            await leases.set_state(session, bot.id, "subscribed", instance_id="gw-b")
            await session.commit()
        await _until(lambda: old.processes[bot.id].terminated)
        await old.another_round()
        assert not old.processes[second.id].terminated and not old.processes[app.id].terminated
        assert not old.stopping.done()
        async with factory() as session:
            await leases.set_state(session, second.id, "subscribed", instance_id="gw-b")
            await app_leases.set_state(session, app.id, "subscribed", instance_id="gw-b")
            await session.commit()
        await asyncio.wait_for(asyncio.shield(old.stopping), 30)
    assert old.processes[second.id].terminated and old.processes[app.id].terminated
    for model, key in ((BotLease, bot.id), (BotLease, second.id), (AppLease, app.id)):
        lease: Any = await db_session.get(model, key, populate_existing=True)
        assert lease.holder_instance == "gw-b"


async def test_shutdown_stops_waiting_when_no_peer_takes_over(
    db_session: AsyncSession, runtime_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """别的网关活着却一直不来认领：等满交接上限为止，剩下的时间照常停子进程、交还租约。"""
    bot, app = await _seed(db_session)
    app.enabled = False
    await db_session.commit()
    clock = SimpleNamespace(now=1000.0)
    for module in (feishu_service, drain):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    async with _stopping_gateway(monkeypatch, {bot.id}) as old:
        await old.another_round()
        clock.now += feishu_service.HANDOFF_SECONDS - 1
        await old.another_round()
        assert not old.processes[bot.id].terminated and not old.stopping.done()
        clock.now += 1
        await asyncio.wait_for(asyncio.shield(old.stopping), 30)
    assert old.processes[bot.id].terminated  # 是请它退出，不是到了总时限被杀掉
    lease = await db_session.get(BotLease, bot.id, populate_existing=True)
    assert lease.holder_instance is None and lease.handoff_requested_at is None
