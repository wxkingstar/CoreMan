"""飞书网关先连后断：停机的实例请别的实例接手，旧连接留到接手方连上再断。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Collection
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from coreman.core.bus import app_leases, instances, leases
from coreman.core.db.models import AppLease, Bot, BotLease, PlatformApp, User
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_common import lease_loop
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


async def test_shutdown_hands_off_to_a_live_peer_before_stopping_children(
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    runtime_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _ = await _seed(db_session)
    monkeypatch.setattr(feishu_service, "HANDOFF_POLL_SECONDS", 0.05)
    service = GatewayFeishuService(port=0, interval=30)
    processes: list[FakeProcess] = []

    async def spawn(key: uuid.UUID, child: Any) -> FakeProcess:
        process = FakeProcess()
        processes.append(process)
        return process

    monkeypatch.setattr(service, "spawn", spawn)
    await service.on_start()
    for _ in range(100):
        if bot.id in service.children and service.children[bot.id].process:
            break
        await asyncio.sleep(0.02)
    first = processes[0]
    factory = make_session_factory(db_engine)

    async def peer_takes_over() -> None:
        """gw-b：看到交接标记就认领，过一会儿连上。"""
        while True:
            async with factory() as session:
                taken = await leases.acquire(
                    session, bot_id=bot.id, platform="feishu", instance_id="gw-b"
                )
                await session.commit()
            if taken is not None:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.2)
        assert not first.terminated  # 接手方连上之前旧子进程还在收事件
        async with factory() as session:
            await leases.set_state(session, bot.id, "subscribed", instance_id="gw-b")
            await session.commit()

    peer = asyncio.create_task(peer_takes_over())
    await service.on_shutdown()
    await peer
    assert first.terminated
    lease = await db_session.get(BotLease, bot.id, populate_existing=True)
    assert lease.holder_instance == "gw-b"
