"""企微网关不靠重启进程就能恢复或跟上变化：被踢熔断、换密钥、改欢迎语、数据库抖动。"""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.events import notify_bot_changed
from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import instances, leases, outbox, streams
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotLease, ProcessInstance, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_common import lease_loop
from coreman.runtime.gateway_wecom import service as gateway
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import FAST_WS, _bot, _seed_stream, _wait
from tests.integration.test_gateway_wecom_delivery import _add_sends, _outbox_rows
from tests.integration.worker_helpers import MASTER


@contextlib.asynccontextmanager
async def _gateway(fake: FakeWeComWs) -> AsyncIterator[GatewayWecomService]:
    """完整的网关进程；同一机器人被踢两次就熔断。"""
    ws_config = WsConfig(url=await fake.start(), kick_limit=2, **FAST_WS)
    service = GatewayWecomService(
        port=0,
        lease_interval=0.2,
        heartbeat_seconds=0.2,
        poll_interval=0.2,
        ws_config=ws_config,
        stop_grace_seconds=10,
    )
    running = asyncio.create_task(service.run())
    try:
        await _wait(lambda: service.ready)
        yield service
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()


async def _lease(db_engine: AsyncEngine, bot: Bot) -> BotLease:
    async with make_session_factory(db_engine)() as s:
        lease = await s.get(BotLease, bot.id)
        assert lease is not None
        return lease


async def _change_bot(db_engine: AsyncEngine, bot: Bot, **values: Any) -> None:
    """后台保存机器人资料：改库与通知同一个事务。"""
    async with make_session_factory(db_engine)() as s:
        await s.execute(update(Bot).where(Bot.id == bot.id).values(**values))
        await notify_bot_changed(s, bot.id)
        await s.commit()


def _until(check: Callable[[], Awaitable[Any]]) -> Awaitable[None]:
    async def met() -> bool:
        return bool(await check())

    return _wait(met)


def _welcomed(fake: FakeWeComWs, text: str) -> Callable[[], Awaitable[bool]]:
    """用户再进一次会话，看收到的是不是这句欢迎语。"""

    async def check() -> bool:
        await fake.send_event("bot1", "enter_chat")
        return any(
            f["cmd"] == "aibot_respond_welcome_msg" and f["body"]["text"]["content"] == text
            for f in fake.frames
        )

    return check


async def test_a_bot_kicked_too_often_is_handed_back_and_retried_after_a_cooldown(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    """别处反复抢连：交回租约（别的实例能接）、冷却期内不去抢，过后自己再连上。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _gateway(fake) as service:
        await _wait(lambda: "bot1" in fake.connections)
        await fake.kick("bot1")
        await _wait(lambda: "bot1" in fake.connections)
        await fake.kick("bot1")

        async def handed_back() -> bool:
            return (await _lease(db_engine, bot)).holder_instance is None

        await _until(handed_back)
        for _ in range(3):
            await service._lease_round()
        lease = await _lease(db_engine, bot)
        assert lease.holder_instance is None and lease.connection_state == "kicked"
        assert fake.subscribe_attempts == 2 and "bot1" not in fake.connections
        async with make_session_factory(db_engine)() as s:
            assert await leases.acquirable(s, "wecom") == [bot.id]

        later = SimpleNamespace(
            monotonic=lambda: time.monotonic() + gateway.KICK_COOLDOWN_SECONDS + 1
        )
        monkeypatch.setattr(lease_loop, "time", later)

        async def back_online() -> bool:
            now = await _lease(db_engine, bot)
            return now.generation == lease.generation + 1 and now.connection_state == "subscribed"

        await _until(back_online)
        # 恢复之后就稳稳连着：熔断的记录已经清掉，后面的扫描不会又把它交出去。
        for _ in range(3):
            await service._lease_round()
        settled = await _lease(db_engine, bot)
        assert settled.holder_instance == service.instance_id
        assert settled.generation == lease.generation + 1 and "bot1" in fake.connections


async def test_a_new_secret_takes_effect_without_a_restart(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    """旧密钥已经失效：断开旧连接、用新密钥重新订阅，之后收发都正常。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})

    def subscribed_with() -> list[str]:
        return [f["body"]["secret"] for f in fake.frames if f["cmd"] == "aibot_subscribe"]

    async with _gateway(fake) as service:
        await _wait(lambda: "bot1" in fake.connections and bool(service.runners))
        old_client, old_ws = service.runners[bot.id].ws, fake.connections["bot1"]
        fake.accepted["bot1"] = "sec-new"
        await _change_bot(
            db_engine,
            bot,
            credentials_enc=Cipher(MASTER).encrypt(
                json.dumps({"bot_id": "bot1", "secret": "sec-new"}), CREDENTIALS_AAD
            ),
        )
        await _wait(lambda: fake.connections.get("bot1") not in (None, old_ws))
        await fake.send_message("bot1", text="你好")

        async def received() -> bool:
            async with make_session_factory(db_engine)() as s:
                return (await s.execute(select(Task.id))).first() is not None

        await _until(received)
        await _add_sends(db_engine, bot.id, [("51:send:0", {"markdown": "收到"})])
        await _wait(lambda: len(fake.sent_messages()) == 1)
        assert subscribed_with() == ["sec", "sec-new"]
        # 旧连接是自己先断的，不是被新连接踢下来的（那样会算进踢线熔断）。
        assert old_client.kick_times == [] and old_client.state == "disconnected"


