"""「我的助理」概览：助理现在为什么跑不了、开通或停用走到了哪一步。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL, owned
from tests.integration.lifecycle_helpers import (
    FakeMessenger,
    assistant_app,
    install,
    member,
    message_event,
    pool_relay,
    tick,
)
from tests.integration.test_assistant_provisioning import Door

pytestmark = pytest.mark.usefixtures("assistant_master")


async def overview(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get(URL)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def test_the_overview_says_why_the_assistant_cannot_run(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """没绑运行时、绑的离线了、恢复在线：原因跟着变；本人自己暂停的不算「跑不了」。"""
    bot, _ = await owned(client, db_session)
    assert (await overview(client))["paused_reason"] == "runtime_missing"

    relay = await pool_relay(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    bot.relay_server_id, node.heartbeat_at = relay.id, utcnow() - timedelta(hours=1)
    await db_session.commit()
    offline = await overview(client)
    assert offline["paused_reason"] == "runtime_offline" and not offline["paused"]
    assert offline["runtime"] == {"name": node.name, "online": False}

    assert (await client.post(f"{URL}/pause", json={"paused": True})).status_code == 200
    paused = await overview(client)
    assert paused["paused"] is True and paused["paused_reason"] is None

    assert (await client.post(f"{URL}/pause", json={"paused": False})).status_code == 200
    node.heartbeat_at = utcnow()
    await db_session.commit()
    ready = await overview(client)
    assert ready["paused_reason"] is None and ready["runtime"]["online"] is True


async def test_the_overview_shows_how_far_stopping_has_gone(
    client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch)
    await owned(client, db_session)
    assert (await overview(client))["lifecycle"] is None
    assert (await client.post(f"{URL}/deprovision", json={"confirm": True})).status_code == 200
    stopping = await overview(client)
    assert stopping["lifecycle"] == {"action": "deprovision", "step": "drain"}
    # 正在停用不是「跑不了」：页面已经按状态说明，不再给一条原因。
    assert stopping["state"] == "deprovisioning" and stopping["paused_reason"] is None
    await tick(make_session_factory(db_engine), FakeMessenger())
    assert (await overview(client))["lifecycle"] == {"action": "deprovision", "step": "withdraw"}


async def test_the_empty_page_shows_that_provisioning_has_started(
    client: httpx.AsyncClient, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """还没有助理、但已经私聊过助理应用：页面能看出开通正在进行。"""
    app = await assistant_app(db_session)
    owner = await member(db_session)
    await login_existing(client, db_session, owner)
    before = await overview(client)
    assert before["exists"] is False and before["lifecycle"] is None
    await Door(make_session_factory(db_engine), app.id).accept(message_event())
    assert (await overview(client))["lifecycle"] == {"action": "provision", "step": "offered"}
