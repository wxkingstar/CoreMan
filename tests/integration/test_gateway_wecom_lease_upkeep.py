"""租约扫描的两件兜底：凭证坏了的机器人不空转；漏掉的配置变更由扫描补上。"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus.notify import notify
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotLease
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from coreman.runtime.gateway_wecom.ws_client import WsConfig
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _bot, _start, _wait
from tests.integration.worker_helpers import MASTER


def _sealed(**creds: str) -> str:
    return Cipher(MASTER).encrypt(json.dumps(creds), CREDENTIALS_AAD)


@contextlib.asynccontextmanager
async def _connected(bot: Bot, fake: FakeWeComWs) -> AsyncIterator[GatewayWecomService]:
    service, running = await _start(await fake.start())
    try:
        await _wait(lambda: bot.id in service.runners and _subscribed(service, bot))
        yield service
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()


def _subscribed(service: GatewayWecomService, bot: Bot) -> bool:
    return service.runners[bot.id].ws.state == "subscribed"


@pytest.mark.parametrize(
    "credentials", ["unreadable", _sealed(bot_id="bot1")], ids=["unreadable", "incomplete"]
)
async def test_an_unusable_bot_is_retried_at_the_scan_interval(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings, credentials: str
) -> None:  # type: ignore[no-untyped-def]
    """认领、交还自己发的通知不能把自己叫醒；凭证改好之后照常在下一次扫描里连上。"""
    bot = await _bot(db_session)
    bot.credentials_enc = credentials
    await db_session.commit()
    service = GatewayWecomService(
        port=0, lease_interval=30, ws_config=WsConfig(url="ws://127.0.0.1:1")
    )
    rounds = 0
    real_round = service._lease_round

    async def counted() -> None:
        nonlocal rounds
        await real_round()
        rounds += 1

    service._lease_round = counted  # type: ignore[method-assign]
    running = asyncio.create_task(service.run())
    try:
        await _wait(lambda: rounds >= 1)
        for expected in range(2, 6):  # 再被别人的通知叫醒几次，也不重新认领
            async with make_session_factory(db_engine)() as s:
                await notify(s, "lease_changed", {})
                await s.commit()
            await _wait(lambda n=expected: rounds >= n)  # type: ignore[misc]
        async with make_session_factory(db_engine)() as s:
            lease = await s.get(BotLease, bot.id)
            assert lease is not None and lease.generation == 1 and lease.holder_instance is None
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)


async def test_a_bot_comes_online_once_its_credentials_are_fixed(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    bot.credentials_enc = "unreadable"
    await db_session.commit()
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service, running = await _start(await fake.start())
    try:

        async def tried() -> bool:
            async with make_session_factory(db_engine)() as s:
                lease = await s.get(BotLease, bot.id)
                return lease is not None and lease.generation >= 1

        await _wait(tried)
        await _save(db_engine, bot, credentials_enc=_sealed(bot_id="bot1", secret="sec"))
        await _wait(lambda: "bot1" in fake.connections)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()


async def _save(engine: AsyncEngine, bot: Bot, **values: Any) -> None:
    """只改库、不发 `config_changed`：等同通知在监听重连的窗口里丢了。"""
    async with make_session_factory(engine)() as s:
        await s.execute(update(Bot).where(Bot.id == bot.id).values(**values))
        await s.commit()


async def test_a_new_secret_is_picked_up_when_the_notification_is_missed(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as service:
        attempts = fake.subscribe_attempts
        fake.accepted["bot1"] = "sec-new"
        await _save(db_engine, bot, credentials_enc=_sealed(bot_id="bot1", secret="sec-new"))
        await _wait(
            lambda: service.runners[bot.id].bot.secret == "sec-new" and _subscribed(service, bot)
        )
        assert fake.subscribe_attempts == attempts + 1  # 只换一次连接


async def test_a_failed_apply_is_made_up_for_by_the_next_scan(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    """收到通知但应用时读库失败：不能就此停在旧密钥上。"""
    bot = await _bot(db_session)
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as service:
        real, calls = service._apply_bot_change, []

        async def fail_once(bot_id: Any) -> None:
            calls.append(bot_id)
            if len(calls) == 1:
                raise OSError("db blip")
            await real(bot_id)

        monkeypatch.setattr(service, "_apply_bot_change", fail_once)
        fake.accepted["bot1"] = "sec-new"
        async with make_session_factory(db_engine)() as s:
            sealed = _sealed(bot_id="bot1", secret="sec-new")
            await s.execute(update(Bot).where(Bot.id == bot.id).values(credentials_enc=sealed))
            await notify(s, "config_changed", {"table": "bots", "id": str(bot.id)})
            await s.commit()
        await _wait(lambda: service.runners[bot.id].bot.secret == "sec-new")
        assert len(calls) >= 2


async def test_a_new_welcome_message_is_picked_up_without_reconnecting(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    bot = await _bot(db_session, welcome="旧欢迎语")
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    async with _connected(bot, fake) as service:
        connection = service.runners[bot.id].ws
        await _save(db_engine, bot, welcome_message="新欢迎语")
        await _wait(lambda: service.runners[bot.id].bot.welcome_message == "新欢迎语")
        assert service.runners[bot.id].ws is connection
