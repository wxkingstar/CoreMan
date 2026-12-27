"""飞书网关的常驻循环：库抖过之后接着扫描和续约，按默认间隔续得住自己的租约，不替死掉的网关续，
助理应用和普通机器人各扫各的，子进程真的退了才交还租约。

循环、SQL、租约规则都是真的；假的只有时钟（网关里的 `asyncio.sleep` 归用例拨，不真等）、数据库
故障和 SDK 子进程。
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.util import await_only

from coreman.core.bus import app_leases, instances, leases
from coreman.core.db.models import AppLease, Bot, BotLease
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu import service as feishu_service
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from tests.integration.test_feishu_app_supervisor import _seed
from tests.integration.test_feishu_supervisor import FakeProcess

pytestmark = pytest.mark.usefixtures("runtime_settings")

# 一次重启里网关会撞上的几种错误，类型互不相同：连不上、连得太慢、正在启动、连着的断了。
OUTAGES: list[Callable[[], Exception]] = [
    lambda: ConnectionRefusedError("connection refused"),
    lambda: TimeoutError(),
    lambda: asyncpg.CannotConnectNowError("the database system is starting up"),
    lambda: OperationalError("SELECT 1", {}, Exception("connection is closed")),
]


class Clock:
    """换进网关模块的 `asyncio`：只有 `sleep` 归用例拨，其余照旧。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeping: dict[asyncio.Future[None], float] = {}

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def sleep(self, seconds: float) -> None:
        wake = asyncio.get_running_loop().create_future()
        self.sleeping[wake] = self.now + seconds
        await wake


