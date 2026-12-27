"""企微收消息时数据库断开：企微不会因为没入库而重推，网关得自己留住消息，等库恢复按序入库。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.config import reset_settings_cache
from coreman.core.db import outage
from coreman.core.db.models import InboundEvent, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.gateway_wecom import runner as runner_module
from coreman.runtime.gateway_wecom.service import GatewayWecomService
from tests.fakes.db_proxy import DatabaseProxy, database_proxy
from tests.fakes.fake_wecom_ws import FakeWeComWs
from tests.integration.test_gateway_wecom import _bot, _start, _wait


@pytest.fixture
async def proxy(
    migrated_database: str, runtime_settings: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[DatabaseProxy]:
    """网关经代理连库；用例自己的会话直连，断开期间照样能看库。"""
    async with database_proxy(migrated_database) as proxy:
        monkeypatch.setenv("DATABASE_URL", proxy.url)
        monkeypatch.setattr(outage, "_FIRST_DELAY", 0.05)
        monkeypatch.setattr(outage, "_MAX_DELAY", 0.2)
        reset_settings_cache()
        yield proxy


@asynccontextmanager
async def _gateway() -> AsyncIterator[tuple[FakeWeComWs, GatewayWecomService, asyncio.Task[None]]]:
    fake = FakeWeComWs(accepted={"bot1": "sec"})
    service, running = await _start(await fake.start())
    try:
        await _wait(lambda: "bot1" in fake.connections and bool(service.runners))
        yield fake, service, running
    finally:
        service.request_stop("test")
        await asyncio.wait_for(running, 15)
        await fake.stop()


async def _two_more_heartbeats(fake: FakeWeComWs) -> None:
    """再收到两次心跳：连接还活着，此前推过去的消息网关也早就处理过一遍。"""

    def pings() -> int:
        return sum(f.get("cmd") == "ping" for f in fake.frames)

    before = pings()
    await _wait(lambda: pings() >= before + 2)


async def _texts(engine: AsyncEngine) -> list[str]:
    """已建的对话任务里的消息正文，按处理先后。"""
    async with make_session_factory(engine)() as s:
        rows = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
        return [t.payload["message"]["parts"][0]["text"] for t in rows if t.kind == "chat"]


async def _event_ids(engine: AsyncEngine) -> list[str]:
    async with make_session_factory(engine)() as s:
        rows = await s.scalars(select(InboundEvent.platform_msg_id).order_by(InboundEvent.id))
        return list(rows)


async def test_messages_sent_while_the_database_is_down_arrive_once_and_in_order(
    db_engine: AsyncEngine, db_session: AsyncSession, proxy: DatabaseProxy
) -> None:
    await _bot(db_session)
    async with _gateway() as (fake, _, _):
        await proxy.cut()
        await fake.send_message("bot1", text="第一条", msgid="m1")
        await fake.send_message("bot1", text="第二条", msgid="m2")
        await fake.send_message("bot1", text="第一条", msgid="m1")  # 平台重复回调
        await _two_more_heartbeats(fake)
        await proxy.restore()
        await fake.send_message("bot1", text="第三条", msgid="m3")

        async def all_in() -> bool:
            return "m3" in await _event_ids(db_engine)

        await _wait(all_in)
        assert fake.subscribe_attempts == 1  # 等库期间没有断线重连
    assert await _event_ids(db_engine) == ["m1", "m2", "m3"]
    assert await _texts(db_engine) == ["第一条", "第二条", "第三条"]


async def test_a_commit_that_landed_before_the_disconnect_is_not_stored_twice(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    proxy: DatabaseProxy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交已经生效、回包前连接断了：重做一遍也只有一条。"""
    await _bot(db_session)
    real = runner_module.enqueue_inbound
    calls: list[str] = []

    async def drops_after_commit(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        result = await real(session, *args, **kwargs)
        calls.append(args[1].message_id)
        if len(calls) == 1:
            await session.commit()
            raise sa_exc.DisconnectionError("connection lost")
        return result

    monkeypatch.setattr(runner_module, "enqueue_inbound", drops_after_commit)
    async with _gateway() as (fake, _, _):
        await fake.send_message("bot1", text="你好", msgid="m1")
        await _wait(lambda: len(calls) == 2)
    assert calls == ["m1", "m1"]
    assert await _texts(db_engine) == ["你好"]


async def test_a_message_that_outlasts_the_wait_is_answered_with_a_request_to_resend(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    proxy: DatabaseProxy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过等待上限：直接回复那条消息请对方重发，点卡片的也有回音；恢复后新消息照常。"""
    monkeypatch.setattr(outage, "WAIT_SECONDS", 0.3)
    await _bot(db_session)
    lost = msg("inbound_lost")
    async with _gateway() as (fake, _, _):
        await proxy.cut()
        req = await fake.send_message("bot1", text="没收下的", msgid="m1", chat_type="group")
        await fake.send_card_event("bot1", task_id="choice-1", msgid="c1")
        await _wait(lambda: fake.stream_contents(req) == [(lost, True)])
        await _wait(lambda: bool(fake.sent_messages()))
        assert fake.sent_messages() == [
            {"chatid": "zs", "msgtype": "markdown", "markdown": {"content": lost}}
        ]
        await proxy.restore()
        await fake.send_message("bot1", text="重发的", msgid="m2")

        async def resent() -> bool:
            return bool(await _event_ids(db_engine))

        await _wait(resent)
    assert await _event_ids(db_engine) == ["m2"]
    assert await _texts(db_engine) == ["重发的"]


async def test_stopping_the_gateway_waits_for_messages_still_held_back(
    db_engine: AsyncEngine, db_session: AsyncSession, proxy: DatabaseProxy
) -> None:
    """库断开期间停网关：手里的消息先入库再退出。"""
    await _bot(db_session)
    async with _gateway() as (fake, service, running):
        await proxy.cut()
        await fake.send_message("bot1", text="停机前的", msgid="m1")
        await _two_more_heartbeats(fake)
        service.request_stop("test")
        await _wait(lambda: "bot1" not in fake.connections)
        assert not running.done()
        await proxy.restore()
        await asyncio.wait_for(asyncio.shield(running), 15)
    assert await _texts(db_engine) == ["停机前的"]
