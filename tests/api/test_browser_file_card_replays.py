"""个人文件授权卡点了又点：同一种提示每张卡只说一次，每张卡各自接着办、各改各的卡面。"""

from __future__ import annotations

import copy
import json
import time
from collections import Counter
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.auth.token_providers import IssuedToken
from coreman.core.db.models import BusinessSystem, InboundEvent, OutboxItem, Task
from coreman.core.feishu_personal import browser_files
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_browser_file_click_recheck import clicked
from tests.api.test_feishu_personal import URL, headers, rpc, setup, value
from tests.integration.worker_helpers import build_ctx

HINTS = browser_files.ERROR_HINTS


class Files:
    """文件服务替身：每次取文件都要先授权，直到 `allowed` 里有这一单；`problem` 是电脑端的毛病。"""

    def __init__(self) -> None:
        self.requests = 0
        self.allowed = False
        self.problem: str | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        name = request.url.path.rsplit("/", 1)[1]
        if name == "personal_file_decide":
            if self.problem:
                body = {"code": 403, "error_code": self.problem, "message": ""}
                return httpx.Response(403, json=body)
            self.allowed = True
            return self.ok({"state": "allowed", "kind": "consent"})
        if self.allowed:
            self.allowed = False
            return self.ok({"state": "completed", "files": ["private.txt"]})
        self.requests += 1
        upload = name == "browser_upload"
        return self.ok(
            {
                "state": "awaiting_confirmation" if upload else "personal_consent_required",
                "kind": "upload" if upload else "consent",
                "request_id": f"req{self.requests}",
                "job_id": f"job{self.requests}",
                "expires_at_utc": (utcnow() + timedelta(minutes=5)).isoformat(),
                "device": "demo-mac",
                "file_name": "test.csv",
                "size": 9,
                "purpose": "预览",
                "origin": "https://merchant.example",
            }
        )

    @staticmethod
    def ok(data: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture
async def turn(client: Any, app: Any, db_engine: Any, db_session: Any, monkeypatch: Any) -> Any:
    """本人私聊里的一轮，返回（文件服务，要一张授权卡，点「允许」）。"""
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
    files = Files()

    async def issue(*_args: Any, **_kwargs: Any) -> IssuedToken:
        return IssuedToken("test.payload.signature", 300, int(time.time()) + 300, "bearer")

    monkeypatch.setattr(browser_files.service, "issue_short_token", issue)
    monkeypatch.setattr(
        browser_files.mcp_client,
        "make_http",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(files)),
    )
    auth = await headers(app, task, user)

    async def ask(tool: str) -> OutboxItem:
        """AI 要用一次文件，卡片发到了私聊。"""
        asked = rpc(browser_files.TOOL, {"tool": tool, "arguments": {}})
        answer = value(await client.post(URL, headers=auth, json=asked))
        assert answer["state"] in browser_files.CHALLENGES
        cards = select(OutboxItem).where(OutboxItem.status == "pending", OutboxItem.kind == "send")
        rows = [row for row in await db_session.scalars(cards) if "card" in row.payload]
        (card,) = rows
        card.status = "sent"
        card.payload = {**card.payload, "_feishu_message_id": f"mid-{card.id}"}
        await db_session.commit()
        return card

    async def allow(card: OutboxItem) -> str:
        button = next(e for e in card.payload["card"]["body"]["elements"] if e["tag"] == "button")
        pressed = await clicked(db_session, bot, task, button["behaviors"][0]["value"])
        inbound = await db_session.get(InboundEvent, pressed.inbound_event_id)
        message = card.payload["_feishu_message_id"]
        raw = copy.deepcopy(inbound.payload)
        raw["raw"]["event"]["context"]["open_message_id"] = message
        inbound.payload = raw
        inbound.reply_context = {**inbound.reply_context, "message_id": message}
        await db_session.commit()
        ctx = build_ctx(db_engine, pressed)
        ctx.cipher = app.state.cipher
        await CardActionHandler().run(ctx)
        done = await db_session.get(Task, pressed.id, populate_existing=True)
        return str(done.result["card"])

    return files, ask, allow


async def test_the_same_hint_is_given_once_per_card(turn: Any, db_session: Any) -> None:
    files, ask, allow = turn
    first = await ask("browser_upload")
    for problem in ("device_offline", "device_offline", "owner_paused", "device_offline"):
        files.problem = problem
        assert await allow(first) == "pending"

    async def said() -> list[str]:
        rows = await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))
        return [row.payload["text"] for row in rows if "text" in row.payload]

    # 连点不刷屏；换了一种毛病要告诉他。
    assert await said() == [HINTS["device_offline"], HINTS["owner_paused"]]
    # 另一次上传又碰上电脑离线：那是另一张卡，照样要说。
    assert await allow(await ask("browser_upload")) == "pending"
    assert (await said())[2:] == [HINTS["device_offline"]]


async def test_every_allowed_card_continues_once_and_updates_itself(
    turn: Any, db_session: Any
) -> None:
    _, ask, allow = turn
    before = set(await db_session.scalars(select(Task.id)))
    messages = []
    for _ in range(2):
        card = await ask("personal_file_list")
        assert [await allow(card), await allow(card)] == ["allowed", "ignored"]
        messages.append(card.payload["_feishu_message_id"])
    resumed = await db_session.scalars(
        select(Task).where(Task.kind == "chat", Task.id.not_in(before))
    )
    assert len([task for task in resumed if browser_files.RESULT in task.payload]) == 2
    updates = list(
        await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    )
    assert Counter(row.target["message_id"] for row in updates) == Counter(messages)
    assert all("已允许" in json.dumps(row.payload, ensure_ascii=False) for row in updates)