class Gateway:
    """跑起来的飞书网关，和用例自己的一条数据库连接（故障只影响网关那边）。"""

    def __init__(self, engine: AsyncEngine, clock: Clock, **options: Any) -> None:
        self.clock, self.db = clock, make_session_factory(engine)
        self.service = GatewayFeishuService(port=0, **options)
        self.outage: Callable[[], Exception] | None = None
        self.missing_table = ""
        self.started: list[uuid.UUID] = []
        self.service.spawn = self.spawn  # type: ignore[assignment,method-assign]
        event.listen(self.service._engine.sync_engine, "before_cursor_execute", self.execute)

    async def spawn(self, key: uuid.UUID, _child: Any) -> FakeProcess:
        self.started.append(key)
        return FakeProcess()

    def execute(self, _conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        # 真的查询要等网络：不让出的话，循环出错后不歇着重试会把整个用例卡死，超时也叫不醒。
        await_only(asyncio.sleep(0))
        if self.outage is not None:
            raise self.outage()
        if self.missing_table and self.missing_table in statement:
            raise ProgrammingError(statement, {}, Exception("relation does not exist"))

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """起服务并做完第一轮；收尾只停循环，停机流程另有用例。"""
        await self.service.on_start()
        try:
            async with asyncio.timeout(30):
                await self.settle()
                yield
                assert not self.service._stop.is_set(), "没人叫停，网关自己要退出"
        finally:
            self.outage, self.missing_table = None, ""  # 故障还在的话，扫描出错会盖掉取消
            for job in self.service._jobs:
                job.cancel()
            await asyncio.gather(*self.service._jobs, return_exceptions=True)
            await self.service._engine.dispose()

    async def settle(self) -> None:
        """等每条循环都做完手上这一轮、重新睡下；有哪条没了就当场失败。"""
        jobs = self.service._jobs
        while len(self.clock.sleeping) < len(jobs):
            gone = [job.get_name() for job in jobs if job.done()]
            assert not gone, f"循环停了，要人工重启才恢复：{gone}"
            await asyncio.sleep(0.002)

    async def wait_for_next_round(self) -> None:
        """时间走到下一轮的前一刻，先不叫醒：心跳在这时最旧。"""
        due = min(self.clock.sleeping.values())
        async with self.db() as session:
            for table in ("bot_leases", "app_leases", "process_instances"):
                older = (
                    f"UPDATE {table} SET heartbeat_at = heartbeat_at - make_interval(secs => :s)"
                )
                await session.execute(text(older), {"s": due - self.clock.now})
            await session.commit()
        self.clock.now = due

    async def round(self) -> None:
        """到点的循环各做一轮。"""
        if min(self.clock.sleeping.values()) > self.clock.now:
            await self.wait_for_next_round()
        for wake, due in list(self.clock.sleeping.items()):
            if due <= self.clock.now:
                del self.clock.sleeping[wake]
                wake.set_result(None)
        await self.settle()

    async def takeable(self) -> list[uuid.UUID]:
        """此刻别的网关能抢走的机器人和助理应用。"""
        async with self.db() as session:
            return [
                *await leases.acquirable(session, "feishu"),
                *await app_leases.acquirable(session),
            ]

    async def looks_alive(self) -> bool:
        """别的网关停机时，还会不会把连接交给它。"""
        async with self.db() as session:
            return await instances.live_peers(session, "gateway-feishu", "gw-other") == 1

    async def lease(self, key: uuid.UUID) -> BotLease | AppLease:
        async with self.db() as session:
            row = await session.get(BotLease, key) or await session.get(AppLease, key)
            assert row is not None
            return row


@pytest.fixture
def gateway(db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Gateway]:
    clock = Clock()
    monkeypatch.setattr(feishu_service, "asyncio", clock)
    return lambda **options: Gateway(db_engine, clock, **options)


async def test_both_loops_carry_on_after_a_database_outage(
    db_session: AsyncSession, gateway: Callable[..., Gateway]
) -> None:
    """库重启的几秒里每一轮都出错：恢复之后照常续约、照常认领新机器人，不用重启网关。"""
    owner, app, bot = await _seed(db_session)
    gw = gateway(interval=1)
    async with gw.running():
        assert sorted(gw.started) == sorted([app.id, bot.id])
        for gw.outage in OUTAGES:
            await gw.round()
        gw.outage = None
        newcomer = Bot(
            bot_key="demo-bot-2",
            platform="feishu",
            name="demo-bot-2",
            created_by=owner.id,
            model="m",
            working_dir="/d2",
            credentials_enc="unused",
        )
        db_session.add(newcomer)
        await db_session.commit()
        before = {key: (await gw.lease(key)).heartbeat_at for key in (bot.id, app.id)}
        await gw.round()
        assert gw.started[2:] == [newcomer.id]
        for key, heartbeat_at in before.items():
            lease = await gw.lease(key)
            assert lease.heartbeat_at > heartbeat_at and lease.generation == 1


async def test_leases_never_look_abandoned_at_the_default_pace(
    db_session: AsyncSession, gateway: Callable[..., Gateway]
) -> None:
    """间隔用线上的默认值，中间还丢了一拍：任何时候别的网关都抢不走，不会来回换手。"""
    _, app, bot = await _seed(db_session)
    gw = gateway()
    lost = iter([None, OUTAGES[0]])
    async with gw.running():
        while gw.clock.now < 60:
            await gw.wait_for_next_round()
            assert await gw.takeable() == [], f"第 {gw.clock.now:.0f} 秒租约已经过期"
            assert await gw.looks_alive(), f"第 {gw.clock.now:.0f} 秒被当成已经退出"
            gw.outage = next(lost, None)
            await gw.round()
        assert sorted(gw.started) == sorted([app.id, bot.id])
        for key in (app.id, bot.id):
            lease = await gw.lease(key)
            assert (lease.holder_instance, lease.generation) == (gw.service.instance_id, 1)


async def test_connections_of_a_dead_gateway_are_taken_over_once_its_heartbeat_expires(
    db_session: AsyncSession, gateway: Callable[..., Gateway]
) -> None:
    """活着的网关只续自己的租约：替死掉的那个也续上，它的机器人就永远没人接。"""
    _, app, bot = await _seed(db_session)
    await instances.register(
        db_session, instance_id="gw-dead", service="gateway-feishu", version="dev", capacity=None
    )
    await leases.ensure_rows(db_session, "feishu")
    await app_leases.ensure_rows(db_session)
    assert await leases.acquire(db_session, bot_id=bot.id, platform="feishu", instance_id="gw-dead")
    assert await app_leases.acquire(db_session, app.id, "gw-dead")
    await db_session.commit()
    gw = gateway()
    async with gw.running():
        assert gw.started == []  # 心跳还新鲜，不抢
        while gw.clock.now < leases.STALE_AFTER_SECONDS + 5:
            await gw.round()
        assert sorted(gw.started) == sorted([app.id, bot.id])
        for key in (app.id, bot.id):
            lease = await gw.lease(key)
            assert (lease.holder_instance, lease.generation) == (gw.service.instance_id, 2)


@pytest.mark.parametrize("missing", ["app_leases", "bot_leases"])
async def test_bots_and_assistant_apps_are_claimed_independently(
    db_session: AsyncSession, gateway: Callable[..., Gateway], missing: str
) -> None:
    """一边的扫描每轮都出错（如表还没迁移出来）：另一边照样认领，恢复后出错的那边也接上。"""
    _, app, bot = await _seed(db_session)
    working, blocked = (bot, app) if missing == "app_leases" else (app, bot)
    gw = gateway(interval=1)
    gw.missing_table = missing
    async with gw.running():
        assert gw.started == [working.id]
        assert (await gw.lease(working.id)).holder_instance == gw.service.instance_id
        await gw.round()
        assert list(gw.service.children) == [working.id]
        gw.missing_table = ""
        await gw.round()
        assert gw.started == [working.id, blocked.id]


async def test_lease_is_given_back_only_after_a_killed_child_is_gone(
    db_session: AsyncSession, gateway: Callable[..., Gateway]
) -> None:
    """强杀也要等进程真的退了才交还租约：交早了，接手方会和还没退的旧连接同时连着。"""
    _, _, bot = await _seed(db_session)
    gw = gateway(interval=1)
    holder_at_exit: list[str | None] = []

    class SlowToDie(FakeProcess):
        killed = False

        def terminate(self) -> None:
            self.terminated = True

        def kill(self) -> None:
            self.killed = True

        async def wait(self) -> int | None:
            if not self.killed:
                raise TimeoutError  # 等满时限还没退
            holder_at_exit.append((await gw.lease(bot.id)).holder_instance)
            self.returncode = -9
            return self.returncode

    async with gw.running():
        gw.service.children[bot.id].process = SlowToDie()  # type: ignore[assignment]
        bot.enabled = False
        await db_session.commit()
        await gw.round()
        assert holder_at_exit == [gw.service.instance_id]
        assert (await gw.lease(bot.id)).holder_instance is None
