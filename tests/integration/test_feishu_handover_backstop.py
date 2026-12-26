"""飞书子进程交出租约后只留一段时间：没有人来停它，到点也要自己断开退出，不和接手方一直并存。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import leases
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot
from coreman.runtime.gateway_feishu import child
from tests.integration.test_feishu_transport import FakeAPI, seed
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings")


class LongConnection:
    """代替到飞书的长连接，只记连着没有。"""

    bot_identity = None

    def __init__(self) -> None:
        self.opened, self.connected = asyncio.Event(), False

    async def start_background(self, *, timeout: float) -> None:  # noqa: ASYNC109
        self.connected = True
        self.opened.set()

    async def disconnect(self) -> None:
        self.connected = False


class Platform(FakeAPI):
    async def aclose(self) -> None:
        pass


async def test_a_child_that_handed_over_leaves_by_itself_when_its_time_is_up(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, generation = await seed(db_session)
    row = await db_session.get(Bot, bot.id)
    assert row is not None
    credentials: dict[str, Any] = {"app_id": "cli_example", "app_secret": "synthetic"}
    row.credentials_enc = encrypt_json(Cipher(MASTER), credentials, CREDENTIALS_AAD)
    await db_session.commit()

    connection = LongConnection()
    supervisor = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)
    monkeypatch.setattr("multiprocessing.parent_process", lambda: supervisor)
    monkeypatch.setattr(child, "configure_logging", lambda **kwargs: None)
    monkeypatch.setattr(child, "FeishuClient", lambda app_id, secret: Platform())
    monkeypatch.setattr(child, "DurableChannel", lambda **kwargs: connection)
    monkeypatch.setattr(child, "IDLE_POLL_SECONDS", 0.02)
    assert child.LINGER_SECONDS == 60.0
    monkeypatch.setattr(child.linger, "__defaults__", (0.0,))  # 不真等一分钟

    running = asyncio.create_task(child.run_child(bot.id, "old", generation))
    try:
        await asyncio.wait_for(connection.opened.wait(), 15)
        assert await leases.request_handoff(db_session, "old") == 1
        taken = await leases.acquire(
            db_session, bot_id=bot.id, platform="feishu", instance_id="new"
        )
        assert taken is not None
        await db_session.commit()
        # 停止信号和 supervisor 退出都没有发生，只能靠自己到点。
        await asyncio.wait_for(running, 15)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert not connection.connected
