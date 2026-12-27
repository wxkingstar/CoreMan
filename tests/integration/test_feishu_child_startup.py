"""飞书子进程起步：用自己应用的凭证连上，没连上不报已连上，不同应用互不排斥，
锁连接不拖住数据库维护。

只把飞书换成假的（凭证对不上就拒绝，和真的一样）；读机器人、解密、应用锁、租约、出站都是真的。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import multiprocessing
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import instances, leases, outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotLease, OutboxItem, User
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuClient
from coreman.runtime.gateway_feishu import child
from coreman.runtime.gateway_feishu.channel import DurableChannel
from tests.integration.test_collaboration_setup import prepared
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings")

ME = "gw-a"
LIMIT = 20.0


async def until(ready: Callable[[], Any], what: str) -> None:
    try:
        async with asyncio.timeout(LIMIT):
            while True:
                value = ready()
                if await value if asyncio.iscoroutine(value) else value:
                    return
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError(f"没等到：{what}") from None


class Platform:
    """假的飞书：每个应用只认自己的密钥；记下哪些应用连着、各自发出了什么。"""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.connected: set[str] = set()
        self.sent: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path.endswith("/tenant_access_token/internal"):
            if self.secrets.get(body["app_id"]) != body["app_secret"]:
                return httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})
            token = f"t-{body['app_id']}"
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": token, "expire": 7200}
            )
        if request.url.path == "/open-apis/im/v1/messages":
            app_id = request.headers["Authorization"].removeprefix("Bearer t-")
            self.sent.append((app_id, body["content"]))
        return httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})

    def client(self, app_id: str, secret: str) -> FeishuClient:
        http = httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(self)
        )
        return FeishuClient(app_id, secret, http=http)

    def channel(self, **kwargs: Any) -> DurableChannel:
        platform = self

        class LongConnection(DurableChannel):
            async def start_background(self, **_: Any) -> None:
                if platform.secrets.get(self._config.app_id) != self._config.app_secret:
                    raise RuntimeError("app secret invalid")
                platform.connected.add(self._config.app_id)

            async def disconnect(self) -> None:
                platform.connected.discard(self._config.app_id)

        return LongConnection(**kwargs)


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Platform:
    fake = Platform()
    monkeypatch.setattr(child, "FeishuClient", fake.client)
    monkeypatch.setattr(child, "DurableChannel", fake.channel)
    monkeypatch.setattr(child, "configure_logging", lambda **_: None)
    monkeypatch.setattr(child, "IDLE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(child, "ERROR_BACKOFF_SECONDS", 0.05)
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)
    # 子进程由 supervisor 拉起才有父进程哨兵；用例在本进程里直接跑它。
    supervisor = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: supervisor)
    return fake


async def _claimed_bot(session: Any, platform: Platform, app_id: str) -> Bot:
    """一个租约已在本网关手里的机器人，它的应用有自己的密钥。"""
    platform.secrets[app_id] = f"synthetic-{app_id}"
    owner = User(display_name="张三")
    session.add(owner)
    await session.flush()
    credentials = {"app_id": app_id, "app_secret": platform.secrets[app_id]}
    bot = Bot(
        bot_key=f"bot-{app_id}",
        platform="feishu",
        name="demo-bot",
        created_by=owner.id,
        model="m",
        working_dir="/d",
        credentials_enc=encrypt_json(Cipher(MASTER), credentials, CREDENTIALS_AAD),
    )
    session.add(bot)
    await session.flush()
    await _claim(session, bot)
    return bot


async def _claim(session: Any, bot: Bot) -> None:
    await instances.register(
        session, instance_id=ME, service="gateway-feishu", version="dev", capacity=None
    )
    await session.flush()
    await leases.ensure_rows(session, "feishu")
    lease = await leases.acquire(session, bot_id=bot.id, platform="feishu", instance_id=ME)
    assert lease is not None and lease.generation == 1
    await session.commit()


@contextlib.asynccontextmanager
async def _running(factory: Any, *bots: Bot) -> AsyncIterator[None]:
    """各跑一个子进程，等到都标成已连上。"""
    children = [asyncio.create_task(child.run_child(bot.id, ME, 1)) for bot in bots]

    async def all_subscribed() -> bool:
        for task in children:
            if task.done():
                task.result()
                raise AssertionError("子进程提前退出")
        async with factory() as session:
            rows = [await session.get(BotLease, bot.id) for bot in bots]
        return all(row.connection_state == "subscribed" for row in rows)

    try:
        await until(all_subscribed, "子进程都连上")
        yield
    finally:
        for task in children:
            task.cancel()
        await asyncio.gather(*children, return_exceptions=True)


async def test_bots_of_different_apps_stay_connected_side_by_side(db_session, db_engine, platform):
    bots = [await _claimed_bot(db_session, platform, app_id) for app_id in ("cli_one", "cli_two")]
    async with _running(make_session_factory(db_engine), *bots):
        # 应用锁只挡同一个应用的第二条连接，不能让一个机器人占住全平台。
        assert platform.connected == {"cli_one", "cli_two"}


async def test_bot_connects_and_sends_with_its_own_credentials(db_session, db_engine, platform):
    bot = await _claimed_bot(db_session, platform, "cli_one")
    async with _running(make_session_factory(db_engine), bot):
        assert platform.connected == {"cli_one"}
        await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key="greeting",
            target={"chat_id": "oc_demo"},
            payload={"text": "处理好了"},
        )
        await db_session.commit()
        await until(lambda: platform.sent, "消息发出去")
        [(app_id, content)] = platform.sent
        assert app_id == "cli_one" and "处理好了" in content


async def test_lease_is_not_marked_connected_when_the_connection_fails(
    db_session, db_engine, platform
):
    bot = await _claimed_bot(db_session, platform, "cli_one")
    platform.secrets["cli_one"] = "rotated-elsewhere"
    # 退出交给 supervisor 重启；标成已连上的话，交接中的旧网关会提前断开，这段时间没人收消息。
    with pytest.raises(RuntimeError, match="app secret invalid"):
        async with asyncio.timeout(LIMIT):
            await child.run_child(bot.id, ME, 1)
    async with make_session_factory(db_engine)() as session:
        assert (await session.get(BotLease, bot.id)).connection_state == "connecting"


async def test_child_sends_the_probe_made_for_its_current_credentials(
    db_session, db_engine, platform, monkeypatch
):
    bot, _, route, _, _ = await prepared(db_session, monkeypatch)
    platform.secrets["app-a"] = "test"
    await _claim(db_session, bot)
    factory = make_session_factory(db_engine)

    async def settled() -> bool:
        async with factory() as session:
            item = await session.get(OutboxItem, route.setup["source_outbox_id"])
        return item.status not in ("pending", "sending")

    async with _running(factory, bot):
        await until(settled, "协作验证消息处理完")
        # 凭证指纹对不上就会当成过期凭证跳过，两个 AI 员工的协作永远验证不过。
        [(app_id, content)] = platform.sent
        assert app_id == "app-a" and "open-app-b" in content


async def test_app_lock_does_not_hold_a_transaction_open(db_session, db_engine, platform):
    bot = await _claimed_bot(db_session, platform, "cli_one")
    holder = text(
        "SELECT a.state, a.xact_start FROM pg_locks l JOIN pg_stat_activity a USING (pid)"
        " WHERE l.locktype = 'advisory' AND l.granted AND a.datname = current_database()"
        " AND ((l.classid::bigint << 32) | l.objid::bigint) = hashtextextended(:key, 0)"
    )
    key = {"key": child.app_lock_key("cli_one")}

    async def resting() -> bool:
        """持锁的那条连接歇着，而且不在事务里。"""
        async with db_engine.connect() as connection:
            [(state, transaction)] = (await connection.execute(holder, key)).all()
        return state == "idle" and transaction is None

    async with _running(make_session_factory(db_engine), bot):
        # 它一直连着：停在不结束的事务里，升级时的在线建索引和 VACUUM 就一直等它。
        await until(resting, "持锁连接回到事务之外")
