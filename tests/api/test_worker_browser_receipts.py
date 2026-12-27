"""在网页上（不是在飞书卡片上）批准的上传：worker 定期去问一次结果，把员工叫起来接着做。"""

from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select

from coreman.core.auth.token_providers import HTTPTokenProvider, IssuedToken
from coreman.core.bus import tasks
from coreman.core.config import get_settings, reset_settings_cache
from coreman.core.db.models import BusinessSystem, InboundEvent, InteractionState, OutboxItem
from coreman.core.feishu_personal import browser_files, browser_receipts
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import service as worker_service
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.service import WorkerService
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value


class ShortSleeps:
    """worker 模块里的 `asyncio`：循环之间的间隔缩短，其余原样。"""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    @staticmethod
    async def sleep(seconds: float) -> None:
        await asyncio.sleep(min(seconds, 0.02))


class Resumed:
    kind = "chat"

    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.started = asyncio.Event()

    async def run(self, ctx: TaskContext) -> None:
        self.payloads.append(dict(ctx.task.payload))
        async with ctx.session_factory() as session:
            await tasks.finish(session, ctx.task.id, status="succeeded")
            await session.commit()
        self.started.set()


async def _upload_waiting_for_the_owner(client, app, db_session, monkeypatch):  # type: ignore[no-untyped-def]
    """员工要上传一个文件：确认卡已发到私聊，那一轮已经结束；之后查询都答「网页上已允许」。"""
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
    # 令牌由外部身份服务签发：接口和 worker 都要用部署里配的那一份，没配就签不出来。
    provider = {
        "token_url": "https://identity.example/oauth/agent-token",
        "client_id": "coreman",
        "client_secret": "synthetic-service-secret",
    }
    monkeypatch.setenv("BUSINESS_TOKEN_PROVIDERS", json.dumps({"sso": provider}))
    reset_settings_cache()
    app.state.settings = app.state.settings.model_copy(
        update={"business_token_providers": get_settings().business_token_providers}
    )
    bot, user, task = await setup(db_session, app)
    user.email = "ana@example.org"
    db_session.add(
        BusinessSystem(
            key="files",
            name="BrowserFiles",
            environment="test",
            token_delivery="mcp",
            token_provider="sso",
            token_audience="mcp",
            mcp_url="https://example.org/mcp",
            default_for_all_bots=True,
        )
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    payload = copy.deepcopy(event.payload)
    payload["raw"]["header"]["event_type"] = "im.message.receive_v1"
    event.payload = payload
    await db_session.commit()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/file_status"):
            assert json.loads(request.content) == {"job_id": "job"}
            data = {"job_id": "job", "state": "attached", "decision": "allowed"}
        else:
            data = {
                "state": "awaiting_confirmation",
                "kind": "upload",
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                "job_id": "job",
                "device": "Mac",
                "file_name": "test.csv",
                "size": 9,
                "purpose": "预览",
                "origin": "https://merchant.example",
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    async def issue(*args: Any, **kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(HTTPTokenProvider, "issue", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *a, **kw: httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    asked = rpc(browser_files.TOOL, {"tool": "browser_upload", "arguments": {}})
    result = value(await client.post(URL, headers=await headers(app, task, user), json=asked))
    assert result["state"] == "awaiting_confirmation"
    card = (await db_session.scalars(select(OutboxItem))).one()
    card.status, card.payload = "sent", {**card.payload, "_feishu_message_id": "mid"}
    task.status = "succeeded"
    await db_session.commit()
    return task


async def test_an_upload_allowed_on_the_page_is_picked_up_even_after_a_failed_round(
    client, app, db_session, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """用户没点飞书卡、直接在网页上允许：员工被叫起来接着做，卡片换成结果。

    头一轮查询时库恰好断了：那一轮作罢，下一轮照常。
    """
    task = await _upload_waiting_for_the_owner(client, app, db_session, monkeypatch)
    real_tick, rounds = browser_receipts.tick, []

    async def first_round_fails(*args: Any) -> int:
        rounds.append(args)
        if len(rounds) == 1:
            raise sa_exc.OperationalError("SELECT 1", {}, OSError("connection reset"))
        return await real_tick(*args)

    monkeypatch.setattr(browser_receipts, "tick", first_round_fails)
    monkeypatch.setattr(worker_service, "asyncio", ShortSleeps())
    chat = Resumed()
    service = WorkerService(port=0, handlers={"chat": chat})
    runner = asyncio.create_task(service.run())
    try:
        await asyncio.wait_for(chat.started.wait(), 10)
    finally:
        service.request_stop("test")
        await asyncio.wait_for(runner, 10)
    [resumed] = chat.payloads
    assert resumed[browser_files.RESULT] and resumed["serialize_session"] is True
    state = await db_session.scalar(
        select(InteractionState).execution_options(populate_existing=True)
    )
    assert state is not None and state.status == "submitted"
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert update is not None and "文件已交给网页" in json.dumps(update.payload, ensure_ascii=False)
    assert update.target["chat_id"] == task.session_key
