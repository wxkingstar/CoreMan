"""网关与运行时进程的兜底：坏掉一个机器人、库断一会儿、平台慢半拍，其余的照常工作。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import instances, outbox
from coreman.core.bus.notify import Listener, asyncpg_dsn, notify
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotLease, OutboxItem, ProcessInstance, User
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.base import Service
from coreman.runtime.gateway_common.lease_loop import LeaseCoordinator
from coreman.runtime.gateway_feishu.service import GatewayFeishuService
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_feishu_supervisor import FakeProcess
from tests.integration.test_feishu_transport import FakeAPI, seed
from tests.integration.test_gateway_wecom import FAST_WS
from tests.integration.worker_helpers import MASTER


async def until(ready: Callable[[], Any], what: str) -> Any:
    for _ in range(400):
        value = ready()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(0.02)
    raise AssertionError(f"没等到：{what}")


async def _bots(session: AsyncSession, platform: str, *credentials: str) -> list[Bot]:
    owner = User(display_name="张三")
    session.add(owner)
    await session.flush()
    bots = [
        Bot(
            bot_key=f"demo-bot-{index}",
            platform=platform,
            name=f"demo-bot-{index}",
            created_by=owner.id,
            model="m",
            working_dir=f"/d{index}",
            credentials_enc=value,
        )
        for index, value in enumerate(credentials)
    ]
    session.add_all(bots)
    await instances.register(
        session, instance_id="gw-a", service=f"gateway-{platform}", version="dev", capacity=None
    )
    await session.commit()
    return bots


async def _lease(factory: Any, bot_id: uuid.UUID) -> BotLease:
    async with factory() as session:
        lease = await session.get(BotLease, bot_id)
        assert lease is not None
        return lease


# ---- 认领后连不上 -----------------------------------------------------------


class Hooks:
    """认领后怎么连由用例给；其余与真实网关一样记着手上的连接。"""

    def __init__(self, connect: Callable[[uuid.UUID], Awaitable[bool]]) -> None:
        self.connected: dict[uuid.UUID, int] = {}
        self.connect = connect

    def lease_connected(self) -> Collection[uuid.UUID]:
        return list(self.connected)

    async def lease_connect(self, bot_id: uuid.UUID, generation: int) -> bool:
        if not await self.connect(bot_id):
            return False
        self.connected[bot_id] = generation
        return True

    async def lease_orphaned(self, bot_id: uuid.UUID) -> None:
        self.connected.pop(bot_id, None)

    async def lease_drain(self, bot_id: uuid.UUID) -> None:
        self.connected.pop(bot_id)

    async def lease_maintain(self, held: list[Any]) -> None:
        return None


def _coordinator(factory: Any, hooks: Hooks) -> LeaseCoordinator:
    return LeaseCoordinator(
        platform="feishu", instance_id=lambda: "gw-a", factory=factory, hooks=hooks
    )


@pytest.mark.parametrize("failure", ["raises", "unavailable"])
async def test_bot_that_cannot_connect_returns_its_lease_and_does_not_block_the_next(
    db_session: AsyncSession, db_engine: AsyncEngine, failure: str
) -> None:
    await _bots(db_session, "feishu", "x", "x")
    factory = make_session_factory(db_engine)
    tried: list[uuid.UUID] = []
    holder_of_first: list[str | None] = []

    async def connect(bot_id: uuid.UUID) -> bool:
        tried.append(bot_id)
        if len(tried) > 1:
            holder_of_first.append((await _lease(factory, tried[0])).holder_instance)
            return True
        if failure == "raises":
            raise RuntimeError("bad credentials")
        return False

    hooks = Hooks(connect)
    await _coordinator(factory, hooks).round()
    broken, healthy = tried
    assert list(hooks.connected) == [healthy]
    # 连不上的当场交还，不等后面的机器人都连完：别的网关马上就能来接。
    assert holder_of_first == [None]
    assert (await _lease(factory, broken)).holder_instance is None
    assert (await _lease(factory, healthy)).holder_instance == "gw-a"


async def test_lease_without_a_connection_is_returned_on_the_next_scan(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    [bot] = await _bots(db_session, "feishu", "x")
    factory = make_session_factory(db_engine)

    async def connect(bot_id: uuid.UUID) -> bool:
        return True

    hooks = Hooks(connect)
    coordinator = _coordinator(factory, hooks)
    await coordinator.round()
    assert (await _lease(factory, bot.id)).holder_instance == "gw-a"
    # 连接没了、租约还占着：不交还的话心跳一直续着，谁也接不走。
    hooks.connected.clear()
    await coordinator.round()
    assert (await _lease(factory, bot.id)).holder_instance is None
    await coordinator.round()
    assert hooks.connected == {bot.id: 2}


def _wecom_credentials(**values: str) -> str:
    return Cipher(MASTER).encrypt(json.dumps(values), CREDENTIALS_AAD)


@pytest.mark.usefixtures("runtime_settings")
async def test_wecom_bot_with_broken_credentials_does_not_affect_the_others(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    good, unreadable, no_secret, no_bot_id = await _bots(
        db_session,
        "wecom",
        _wecom_credentials(bot_id="bot1", secret="sec"),
        "damaged",
        _wecom_credentials(bot_id="bot2"),
        _wecom_credentials(secret="sec"),
    )
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start(), **FAST_WS))
    service.instance_id = "gw-a"
    factory = make_session_factory(db_engine)
    try:
        await service._lease_round()
        await until(lambda: "bot1" in fake.connections, "正常的机器人没连上")
        assert list(service.runners) == [good.id]
        assert (await _lease(factory, good.id)).holder_instance == "gw-a"
        for bot in (unreadable, no_secret, no_bot_id):
            assert (await _lease(factory, bot.id)).holder_instance is None
        # 从没拿残缺的凭证去连过企微。
        assert fake.subscribe_attempts == 1
    finally:
        await service._drain_all()
        await service._engine.dispose()
        await fake.stop()


@pytest.mark.usefixtures("runtime_settings")
@pytest.mark.parametrize(
    "broken", ["damaged", _wecom_credentials(bot_id="bot1")], ids=["unreadable", "incomplete"]
)
async def test_wecom_bot_disconnects_when_its_credentials_become_unusable(
    db_session: AsyncSession, db_engine: AsyncEngine, broken: str
) -> None:
    [bot] = await _bots(db_session, "wecom", _wecom_credentials(bot_id="bot1", secret="sec"))
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service = GatewayWecomService(port=0, ws_config=WsConfig(url=await fake.start(), **FAST_WS))
    service.instance_id = "gw-a"
    try:
        await service._lease_round()
        await until(lambda: "bot1" in fake.connections, "机器人没连上")
        bot.credentials_enc = broken
        await db_session.commit()
        await service._apply_bot_change(bot.id)
        # 旧密钥不能继续用：断开并交还租约，而不是挂着原来的连接。
        assert service.runners == {}
        lease = await _lease(make_session_factory(db_engine), bot.id)
        assert lease.holder_instance is None
    finally:
        await service._drain_all()
        await service._engine.dispose()
        await fake.stop()


# ---- 飞书 supervisor：换密钥 --------------------------------------------------


@pytest.mark.usefixtures("runtime_settings")
@pytest.mark.parametrize("change", ["secret", "generation"])
async def test_feishu_bot_child_restarts_when_its_secret_or_lease_generation_changes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    [bot, other] = await _bots(db_session, "feishu", "first", "unchanged")
    service = GatewayFeishuService(port=0)
    service.instance_id = "gw-a"
    started: list[tuple[uuid.UUID, int, FakeProcess]] = []

    async def spawn(bot_id: uuid.UUID, child: Any) -> FakeProcess:
        process = FakeProcess()
        started.append((bot_id, child.generation, process))
        return process

    monkeypatch.setattr(service, "spawn", spawn)
    try:
        await service.reconcile()
        assert {bot_id for bot_id, _, _ in started} == {bot.id, other.id}
        await service.reconcile()
        assert len(started) == 2  # 什么都没变，不重启
        if change == "secret":
            bot.credentials_enc = "second"
        else:
            await db_session.execute(
                update(BotLease).where(BotLease.bot_id == bot.id).values(generation=7)
            )
        await db_session.commit()
        await service.reconcile()
        old, new = [(generation, p) for bot_id, generation, p in started if bot_id == bot.id]
        assert old[1].terminated and not new[1].terminated
        assert new[0] == (7 if change == "generation" else 1)
        # 重启时租约不交出去；没改的机器人不受影响。
        lease = await _lease(service.factory, bot.id)
        assert lease.holder_instance == "gw-a"
        assert len([1 for bot_id, _, _ in started if bot_id == other.id]) == 1
        await service.reconcile()
        assert len(started) == 3  # 只重启一次
    finally:
        await service._engine.dispose()


# ---- 停机前数能接手的网关 -----------------------------------------------------


@pytest.mark.parametrize(
    ("values", "peers"),
    [
        ({}, 1),
        ({"heartbeat_at": func.now() - timedelta(seconds=29)}, 1),
        ({"heartbeat_at": func.now() - timedelta(seconds=31)}, 0),
        ({"stopped_at": func.now()}, 0),
        ({"drain_requested_at": func.now()}, 0),
        ({"service": "gateway-wecom"}, 0),
    ],
    ids=["alive", "recent", "silent", "stopped", "draining", "other-service"],
)
async def test_only_live_gateways_of_the_same_service_can_take_over(
    db_session: AsyncSession, values: dict[str, Any], peers: int
) -> None:
    for name in ("gw-a", "gw-b"):
        await instances.register(
            db_session, instance_id=name, service="gateway-feishu", version="dev", capacity=None
        )
    if values:
        await db_session.execute(
            update(ProcessInstance).where(ProcessInstance.id == "gw-b").values(**values)
        )
    assert await instances.live_peers(db_session, "gateway-feishu", "gw-a") == peers


# ---- 数据库通知监听 -----------------------------------------------------------


async def test_listener_keeps_trying_until_the_database_is_back(
    db_session: AsyncSession, migrated_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsn = asyncpg_dsn(migrated_database)
    listener = Listener(dsn, ["outbox_added"], reconnect_base=0.05)
    await listener.start()
    real, tried = asyncpg.connect, []
    # 重启中的库：先连不上，再是「正在启动」，都不能让监听停掉。
    outage: list[Exception] = [
        ConnectionRefusedError("connection refused"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
        OSError("network is unreachable"),
    ]

    async def connect(*args: Any, **kwargs: Any) -> Any:
        if args == (dsn,):
            tried.append(time.monotonic())
            if outage:
                raise outage.pop(0)
        return await real(*args, **kwargs)

    monkeypatch.setattr(asyncpg, "connect", connect)
    try:
        assert listener._conn is not None
        await listener._conn.close()
        await until(lambda: listener.connected, "库恢复后监听没有重连")
        assert len(tried) == 4
        # 越等越久：库还没起来时不密集重试。
        waits = [later - earlier for earlier, later in zip(tried, tried[1:], strict=False)]
        assert waits[0] >= 0.1 and waits[1] >= 0.2 and waits[2] >= 0.4
        await notify(db_session, "outbox_added", {"bot_id": "b"})
        await db_session.commit()
        assert await listener.wait("outbox_added", timeout=2.0) == [{"bot_id": "b"}]
        # 恢复之后再断一次，照样连得回来。
        await listener._conn.close()
        await until(lambda: len(tried) == 5 and listener.connected, "第二次断开后没有重连")
    finally:
        await listener.stop()


# ---- 出站重试间隔 -------------------------------------------------------------


async def test_failed_deliveries_wait_longer_each_time_before_giving_up(
    db_session: AsyncSession,
) -> None:
    [bot] = await _bots(db_session, "feishu", "x")
    item = await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key="1:send:0",
        target={"chat_id": "oc1"},
        payload={"markdown": "a"},
    )
    assert item is not None
    waits = []
    while await outbox.mark_failed(db_session, item.id, "boom") == "pending":
        # 同一事务里 now() 不变，差值就是定下的等待时间。
        delay = await db_session.scalar(
            select(func.extract("epoch", OutboxItem.not_before - func.now())).where(
                OutboxItem.id == item.id
            )
        )
        waits.append(round(float(delay)))
        assert await outbox.claim_next(db_session, bot_id=bot.id) is None  # 没到点不重发
    # 平台断两三分钟也还有机会发出去，不会几秒内把次数用完。
    assert waits == [2, 10, 30, 120, 120]


# ---- 收到即打的表情 -----------------------------------------------------------


class SlowReactions(FakeAPI):
    """打表情的请求停在路上，等用例放行。"""

    def __init__(self) -> None:
        super().__init__()
        self.arrived, self.release = asyncio.Event(), asyncio.Event()
        self.refused: set[str] = set()

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        await super().call(method, path, **kwargs)
        if method == "GET":
            return {"data": {"user_count": "1"}}
        if method == "POST":
            if any(mid in path for mid in self.refused):
                raise FeishuError(231003)
            self.arrived.set()
            await self.release.wait()
        return {"data": {"reaction_id": "react1"}}

    def paths(self, method: str) -> list[str]:
        return [path for m, path, _ in self.calls if m == method]


@pytest.fixture
def _no_call_spacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


@pytest.mark.usefixtures("_no_call_spacing")
async def test_emoji_still_on_its_way_when_the_message_is_done_is_taken_back(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, generation = await seed(db_session)
    api: Any = SlowReactions()
    acks = FeishuTransport(
        make_session_factory(db_engine),
        api,
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
    ).acks
    acks.start("oc1", "om_1")
    await asyncio.wait_for(api.arrived.wait(), 5)
    # 这一批已经处理完，表情却还没打上：此刻没有可撤的。
    await acks.clear("oc1", "om_1")
    assert api.paths("DELETE") == []
    api.release.set()
    await asyncio.gather(*acks._tasks)
    assert api.paths("DELETE") == ["/open-apis/im/v1/messages/om_1/reactions/react1"]


@pytest.mark.usefixtures("_no_call_spacing")
async def test_refused_emoji_does_not_disturb_the_other_messages(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, generation = await seed(db_session)
    api: Any = SlowReactions()
    api.release.set()
    api.refused = {"om_1"}
    acks = FeishuTransport(
        make_session_factory(db_engine),
        api,
        bot_id=bot.id,
        instance_id="old",
        generation=generation,
    ).acks
    for mid in ("om_1", "om_2"):
        acks.start("oc1", mid)
    # 打不上（消息已撤回等）只记一笔，不往外抛。
    await asyncio.gather(*acks._tasks)
    assert len(api.paths("POST")) == 2 and api.paths("DELETE") == []
    await acks.clear("oc1", "om_2")
    # 只撤真正打上的那个。
    assert api.paths("DELETE") == ["/open-apis/im/v1/messages/om_2/reactions/react1"]


# ---- 运行时进程的监控指标 ------------------------------------------------------


class Probe(Service):
    def __init__(self, **attributes: Any) -> None:
        super().__init__("worker", port=0, heartbeat_seconds=0.05)
        for name, value in attributes.items():
            setattr(self, name, value)


async def _scrape(service: Service) -> httpx.Response:
    running = asyncio.create_task(service.run())
    try:
        await until(lambda: service.bound_port, "服务没有监听端口")
        async with httpx.AsyncClient(trust_env=False) as client:
            return await client.get(f"http://127.0.0.1:{service.bound_port}/metrics")
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 5)


@pytest.mark.usefixtures("runtime_settings")
@pytest.mark.parametrize("attribute", ["factory", "_factory"])
async def test_runtime_process_serves_metrics_with_queue_counts(
    db_session: AsyncSession, db_engine: AsyncEngine, attribute: str
) -> None:
    bot, _, _ = await seed(db_session)  # 带一个排队中的任务
    response = await _scrape(Probe(**{attribute: make_session_factory(db_engine)}))
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; version=0.0.4"
    lines = response.text.splitlines()
    assert 'coreman_tasks_queued{lane="normal"} 1.0' in lines
    # 进程自己记的耗时、失败计数也在里面。
    assert any(line.startswith("coreman_outbox_failed_total ") for line in lines)


@pytest.mark.usefixtures("runtime_settings")
async def test_metrics_report_failure_without_details_when_the_database_is_down() -> None:
    engine = create_async_engine("postgresql+asyncpg://user:secret-pass@127.0.0.1:1/x")
    try:
        response = await _scrape(Probe(factory=make_session_factory(engine)))
    finally:
        await engine.dispose()
    assert response.status_code == 503
    assert response.text == "coreman_metrics_collection_success 0\n"