async def test_a_new_welcome_message_takes_effect_on_the_same_connection(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session, welcome="旧欢迎语")
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _gateway(fake):
        await _wait(lambda: "bot1" in fake.connections)
        await _until(_welcomed(fake, "旧欢迎语"))
        await _change_bot(db_engine, bot, welcome_message="新欢迎语")
        await _until(_welcomed(fake, "新欢迎语"))
        assert fake.subscribe_attempts == 1


def _fail_once(monkeypatch: pytest.MonkeyPatch, failed: set[str], owner: Any, name: str) -> None:
    """第一次调用时数据库不可用，之后恢复。"""
    real = getattr(owner, name)

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        if name not in failed:
            failed.add(name)
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(owner, name, flaky)


async def test_every_background_loop_survives_a_database_blip(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    """推送、出站、认领、心跳、配置各撞上一次数据库不可用：都接着干活，不用等人来重启。"""
    bot = await _bot(db_session, welcome="旧欢迎语")
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    failed: set[str] = set()
    for owner, name in (
        (leases, "ensure_rows"),
        (instances, "heartbeat"),
        (streams, "bots_with_pending"),
        (outbox, "bots_with_due"),
    ):
        _fail_once(monkeypatch, failed, owner, name)
    async with _gateway(fake) as service:
        await _wait(lambda: len(failed) == 4 and "bot1" in fake.connections)
        _fail_once(monkeypatch, failed, gateway, "load_bot_info")
        await _change_bot(db_engine, bot, welcome_message="没赶上的一次")
        await _wait(lambda: "load_bot_info" in failed)

        # 配置：下一次保存照常生效。
        await _change_bot(db_engine, bot, welcome_message="新欢迎语")
        await _until(_welcomed(fake, "新欢迎语"))
        # 推送与出站。
        service.runners[bot.id].outbox.min_chat_interval = 0.0
        req = await fake.send_message("bot1", text="你好")
        task_id = await _seed_stream(db_engine, bot.id, service, req)
        async with make_session_factory(db_engine)() as s:
            await streams.complete(s, task_id, final_text="完成")
            await s.commit()
        await _wait(lambda: ("完成", True) in fake.stream_contents(req))
        await _add_sends(db_engine, bot.id, [("51:send:0", {"markdown": "通知"})])

        async def sent() -> bool:
            return (await _outbox_rows(db_engine))["51:send:0"].status == "sent"

        await _until(sent)
        # 租约与实例的心跳：停了的话别的实例会来抢，运维页面也会显示它没了。
        stale = datetime.now(UTC) - timedelta(seconds=20)
        async with make_session_factory(db_engine)() as s:
            await s.execute(update(BotLease).values(heartbeat_at=stale))
            await s.execute(update(ProcessInstance).values(heartbeat_at=stale))
            await s.commit()

        async def beating() -> bool:
            async with make_session_factory(db_engine)() as s:
                beats = [
                    await s.scalar(select(BotLease.heartbeat_at)),
                    await s.scalar(select(ProcessInstance.heartbeat_at)),
                ]
            return all(beat > stale for beat in beats)

        await _until(beating)
        async with httpx.AsyncClient(trust_env=False) as client:
            health = await client.get(f"http://127.0.0.1:{service.bound_port}/health")
        assert health.status_code == 200 and "background_exited" not in health.json()


async def test_a_database_blip_while_draining_still_hands_the_bot_over(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    """排空读不出流也要断开连接、交还租约，不然新实例要等租约过期才接得上。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _gateway(fake) as service:
        await _wait(lambda: "bot1" in fake.connections and bool(service.runners))
        service.draining = True  # 整实例要走：交还之后自己不再认领
        failed: set[str] = set()
        _fail_once(monkeypatch, failed, streams, "active_for_bot")
        await service.drain_bot(bot.id)
        assert failed == {"active_for_bot"}
        await _wait(lambda: "bot1" not in fake.connections)
        lease = await _lease(db_engine, bot)
        assert lease.holder_instance is None and lease.released_at is not None
