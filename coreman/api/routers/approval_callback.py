"""审批结果回调：外部审批系统在一张申请有结果时调用，等这张申请的任务立刻复查。

AI 员工替人在外部系统提了申请（开权限、发布门禁、变更单），用 `wait_for_approval` 登记后
停下等。审批系统在平台外面，不通知的话平台只能定时叫员工去查；接上这个回调后，有结果时
当场把那件事的复查提前到现在（调度器 5 秒看一次）。回调只是提醒：批没批由员工复查那一轮实时
确认，所以伪造的回调最多让员工多查一次。

签名与 Tower 回调同一套：`X-Approval-Signature` = HMAC-SHA256(密钥, 时间戳 + "\\n" + 报文)，
时间戳在 `X-Approval-Timestamp`（秒，±5 分钟）。只有验签失败与报文畸形返回非 2xx。
"""

from __future__ import annotations

import hmac
import json
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.routers.tower_callback import sign
from coreman.core.db.models import AuthNonce
from coreman.core.logging import get_logger
from coreman.core.work_tasks import wakeups

router = APIRouter(tags=["approval-callback"])
log = get_logger(__name__)
PATH = "/api/integrations/approvals/callback"
MAX_BODY = 16_384
WINDOW_SECONDS = 300
NONCE_KIND = "approval_callback"
SOURCE_MAX = 64
REQUESTER_MAX = 256


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


def _field(data: dict[str, Any], key: str, limit: int) -> str | None:
    """字符串字段（编号也认数字）；不合规返回 None。"""
    value = data.get(key, "")
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or len(value) > limit:
        return None
    return value.strip()


@router.post(PATH)
async def approval_callback(request: Request, session: AsyncSession = Depends(get_session)) -> Any:
    secret = request.app.state.settings.approval_callback_secret
    if secret is None or not secret.get_secret_value():
        return _error(503, "callback_disabled")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_BODY:
            return _error(413, "body_too_large")
    body = bytes(raw)
    ts = request.headers.get("X-Approval-Timestamp", "")
    if not (ts.isascii() and ts.isdecimal() and len(ts) <= 12):
        return _error(401, "invalid_signature")
    if abs(time.time() - int(ts)) > WINDOW_SECONDS:
        return _error(401, "stale_timestamp")
    given = request.headers.get("X-Approval-Signature", "")
    expected = sign(secret.get_secret_value(), ts, body)
    if not hmac.compare_digest(expected.encode(), given.encode()):
        return _error(401, "invalid_signature")
    try:
        data = json.loads(body)
    except ValueError:
        return _error(400, "bad_body")
    if not isinstance(data, dict):
        return _error(400, "bad_body")
    source = _field(data, "source", SOURCE_MAX)
    ref = _field(data, "ref", wakeups.REF_MAX)
    requester = _field(data, "requester", REQUESTER_MAX)
    status = data.get("status")
    if source is None or ref is None or requester is None or not (ref or requester):
        log.warning("approval_callback_malformed")
        return _error(400, "bad_body")
    if status not in wakeups.APPROVAL_DECISIONS:
        # 还在审批中或以后新增的状态：签名可信但无事可做。
        return {"ignored": True}
    fresh = await session.scalar(
        insert(AuthNonce)
        .values(kind=NONCE_KIND, value=f"{source}:{ref}:{requester}:{status}"[:512])
        .on_conflict_do_nothing(index_elements=[AuthNonce.kind, AuthNonce.value])
        .returning(AuthNonce.value)
    )
    if not fresh:
        return {"duplicate": True}
    woke = await wakeups.decided(
        session, ref=ref, requester=requester, status=status, now=datetime.now(UTC)
    )
    await session.commit()
    log.info("approval_callback", source=source, status=status, woke=woke)
    return {"ok": True, "woke": woke}
