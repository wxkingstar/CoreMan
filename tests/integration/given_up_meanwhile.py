"""并发用例公共件：执行审批单做到某一步时，巡检正好把它按失联收尾、还没提交。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import execute, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.approval_helpers import queued
from tests.integration.first_writer import uncommitted
from tests.integration.queued_behind import commit_once_blocked


async def given_up_meanwhile(
    engine: AsyncEngine,
    act: Callable[[Any], Awaitable[str]],
    cfg: tower.Config | None,
    *,
    session_no: int,
) -> str:
    """用会话工厂跑 `act`；它开第 `session_no` 个会话之前巡检先收了尾，等它停住再提交巡检。"""
    real, opened, closed = make_session_factory(engine), 0, asyncio.Event()
    async with uncommitted(engine) as sweeping:

        @asynccontextmanager
        async def factory() -> AsyncIterator[AsyncSession]:
            nonlocal opened
            opened += 1
            if opened == session_no:
                # 执行的进程被判失联：任务记成失败，过了时限巡检替它收尾。
                [job] = await queued(sweeping, APPROVAL_EXECUTE_KIND)
                job.status = "failed"
                await sweeping.flush()
                later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
                assert await execute.recover_stuck(sweeping, later, cfg) == 1
                await sweeping.flush()
                closed.set()
            async with real() as session:
                yield session

        return str(await commit_once_blocked(engine, sweeping, act(factory), ready=closed))
