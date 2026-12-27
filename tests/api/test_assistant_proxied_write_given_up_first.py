"""代理写的执行撞上巡检收尾还没提交：只有一个结局，已经告诉助理没办成的不再发出去。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import proxied, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from tests.api.test_assistant_proxied_writes import (
    approvals,
    fake,  # noqa: F401 假的业务系统
    fake_tower,  # noqa: F401 假的审批系统
    issuance,
    posts,
    staged_system,
)
from tests.fakes.business_system import FakeBusinessSystem
from tests.integration.approval_helpers import FakeTower, decided, queued
from tests.integration.given_up_meanwhile import given_up_meanwhile

pytestmark = pytest.mark.usefixtures("assistant_master")


@pytest.mark.parametrize(
    ("session_no", "code", "sent"),
    [(1, "execution_not_started", 0), (3, "execution_interrupted", 1)],
    ids=["before_it_starts", "while_the_system_answers"],
)
async def test_a_proxied_write_the_sweep_closed_keeps_that_one_ending(
    client: httpx.AsyncClient,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    fake_tower: FakeTower,  # noqa: F811
    session_no: int,
    code: str,
    sent: int,
) -> None:
    *_, row = await staged_system(client, app, db_session)
    await decided(db_session, row)
    [job] = await queued(db_session, APPROVAL_EXECUTE_KIND)
    settings = app.state.settings
    cfg = tower.config(settings)
    status = await given_up_meanwhile(
        db_engine,
        lambda factory: proxied.run(
            factory, row.id, job, cfg, settings=settings, issuance=issuance(app)
        ),
        cfg,
        session_no=session_no,
    )
    assert status == "failed"
    assert len(posts(fake)) == len(fake_tower.redeemed) == sent
    [closed] = await approvals(db_session)
    assert (closed.status, closed.error_code) == ("failed", code)
    assert closed.executed_at is None and not closed.result_enc
    assert [task.payload["status"] for task in await queued(db_session, APPROVAL_RESULT_KIND)] == [
        "failed"
    ]
    assert [said[1:] for said in fake_tower.reported] == [("failed", code)]
