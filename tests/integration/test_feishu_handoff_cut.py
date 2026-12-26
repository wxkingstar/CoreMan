"""飞书网关停机交接：接手方一连上，这边对应的旧连接当场断开，不等到交接时限。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from coreman.core.bus import app_leases, leases
from coreman.core.db.models import AppLease, BotLease
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from tests.integration.test_feishu_supervisor import FakeProcess
from tests.integration.test_lease_handoff import _seed

LIMIT = 10.0


async def _until(check: Callable[[], object], what: str) -> None:
    try:
        async with asyncio.timeout(LIMIT):
            while True:
                if check():
                    return
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(f"没等到：{what}") from None


async def test_each_old_connection_is_cut_as_soon_as_its_successor_is_connected(
    db_session: Any, db_engine: Any, runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通机器人和个人助理应用各有一条连接，谁的接手方先连上就先断谁的。"""
    bot, app = await _seed(db_session)
    # 下面换成了更短的间隔，线上用的这个另外看：扫得慢，接手方连上了旧连接也断不掉。
    assert feishu_service.HANDOFF_POLL_SECONDS <= 2
    monkeypatch.setattr(feishu_service, "HANDOFF_POLL_SECONDS", 0.02)
    # 时限放得很长：没当场断开就会一直等，用例在自己的上限内报错，不靠量时间分辨。
    for name in ("HANDOFF_SECONDS", "SHUTDOWN_HARD_SECONDS", "SHUTDOWN_DRAIN_SECONDS"):
        monkeypatch.setattr(feishu_service, name, 600.0)
    service = GatewayFeishuService(port=0, interval=30)
    old: dict[uuid.UUID, FakeProcess] = {}

    async def spawn(key: uuid.UUID, _child: Any) -> FakeProcess:
        old[key] = FakeProcess()
        return old[key]

    monkeypatch.setattr(service, "spawn", spawn)
    scan, rounds = service.reconcile, 0

    async def counted() -> None:
        nonlocal rounds
        await scan()
        rounds += 1

    monkeypatch.setattr(service, "reconcile", counted)
    factory = make_session_factory(db_engine)

    async def take_over() -> None:
        """接手的网关看到交接标记，把两条租约都认领走；这时还没连上。"""
        waiting = {bot.id, app.id}
        while waiting:
            async with factory() as session:
                if bot.id in waiting and await leases.acquire(
                    session, bot_id=bot.id, platform="feishu", instance_id="gw-b"
                ):
                    waiting.discard(bot.id)
                if app.id in waiting and await app_leases.acquire(session, app.id, "gw-b"):
                    waiting.discard(app.id)
                await session.commit()
            await asyncio.sleep(0.01)

    async def connected(store: Any, key: uuid.UUID) -> None:
        async with factory() as session:
            await store.set_state(session, key, "subscribed", instance_id="gw-b")
            await session.commit()

    await service.on_start()
    stopping: asyncio.Task[None] | None = None
    try:
        await _until(lambda: len(old) == 2, "两个旧子进程都起来")
        stopping = asyncio.create_task(service.on_shutdown())
        async with asyncio.timeout(LIMIT):
            await take_over()
        # 只是认领、还没连上：扫描看过了也不能断。第一轮可能是认领之前开始的，所以等两轮。
        seen = rounds
        await _until(lambda: rounds >= seen + 2, "认领之后又扫描过")
        assert not old[bot.id].terminated and not old[app.id].terminated

        await connected(leases, bot.id)
        await _until(lambda: old[bot.id].terminated, "机器人的旧连接断开")
        assert not old[app.id].terminated and not stopping.done()

        await connected(app_leases, app.id)
        await _until(lambda: old[app.id].terminated, "助理应用的旧连接断开")
        # 都交出去了，没有剩下要等的：停机马上结束。
        await _until(stopping.done, "停机结束")
        await stopping
    finally:
        if stopping is None:
            await service.on_shutdown()
        elif not stopping.done():
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
    # 断开只断自己这一半：租约已经是接手方的，不能顺手放掉。
    for model, key in ((BotLease, bot.id), (AppLease, app.id)):
        lease: Any = await db_session.get(model, key, populate_existing=True)
        assert (lease.holder_instance, lease.connection_state) == ("gw-b", "subscribed")
