"""GitHub webhook：验签（X-Hub-Signature-256）、按 X-GitHub-Delivery 去重，存下就回，调度器处理。

没配 `GITHUB_WEBHOOK_SECRET` 时接口关闭（503），平台照旧靠轮询盯 PR。只有签名不对、报文畸形
才回非 2xx；不处理的事件、重投的同一条都回 2xx，免得 GitHub 一直重试。见 docs/github-webhook.md。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.core.db.models import GithubWebhookEvent
from coreman.core.work_tasks import github_hooks

router = APIRouter(tags=["github-webhook"])
PATH = "/api/github/webhook"
# GitHub 的上限是 25 MB；要用的事件（PR、评审、评论、推送、workflow）远小于这个。
MAX_BODY = 5 * 1024 * 1024
DELIVERY_MAX = 100


def _reply(status: int, body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, status_code=status)


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@router.post(PATH)
async def github_webhook(request: Request, session: AsyncSession = Depends(get_session)) -> Any:
    secret = request.app.state.settings.github_webhook_secret
    if secret is None or not secret.get_secret_value():
        return _reply(503, {"error": "webhook_disabled"})
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_BODY:
            return _reply(413, {"error": "body_too_large"})
    body = bytes(raw)
    given = request.headers.get("X-Hub-Signature-256", "")
    if not given or not hmac.compare_digest(
        sign(secret.get_secret_value(), body).encode(), given.encode()
    ):
        return _reply(401, {"error": "invalid_signature"})
    event = request.headers.get("X-GitHub-Event", "")
    delivery = request.headers.get("X-GitHub-Delivery", "")
    if not event or not delivery or len(delivery) > DELIVERY_MAX:
        return _reply(400, {"error": "missing_headers"})
    if event == "ping":
        return _reply(200, {"ok": True})
    if event not in github_hooks.EVENTS:
        return _reply(202, {"ignored": event})
    try:
        if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
            payload = json.loads(parse_qs(body.decode()).get("payload", [""])[0])
        else:
            payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _reply(400, {"error": "bad_body"})
    if not isinstance(payload, dict):
        return _reply(400, {"error": "bad_body"})
    trimmed = github_hooks.trim(event, payload)
    if trimmed is None:
        return _reply(202, {"ignored": event})
    await session.execute(
        insert(GithubWebhookEvent)
        .values(delivery_id=delivery, **trimmed)
        .on_conflict_do_nothing(index_elements=["delivery_id"])
    )
    await session.commit()
    return _reply(202, {"ok": True})
