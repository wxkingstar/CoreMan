"""代理写还在等业务系统回应时，单子已被当作失联收尾：迟到的结果不改结论，也不再投回一轮。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import execute, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.test_assistant_proxied_writes import (
    approvals,
    approve_and_run,
    fake,  # noqa: F401 假的业务系统
    fake_tower,  # noqa: F401 假的审批系统
    posts,
    staged_system,
)
from tests.fakes.business_system import FakeBusinessSystem
from tests.integration.approval_helpers import FakeTower, queued

pytestmark = pytest.mark.usefixtures("assistant_master")


def while_waiting(
    fake: FakeBusinessSystem,  # noqa: F811
    status: int,
    act: Callable[[], Awaitable[None]],
) -> None:
    """业务系统收到写请求后，先等 `act` 做完再按 `status` 回应。"""

    async def answer(request: httpx.Request) -> httpx.Response:
        await act()
        return httpx.Response(status, json={"code": 0, "data": json.loads(request.content)})

    fake.routes[("POST", "/api/stock/documents")] = answer


@pytest.mark.parametrize("status", [200, 500])
async def test_a_late_result_does_not_reopen_an_approval_already_closed(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
    status: int,
) -> None:
    *_, row = await staged_system(client, app, db_session)

    async def given_up() -> None:
        # 执行的进程被判失联：任务记成失败，过了时限巡检把单子按「不知道是否生效」收尾。
        async with make_session_factory(db_engine)() as other:
            [job] = await queued(other, APPROVAL_EXECUTE_KIND)
            job.status = "failed"
            await other.flush()
            later = utcnow() + execute.STUCK_AFTER + timedelta(minutes=1)
            cfg = tower.config(app.state.settings)
            assert await execute.recover_stuck(other, later, cfg) == 1
            await other.commit()

    while_waiting(fake, status, given_up)
    outcome, _ = await approve_and_run(app, db_engine, db_session, row)

    assert outcome == "failed" and len(posts(fake)) == 1
    [closed] = await approvals(db_session)
    assert (closed.status, closed.error_code) == ("failed", "execution_interrupted")
    assert closed.executed_at is None and not closed.result_enc
    # 助理只听到一个结局，审批系统上也只有一个。
    told = await queued(db_session, APPROVAL_RESULT_KIND)
    assert [task.payload["status"] for task in told] == ["failed"]
    assert [sent[1:] for sent in fake_tower.reported] == [("failed", "execution_interrupted")]
