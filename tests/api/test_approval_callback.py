"""审批结果回调：验签、去重、按申请编号或申请人认出等审批的任务并立刻复查。"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from coreman.api.routers.approval_callback import PATH
from coreman.api.routers.tower_callback import sign
from coreman.core.work_tasks import wakeups
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _await_approval

SECRET = "approval-callback-test-secret"


@pytest.fixture
def secured(app: Any) -> None:
    app.state.settings = app.state.settings.model_copy(
        update={"approval_callback_secret": SecretStr(SECRET)}
    )


async def post(client: httpx.AsyncClient, secret: str = SECRET, **body: Any) -> httpx.Response:
    raw = json.dumps({"source": "access-requests", **body}).encode()
    ts = str(int(time.time()))
    return await client.post(
        PATH,
        content=raw,
        headers={"X-Approval-Timestamp": ts, "X-Approval-Signature": sign(secret, ts, raw)},
    )


async def test_closed_without_a_secret_and_rejects_bad_signatures(client, app):
    assert (await post(client, ref="321", status="approved")).status_code == 503
    app.state.settings = app.state.settings.model_copy(
        update={"approval_callback_secret": SecretStr(SECRET)}
    )
    assert (await post(client, secret="wrong", ref="321", status="approved")).status_code == 401
    assert (await post(client, status="approved")).status_code == 400
    assert (await post(client, ref="321", status="pending")).json() == {"ignored": True}


async def test_decision_wakes_the_task_waiting_on_that_request(client, secured, db_session):
    bot, row, _, _, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row, ref="#321")
    now = datetime.now(UTC)
    assert await wakeups.tick(db_session, now) == 0
    # 巡检锁着在等审批的行：先提交，回调那边才拿得到。
    await db_session.commit()

    first = await post(client, ref=321, status="approved", requester="nobody")
    assert first.json() == {"ok": True, "woke": 1}
    assert (await post(client, ref=321, status="approved", requester="nobody")).json() == {
        "duplicate": True
    }
    await _fresh(db_session, row)
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "approval"
    assert "编号 321" in queued.payload["work_note"] and "已批准" in queued.payload["work_note"]
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "queue"


async def test_decision_on_another_request_leaves_a_task_waiting_on_its_own(
    client, secured, db_session
):
    bot, row, _, alice, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row, ref="#356")
    alice.login_name = "alice-login"
    await db_session.commit()
    # 同一个代表人名下的另一张申请批了：这件登记的是 356，不叫。
    other = await post(client, ref="363", status="approved", requester="alice-login")
    assert other.json() == {"ok": True, "woke": 0}
    row = await _fresh(db_session, row)
    assert "notice" not in row.waiting_on["approval"]
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 0


async def test_decision_falls_back_to_the_requester_then_to_everything_waiting(
    client, secured, db_session
):
    bot, row, _, alice, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row)
    alice.login_name = "alice-login"
    await db_session.commit()
    # 编号对不上、申请人是这件事的代表人。
    hit = await post(client, ref="999", status="rejected", requester="Alice-Login")
    assert hit.json() == {"ok": True, "woke": 1}
    row = await _fresh(db_session, row)
    assert row.waiting_on["approval"]["notice"] == {
        "ref": "999",
        "status": "rejected",
        "matched": True,
    }
    # 都对不上：在等审批的都复查一次，说明里不说成是它的。
    miss = await post(client, ref="1000", status="approved", requester="stranger")
    assert miss.json() == {"ok": True, "woke": 1}
    row = await _fresh(db_session, row)
    assert row.waiting_on["approval"]["notice"]["matched"] is False
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert "可能是你在等的那张" in queued.payload["work_note"]
