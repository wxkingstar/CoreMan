"""开通到一半（等飞书授权时）本人在页面上点停用或彻底清空：开通就此取消，已经建的都收干净。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import deprovisioning
from coreman.core.db.models import (
    AssistantKey,
    AssistantLifecycle,
    Bot,
    FeishuPersonalGrant,
)
from coreman.core.db.session import make_session_factory
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL
from tests.integration.lifecycle_helpers import (
    OWNER_PID,
    click_event,
    flow_of,
    message_event,
    tick,
)
from tests.integration.test_assistant_provisioning import install, offered, poll_now

pytestmark = pytest.mark.usefixtures("assistant_master")


@pytest.mark.parametrize("action", ["deprovision", "purge"])
async def test_stopping_while_the_grant_is_awaited_cancels_the_opening(
    client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    node, auth = install(monkeypatch)
    _, owner, door, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    opening = await flow_of(db_session, owner.id)
    assert opening is not None
    click = click_event(messenger.token(), str(opening.offer_message_id))
    assert await door.accept(click) == "provision_started"
    for _ in range(3):  # 建记录 → 建目录 → 发起授权
        await tick(factory, messenger)
    opening = await flow_of(db_session, owner.id)
    assert opening is not None and opening.step == "await_grant" and opening.bot_id is not None
    opening_id, bot_id, owner_id = opening.id, opening.bot_id, owner.id

    await login_existing(client, db_session, owner)
    # 连点两次：第二次是同一条停用流程。
    for _ in range(2):
        response = await client.post(f"{URL}/{action}", json={"confirm": True})
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"state": "deprovisioning"}
        # 点一次就记下要不要清空，不靠第二次点击补上。
        db_session.expunge_all()
        requested = await flow_of(db_session, owner_id)
        assert requested is not None and requested.id != opening_id
        assert requested.purge == (action == "purge")
    db_session.expunge_all()
    flows = {
        row.id: row
        for row in await db_session.scalars(
            select(AssistantLifecycle).where(AssistantLifecycle.owner_id == owner_id)
        )
    }
    cancelled = flows.pop(opening_id)
    assert (cancelled.outcome, cancelled.error_code) == ("cancelled", "deprovision_requested")
    assert cancelled.finished_at is not None and cancelled.next_attempt_at is None
    [stopping] = flows.values()
    assert (stopping.action, stopping.bot_id, stopping.trigger) == ("deprovision", bot_id, "owner")

    # 之后才点的授权不会把它救活。
    auth.approve()
    await poll_now(db_session)
    for _ in range(6):
        await tick(factory, messenger, later=15)
    db_session.expunge_all()
    stopped = await db_session.get(AssistantLifecycle, stopping.id)
    assert stopped is not None and stopped.outcome == "done"
    key = await db_session.get(AssistantKey, owner_id)
    assert key is not None and key.dek_enc is None and key.destroyed_at is not None
    assert node.ops() == ["workspace-init", "workspace-remove"]
    bot = await db_session.get(Bot, bot_id)
    if action == "purge":
        assert bot is None
        assert messenger.texts[-1] == (OWNER_PID, deprovisioning.PURGED_TEXT)
    else:
        assert bot is not None and bot.assistant_state == "deprovisioned" and not bot.enabled
        grant = await db_session.get(FeishuPersonalGrant, (bot_id, owner_id))
        assert grant is not None and (grant.status, grant.token_enc) == ("revoked", None)
        assert messenger.texts[-1] == (OWNER_PID, deprovisioning.DONE_TEXT["owner"])

    # 想再用：再发一条消息，又收到一张开通卡片。
    await door.accept(message_event())
    await tick(factory, messenger)
    again = await flow_of(db_session, owner_id)
    assert again is not None and (again.action, again.step) == ("provision", "offered")
    assert again.offer_message_id is not None
