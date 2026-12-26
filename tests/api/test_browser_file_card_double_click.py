"""个人文件授权卡连点两下：两次点击同时到，只替他授权一次、只接着办一次。"""

from __future__ import annotations

import copy
import time
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.auth.token_providers import IssuedToken
from coreman.core.db.models import (
    BusinessSystem,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.feishu_personal import browser_files
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_browser_file_click_recheck import clicked
from tests.api.test_feishu_personal import URL, headers, rpc, setup
from tests.integration.lockstep import at_once
from tests.integration.worker_helpers import build_ctx


@pytest.mark.parametrize("first", ["allow", "deny"])
async def test_two_clicks_at_the_same_moment_decide_only_once(
    client: Any, app: Any, db_engine: Any, db_session: Any, monkeypatch: Any, first: str
) -> None:
    """两次点击点的不是同一个按钮时，以先点的为准。"""
    monkeypatch.setenv("PRIVATE_MCP_FILES_V2", "true")
    monkeypatch.setenv("PRIVATE_MCP_SYSTEM_KEY", "files")
    monkeypatch.setenv("PRIVATE_MCP_TURN_KEY", "k" * 32)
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
    called: list[str] = []

    async def remote(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        called.append(name)
        data: dict[str, Any] = {"state": "completed", "files": ["private.txt"]}
        if name == "personal_file_decide":
            state = "allowed" if first == "allow" else "declined"
            data = {"state": state, "kind": "consent"}
        elif len(called) == 1:
            data = {
                "state": "personal_consent_required",
                "kind": "consent",
                "request_id": "req1",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
            }
        return httpx.Response(200, json={"code": 0, "data": data})

    async def issue(*_args: Any, **_kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(remote)),
    )
    asked = rpc(browser_files.TOOL, {"tool": "personal_file_list", "arguments": {}})
    await client.post(URL, headers=await headers(app, task, user), json=asked)
    card = (await db_session.scalars(select(OutboxItem))).one()
    card.status = "sent"
    card.payload = {**card.payload, "_feishu_message_id": "mid"}
    await db_session.commit()
    buttons = {
        press["level"].rsplit(":", 1)[1]: press
        for element in card.payload["card"]["body"]["elements"]
        if element["tag"] == "button"
        for press in [element["behaviors"][0]["value"]]
    }
    second = next(name for name in buttons if name != first)

    async def pressed(name: str) -> Any:
        click = await clicked(db_session, bot, task, buttons[name])
        ctx = build_ctx(db_engine, click)
        ctx.cipher = app.state.cipher
        return ctx

    contexts = [await pressed(first), await pressed(second)]
    await at_once(
        db_engine, select(InteractionState), *(CardActionHandler().run(ctx) for ctx in contexts)
    )

    assert called.count("personal_file_decide") == 1
    state = (await db_session.scalars(select(InteractionState))).one()
    await db_session.refresh(state)
    assert state.status == ("submitted" if first == "allow" else "cancelled")
    resumed = await db_session.scalars(
        select(Task).where(Task.kind == "chat", Task.id != task.id, Task.status == "queued")
    )
    assert len(resumed.all()) == (1 if first == "allow" else 0)
    answers = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    [answer] = answers
    assert ("已允许" if first == "allow" else "已拒绝") in str(answer.payload["card"])
