"""线上默认的几个时限要配得上：心跳漏一两拍不算失联，活着的网关留得住机器人，停机等得到长回答。

间隔和时限都取服务自己的默认值：别处的用例为了快都传了短间隔，默认值之间对不对得上没人管。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterable
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, tasks
from coreman.core.db.models import Bot, BotLease, ProcessInstance, Task, User
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker import service as worker_service
from coreman.runtime.worker.service import WorkerService
from tests.integration.test_worker_service import (
    RecordingHandler,
    _bot,
    _enqueue,
    _run_service,
    _until,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")

# 漏了两拍、第三拍马上就到时，上一次心跳有这么多个间隔那么旧。
MISSED_BEATS = 3


async def _held(
    session: AsyncSession, now: datetime, beats: Iterable[tuple[str, str, float]]
) -> None:
    """每项 (网关名, 平台, 上次心跳是几秒前) 一个网关，名下各挂一个已连上的机器人。"""
    owner = User(login_name="owner", display_name="创建者")
    session.add(owner)
    await session.flush()
    for name, platform, silent in beats:
        await instances.register(
            session, instance_id=name, service=f"gateway-{platform}", version="dev", capacity=None
        )
        bot = Bot(
            bot_key=f"bot-{name}",
            platform=platform,
            name=name,
            created_by=owner.id,
            model="m",
            working_dir="/d",
            credentials_enc="unused",
        )
        session.add(bot)
        await session.flush()
        await leases.ensure_rows(session, platform)
        lease = await leases.acquire(session, bot_id=bot.id, platform=platform, instance_id=name)
        assert lease is not None
        lease.connection_state = "subscribed"
        lease.heartbeat_at = now - timedelta(seconds=silent)
    await session.commit()


async def _holders(session: AsyncSession) -> set[tuple[str, str | None, str]]:
    rows = await session.execute(
        select(Bot.name, BotLease.holder_instance, BotLease.connection_state).join(
            BotLease, BotLease.bot_id == Bot.id
        )
    )
    return {(name, holder, state) for name, holder, state in rows}


async def test_only_bots_of_a_silent_gateway_are_taken_away(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """巡检只放掉没了心跳的网关的机器人：连活着的也放掉，全部机器人每一轮都要掉一次线。"""
    now = datetime.now(UTC)
    await _held(
        db_session, now, [("alive", "wecom", 0), ("slow", "wecom", 25), ("gone", "wecom", 40)]
    )
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert counts["stale_leases"] == 1
    assert await _holders(db_session) == {
        ("alive", "alive", "subscribed"),
        ("slow", "slow", "subscribed"),
        ("gone", None, "disconnected"),
    }


class _Pausing(Exception):
    """循环跑完一轮、正要歇的那一刻。"""


async def _pause_of(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, loop: Coroutine[Any, Any, None]
) -> float:
    """真跑一轮心跳循环，看它打算歇多久：只看构造参数的话，循环里没用上它也发现不了。"""

    class Asyncio:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, seconds: float) -> None:
            raise _Pausing(seconds)

    with monkeypatch.context() as patch:
        patch.setattr(module, "asyncio", Asyncio())
        with pytest.raises(_Pausing) as pausing:
            await asyncio.wait_for(loop, 10)
    return float(pausing.value.args[0])


async def _feishu_renewal_interval(monkeypatch: pytest.MonkeyPatch) -> float:
    service = GatewayFeishuService(port=0)
    try:
        return await _pause_of(monkeypatch, feishu_service, service._heartbeat_loop())
    finally:
        await service._engine.dispose()


async def _worker_heartbeat_interval(monkeypatch: pytest.MonkeyPatch) -> float:
    service = WorkerService(port=0)
    try:
        return await _pause_of(monkeypatch, worker_service, service._heartbeat_loop())
    finally:
        await service._engine.dispose()


async def _wecom_renewal_interval() -> float:
    """企微网关默认多久续一次租约：真跑一轮续约循环，看它打算歇多久。"""
    service = GatewayWecomService(port=0)
    waits: list[float] = []

    class Listener:
        async def wait(self, _channel: str, *, timeout: float) -> list[dict[str, Any]]:  # noqa: ASYNC109
            waits.append(timeout)
            service.request_stop("test")
            return []

    service._listener = Listener()  # type: ignore[assignment]
    try:
        await asyncio.wait_for(service._lease_loop(), 10)
    finally:
        await service._engine.dispose()
    [interval] = waits
    return interval


async def test_a_gateway_that_misses_two_renewals_keeps_its_bots(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """续约慢了一两拍，巡检不放、别的网关也抢不走，机器人不会来回换连接。"""
    intervals = {
        "wecom": await _wecom_renewal_interval(),
        "feishu": await _feishu_renewal_interval(monkeypatch),
    }
    now = datetime.now(UTC)
    await _held(db_session, now, [(p, p, MISSED_BEATS * s) for p, s in intervals.items()])
    takeable = {p: await leases.acquirable(db_session, p) for p in intervals}
    assert takeable == {"wecom": [], "feishu": []}, f"默认续约间隔 {intervals}"
    await db_session.commit()
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert counts["stale_leases"] == 0, f"默认续约间隔 {intervals}"
    assert {holder for _, holder, _ in await _holders(db_session)} == {"wecom", "feishu"}


async def test_a_worker_that_misses_two_heartbeats_keeps_its_answer(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """心跳慢了一两拍，正在写的回答不判成中断，worker 也不标成已停止。"""
    interval = await _worker_heartbeat_interval(monkeypatch)
    bot = await _bot(db_session)
    await instances.register(
        db_session, instance_id="worker", service="worker", version="dev", capacity=1
    )
    [task_id] = await _enqueue(db_session, bot, 1)
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker")
    assert claimed is not None and claimed.id == task_id
    await tasks.start(db_session, task_id)
    now = datetime.now(UTC)
    beat = now - timedelta(seconds=MISSED_BEATS * interval)
    await db_session.execute(update(Task).values(claimed_at=beat, heartbeat_at=beat))
    await db_session.execute(update(ProcessInstance).values(heartbeat_at=beat))
    await db_session.commit()
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert (counts["lost_tasks"], counts["dead_instances"]) == (0, 0), f"默认心跳间隔 {interval} 秒"
    row = await tasks.get(db_session, task_id)
    assert row is not None and row.status == "running"


class StopClock:
    """换进 worker 模块的 `time` 与 `asyncio`：停机等待按用例拨的时间走，其余照旧。"""

    def __init__(self) -> None:
        self.now = self.checked_at = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def monotonic(self) -> float:
        return self.now

    async def wait(self, runs: Iterable[asyncio.Task[None]], *, timeout: float) -> None:  # noqa: ASYNC109
        """等到都做完，或拨过了时限。"""
        runs, limit = list(runs), self.now + timeout
        while self.now < limit and not all(run.done() for run in runs):
            self.checked_at = self.now
            await asyncio.sleep(0.005)
        self.checked_at = self.now


async def test_a_stopping_worker_waits_almost_two_hours_for_an_answer(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发布时长回答还要跑一个多小时：部署给 worker 两小时停机时间，它自己不能先把回答取消。"""
    clock = StopClock()
    monkeypatch.setattr(worker_service, "time", clock)
    monkeypatch.setattr(worker_service, "asyncio", clock)
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    worker = WorkerService(port=0, handlers={"chat": handler})
    runner = await _run_service(worker)
    try:
        [task_id] = await _enqueue(db_session, bot, 1)
        await _until(lambda: handler.started == [task_id], "任务没有跑起来")
        worker.request_stop("SIGTERM")
        await _until(lambda: worker.draining, "worker 没有开始收尾")
        clock.now = 119 * 60.0
        await _until(lambda: clock.checked_at == clock.now, "停机没有在等手上的回答")
        release.set()
        await asyncio.wait_for(asyncio.shield(runner), 15)
    finally:
        release.set()
        worker.request_stop("test")
        await asyncio.wait_for(runner, 15)
    row = await tasks.get(db_session, task_id)
    assert row is not None and row.status == "succeeded", "回答没做完就被取消了"
