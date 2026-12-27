"""审批结果回调的入口检查：时间窗、时间戳格式、报文大小与内容。

不合格的通知拿到各自的错误码，也不能把停着等审批的任务叫起来；签名一律是对的，被拒只可能是
因为那一项检查。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import approval_callback
from coreman.api.routers.approval_callback import MAX_BODY, PATH
from coreman.api.routers.tower_callback import sign
from coreman.core.db.models import WorkTask
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_task_wakeups import _await_approval

SECRET = "approval-callback-test-secret"
NOW = 1_790_000_000
DECISION: dict[str, Any] = {"source": "access-requests", "ref": "321", "status": "approved"}


def encoded(**changes: Any) -> bytes:
    return json.dumps({**DECISION, **changes}).encode()


def padded(size: int) -> bytes:
    """一条字段都合格、总长正好 `size` 字节的通知。"""
    body = encoded(note="")
    return encoded(note="x" * (size - len(body)))


async def send(
    client: httpx.AsyncClient, body: bytes, *, stamp: str = str(NOW)
) -> tuple[int, str | None]:
    headers = {
        "X-Approval-Timestamp": stamp,
        "X-Approval-Signature": sign(SECRET, stamp, body),
    }
    r = await client.post(PATH, content=body, headers=headers)
    return r.status_code, r.json().get("error")


@pytest.fixture
async def waiting(app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> WorkTask:
    """回调已配好密钥、时钟停在 NOW，有一件任务停着等 321 号申请。"""
    app.state.settings = app.state.settings.model_copy(
        update={"approval_callback_secret": SecretStr(SECRET)}
    )
    monkeypatch.setattr(approval_callback, "time", SimpleNamespace(time=lambda: float(NOW)))
    bot, row, *_ = await _started(db_session)
    row = await _await_approval(db_session, bot, row, ref="#321")
    await db_session.commit()
    return row


async def notified(session: AsyncSession, row: WorkTask) -> bool:
    fresh = await _fresh(session, row)
    found = "notice" in fresh.waiting_on["approval"]
    await session.commit()
    return found


async def test_only_a_well_formed_recent_timestamp_is_accepted(
    client: httpx.AsyncClient, db_session: AsyncSession, waiting: WorkTask
) -> None:
    body = encoded()
    for stamp in ("", "abc", "1.5e9", "-1", f"+{NOW}", "9" * 13):
        assert await send(client, body, stamp=stamp) == (401, "invalid_signature"), stamp
    for stamp in (NOW - 301, NOW + 301):
        assert await send(client, body, stamp=str(stamp)) == (401, "stale_timestamp"), stamp
    assert not await notified(db_session, waiting)
    # 被拒的不占去重记录：同一条通知在窗口边上重发照常处理。
    assert await send(client, body, stamp=str(NOW - 300)) == (200, None)
    assert await notified(db_session, waiting)


async def test_a_decision_from_a_slightly_fast_clock_is_accepted(
    client: httpx.AsyncClient, db_session: AsyncSession, waiting: WorkTask
) -> None:
    assert await send(client, encoded(), stamp=str(NOW + 300)) == (200, None)
    assert await notified(db_session, waiting)


async def test_malformed_or_oversized_bodies_wake_nothing(
    client: httpx.AsyncClient, db_session: AsyncSession, waiting: WorkTask
) -> None:
    assert await send(client, padded(MAX_BODY + 1)) == (413, "body_too_large")
    for body in (
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'"approved"',
        encoded(source="s" * 65),
        encoded(ref="9" * 65),
        encoded(requester="r" * 257),
        encoded(ref=True),
        encoded(ref=["321"]),
        encoded(ref=" ", requester=""),
    ):
        assert await send(client, body) == (400, "bad_body"), body[:80]
    assert not await notified(db_session, waiting)
    # 正好到上限的照收。
    assert await send(client, padded(MAX_BODY)) == (200, None)
    assert await notified(db_session, waiting)
    longest = encoded(source="s" * 64, ref="9" * 64, requester="r" * 256)
    assert await send(client, longest) == (200, None)
