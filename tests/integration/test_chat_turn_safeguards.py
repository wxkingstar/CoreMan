"""员工回答时的兜底：运行时一直没有动静最多等两分钟，不会等到整轮的总时限（可达数小时）。"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import seed_bot


class TimedRelay(FakeRelay):
    """照常应答，另外记下调用方肯等多久没有动静。"""

    def __init__(self) -> None:
        super().__init__("normal")
        self.silence_limits: list[Any] = []

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.silence_limits.append(request.extensions["timeout"]["read"])
        return await super()._handle(request)


async def test_a_turn_waits_two_minutes_of_silence_at_most(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """到点怎样收场由反向通道的用例看，这里看真实对话带过去的时限。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    relay = TimedRelay()
    await run(db_engine, task, relay)
    assert (await stream_of(db_session, task.id)).is_complete
    assert relay.silence_limits == [120.0]
