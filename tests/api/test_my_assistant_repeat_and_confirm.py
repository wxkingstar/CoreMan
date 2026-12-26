"""「我的助理」页上容易误点的两处：重复提交「盯消息」不影响进度；彻底清空要明确确认。"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import AssistantSettings
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL
from tests.api.test_my_assistant_guard import _seeded
from tests.integration import watch_helpers

pytestmark = pytest.mark.usefixtures("assistant_master")


async def test_opening_watch_again_keeps_collected_messages_and_the_reading_position(
    client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = watch_helpers.install(monkeypatch)
    who = await watch_helpers.assistant(db_session)
    await login_existing(client, db_session, who.owner)
    factory = make_session_factory(db_engine)
    now = utcnow()
    await watch_helpers.primed(db_session, who, now)
    prefs = await db_session.get(AssistantSettings, who.bot.id)
    assert prefs is not None
    prefs.digest_next_at = digest_at = now + timedelta(hours=1)
    await db_session.commit()
    api.chats = [{"chat_id": "oc_li", "chat_mode": "p2p"}]
    api.say("oc_li", "om_collected", now + timedelta(seconds=1))
    await watch_helpers.tick(factory, now + timedelta(seconds=5))
    # 收进来还没交给助理，又来了一条平台还没读到的；这时页面重复提交了一次「打开」。
    api.say("oc_li", "om_unread", now + timedelta(seconds=10))
    again = await client.post(f"{URL}/watch", json={"enabled": True})
    assert again.status_code == 200 and again.json()["data"] == {"watch_enabled": True}
    await watch_helpers.tick(factory, now + timedelta(minutes=2))
    rows = await watch_helpers.inbox_rows(db_session, who)
    assert [(row.message_id, row.status) for row in rows] == [
        ("om_collected", "pending"),
        ("om_unread", "pending"),
    ]
    # 已经排好的下一次摘要时间也不动。
    await db_session.refresh(prefs)
    assert prefs.digest_next_at == digest_at


@pytest.mark.parametrize("confirm", [False, "true", 1, None])
async def test_purging_needs_a_literal_true(
    client: httpx.AsyncClient, db_session: AsyncSession, confirm: object
) -> None:
    seeded = await _seeded(db_session)
    await login_existing(client, db_session, seeded.owner)
    response = await client.post(f"{URL}/purge", json={"confirm": confirm})
    assert response.status_code == 422, response.text
    await seeded.intact(db_session)
