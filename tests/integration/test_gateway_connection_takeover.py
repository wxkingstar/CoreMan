"""机器人换到另一个网关：旧连接什么时候断、放手的租约多久有人接、排空时不把刚放手的又接回来。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import app_leases, instances, leases
from coreman.core.crypto import Cipher
from coreman.core.db.models import AppLease, Bot, BotLease, User
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.gateway_wecom import service as wecom_service
from coreman.runtime.gateway_wecom.runner import BotRunner
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from coreman.runtime.scheduler import reaper
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_feishu_app_supervisor import _seed
from tests.integration.test_feishu_supervisor import FakeProcess
from tests.integration.test_gateway_wecom import FAST_WS
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings")


async def _register(session: AsyncSession, service: str, *names: str) -> None:
    for name in names:
        await instances.register(
            session, instance_id=name, service=service, version="dev", capacity=None
        )


# ---- 飞书：接手方连上之后 -------------------------------------------------------


async def test_the_old_feishu_connection_is_closed_once_the_successor_is_connected(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """接手方连上之前旧连接留着收消息，连上之后就断：普通机器人和个人助理应用都一样。"""
    _, app, bot = await _seed(db_session)
    await _register(db_session, "gateway-feishu", "gw-a", "gw-b")
    await db_session.commit()
    service = GatewayFeishuService(port=0)
    service.instance_id = "gw-a"
    processes: dict[uuid.UUID, FakeProcess] = {}

    async def spawn(key: uuid.UUID, _child: Any) -> FakeProcess:
        return processes.setdefault(key, FakeProcess())

    monkeypatch.setattr(service, "spawn", spawn)
    try:
        await service.reconcile()
        assert set(processes) == {bot.id, app.id}
        await service.lease_loop.request_handoff()
        await service.app_lease_loop.request_handoff()
        assert await leases.acquire(
            db_session, bot_id=bot.id, platform="feishu", instance_id="gw-b"
        )
        assert await app_leases.acquire(db_session, app.id, "gw-b")
        await db_session.commit()
        await service.reconcile()
        assert not any(process.terminated for process in processes.values())

        await leases.set_state(db_session, bot.id, "subscribed", instance_id="gw-b")
        await app_leases.set_state(db_session, app.id, "subscribed", instance_id="gw-b")
        await db_session.commit()
        await service.reconcile()
        assert processes[bot.id].terminated, "接手方已经连上，机器人的旧连接还开着"
        assert processes[app.id].terminated, "接手方已经连上，助理应用的旧连接还开着"
        assert service.children == {}
        # 租约是接手方的，断开旧连接不能把它一起放掉。
        for model, key in ((BotLease, bot.id), (AppLease, app.id)):
            lease: Any = await db_session.get(model, key, populate_existing=True)
            assert lease.holder_instance == "gw-b"
    finally:
        await service._engine.dispose()


# ---- 企微 ----------------------------------------------------------------------


async def _wecom_bots(session: AsyncSession, *names: str) -> dict[str, uuid.UUID]:
    owner = User(login_name="owner", display_name="张三")
    session.add(owner)
    await session.flush()
    rows = {}
    for name in names:
        credentials = json.dumps({"bot_id": name, "secret": "sec"})
        rows[name] = Bot(
            bot_key=f"demo-{name}",
            platform="wecom",
            name=name,
            created_by=owner.id,
            model="m",
            working_dir="/d",
            credentials_enc=Cipher(MASTER).encrypt(credentials, CREDENTIALS_AAD),
        )
    session.add_all(rows.values())
    await session.commit()
    return {name: bot.id for name, bot in rows.items()}


class Rounds:
    """数一数网关做完了几轮租约扫描。"""

    def __init__(self, service: GatewayWecomService, monkeypatch: pytest.MonkeyPatch) -> None:
        self.started = self.finished = 0
        real = service.lease_loop.round

        async def counted() -> None:
            self.started += 1
            number = self.started
            await real()
            self.finished = number

        monkeypatch.setattr(service.lease_loop, "round", counted)


def _gateway(url: str, **options: Any) -> GatewayWecomService:
    # 握手和静默时限放宽：机器很忙时连接自己重连，会被误当成又认领了一次。
    timing = {**FAST_WS, "subscribe_timeout": 10.0, "idle_timeout": 60.0}
    return GatewayWecomService(
        port=0,
        poll_interval=0.2,
        ws_config=WsConfig(url=url, **timing),
        stop_grace_seconds=10,
        **options,
    )


async def _until(ready: Any, failure: str) -> None:
    try:
        async with asyncio.timeout(10):
            while not ready():  # noqa: ASYNC110 等的是服务和假服务端的普通状态
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(failure) from None


async def test_a_bot_freed_from_a_dead_gateway_is_picked_up_at_once(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """看护放掉死网关的租约时会叫醒别的网关，不用等到它们自己的下一次扫描。"""
    ids = await _wecom_bots(db_session, "one")
    await _register(db_session, "gateway-wecom", "gw-lost")
    await leases.ensure_rows(db_session, "wecom")
    assert await leases.acquire(
        db_session, bot_id=ids["one"], platform="wecom", instance_id="gw-lost"
    )
    await db_session.commit()
    fake = FakeWeComWs(accepted={"one": "sec"})
    # 自己的扫描间隔拉到用例跑不到的时长：能叫醒它的只有通知。
    service = _gateway(await fake.start(), lease_interval=600.0)
    rounds = Rounds(service, monkeypatch)
    runner = asyncio.create_task(service.run())
    try:
        await _until(lambda: rounds.finished >= 1, "网关没有做第一轮扫描")
        assert fake.subscribe_attempts == 0
        # 心跳过期和放掉租约在同一个事务里：网关看到时租约已经没人持有。
        now = datetime.now(UTC)
        await db_session.execute(update(BotLease).values(heartbeat_at=now - timedelta(minutes=5)))
        assert await reaper.release_stale_leases(db_session, now) == 1
        await db_session.commit()
        await _until(lambda: "one" in fake.connections, "租约放掉了，网关没有马上来接")
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 15)
        await fake.stop()


async def test_a_draining_gateway_does_not_take_back_the_bot_it_just_let_go(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实例排空要一批批来：先放手的机器人留给别的网关接，自己的扫描不能又把它连回来。"""
    ids = await _wecom_bots(db_session, "one", "two")
    factory = make_session_factory(db_engine)
    fake = FakeWeComWs(accepted={"one": "sec", "two": "sec"})
    service = _gateway(await fake.start(), lease_interval=0.05, heartbeat_seconds=0.05)
    rounds = Rounds(service, monkeypatch)
    monkeypatch.setattr(wecom_service, "DRAIN_GAP_SECONDS", 0.0)
    scanned_meanwhile = False
    real_drain = BotRunner.drain

    async def slow_for_two(runner: BotRunner) -> None:
        """第二个机器人收尾慢：等第一个放手之后网关又完整扫描过一轮，才收完。"""
        nonlocal scanned_meanwhile
        if runner.bot.id == ids["two"]:
            async with asyncio.timeout(10):
                while True:
                    async with factory() as session:
                        lease = await session.get(BotLease, ids["one"])
                    if lease is not None and lease.released_at is not None:
                        break
                    if fake.subscribe_attempts > 2:
                        break  # 已经被连回来了
                    await asyncio.sleep(0.01)
                following = rounds.started + 1
                while rounds.finished < following:  # noqa: ASYNC110 计数器
                    await asyncio.sleep(0.01)
            scanned_meanwhile = True
        await real_drain(runner)

    monkeypatch.setattr(BotRunner, "drain", slow_for_two)
    runner = asyncio.create_task(service.run())
    try:
        await _until(lambda: len(fake.connections) == 2, "两个机器人没有都连上")
        await _until(lambda: len(service.runners) == 2, "两个机器人没有都连上")
        async with factory() as session:
            assert await instances.request_drain(session, service.instance_id)
            await session.commit()
        await asyncio.wait_for(runner, 15)
        assert scanned_meanwhile
        assert fake.subscribe_attempts == 2, "刚放手的机器人又被自己连了回来"
        async with factory() as session:
            rows = (await session.scalars(select(BotLease))).all()
        assert [(row.holder_instance, int(row.generation)) for row in rows] == [(None, 1)] * 2
    finally:
        service.request_stop("test")
        await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 15)
        await fake.stop()
