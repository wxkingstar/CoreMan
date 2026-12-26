"""并发用例公共件：前一位拿着锁还没提交，后一位来了要等它提交之后再往下做。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from tests.integration.lockstep import TIMEOUT, waiting_on_locks


async def commit_once_blocked(
    db_engine: AsyncEngine,
    ahead: AsyncSession,
    call: Awaitable[Any],
    *,
    ready: asyncio.Event | None = None,
) -> Any:
    """跑 `call`，等它停在数据库的锁上再提交 `ahead`，返回（或抛出）它的结果。

    `ready`：`ahead` 是在 `call` 做到一半时才去拿锁的，等拿到了再看。
    """
    running = asyncio.ensure_future(call)
    try:
        async with asyncio.timeout(TIMEOUT):
            if ready is not None:
                held = asyncio.ensure_future(ready.wait())
                await asyncio.wait({running, held}, return_when=asyncio.FIRST_COMPLETED)
                held.cancel()
                assert ready.is_set(), f"没做到该撞上的那一步就结束了：{running}"
            await waiting_on_locks(db_engine, [running])
            await ahead.commit()
            return await running
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
