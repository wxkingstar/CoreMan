"""重新生成口吻页读飞书的那几秒里出了岔子：被限频、助理停用、数据库断开，都说清楚并能重来。

飞书替身接在 HTTP 出口；岔子由 `midway` 在读会话历史的那一刻造出来。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import voice
from coreman.core.assistants.kinds import COLD_START_KIND
from coreman.core.db.models import AssistantSettings, Bot
from coreman.core.feishu_personal import ratelimit
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL, code
from tests.integration.shift_helpers import tasks_of
from tests.integration.watch_helpers import (
    APP_ID,
    FakeFeishuApi,
    Hit,
    Watched,
    assistant,
    install,
)

pytestmark = pytest.mark.usefixtures("assistant_master")
VOICE = f"{URL}/voice/regenerate"
HISTORY = "/im/v1/messages"


async def owner(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    said: int = voice.MIN_MESSAGES,
) -> tuple[Watched, FakeFeishuApi]:
    """登录着的所有者，最近在一个群里发过 `said` 条消息。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    await login_existing(client, db_session, who.owner)
    api.chats = [{"chat_id": "oc_team", "name": "报价群", "chat_mode": "group"}]
    for n in range(said):
        at = utcnow() - timedelta(minutes=n + 1)
        api.say("oc_team", f"om_{n}", at, sender=who.open_id, text=f"收到，我下午看一下 {n}")
    return who, api


def midway(api: FakeFeishuApi, action: Callable[[], Awaitable[None]]) -> None:
    """第一次读会话历史时先做 `action`，再把消息给出去。"""
    done: list[bool] = []

    async def before(hit: Hit) -> None:
        if hit.path == HISTORY and not done:
            done.append(True)
            await action()

    api.before = before


async def prefs_of(session: AsyncSession, who: Watched) -> AssistantSettings:
    row = await session.get(AssistantSettings, who.bot.id, populate_existing=True)
    assert row is not None
    return row


async def queued(session: AsyncSession, who: Watched) -> int:
    return len(await tasks_of(session, who.bot, COLD_START_KIND))


async def test_being_rate_limited_while_reading_makes_the_whole_app_wait(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    api.limited[HISTORY] = 30
    refused = await client.post(VOICE)
    assert refused.status_code == 429 and code(refused) == "feishu_busy"
    # 读过飞书就算一次尝试；标记清掉了，不会一直显示「正在进行」。
    prefs = await prefs_of(db_session, who)
    assert prefs.voice_regenerating_at is None and len(prefs.voice_attempts) == 1
    assert await queued(db_session, who) == 0
    # 这个应用的分钟用量记满：盯消息的循环按它停一会儿，页面上再点也不再去读。
    assert await ratelimit.Budget(APP_ID).load(db_session, utcnow()) >= 1
    await db_session.commit()
    api.limited.clear()
    api.hits.clear()
    assert code(await client.post(VOICE)) == "feishu_busy" and api.hits == []


@pytest.mark.parametrize(
    ("values", "said"),
    [
        ({"assistant_state": "deprovisioning"}, voice.MIN_MESSAGES),
        # 样本也不够时照样说助理不可用：让他多发几条消息没有用。
        ({"assistant_state": "deprovisioning"}, voice.MIN_MESSAGES - 1),
        ({"enabled": False}, voice.MIN_MESSAGES - 1),
    ],
)
async def test_an_assistant_stopped_while_reading_is_refused(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, Any],
    said: int,
) -> None:
    who, api = await owner(client, db_session, monkeypatch, said=said)

    async def stop() -> None:
        await db_session.execute(update(Bot).where(Bot.id == who.bot.id).values(**values))
        await db_session.commit()

    midway(api, stop)
    refused = await client.post(VOICE)
    assert refused.status_code == 409 and code(refused) == "assistant_unavailable"
    assert await queued(db_session, who) == 0
    assert (await prefs_of(db_session, who)).voice_regenerating_at is None


async def test_a_round_that_cannot_be_queued_is_not_reported_as_queued(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读飞书的几秒里私聊的记录没了：平台来源的轮次没地方跑，不能回「已排上」。"""
    who, api = await owner(client, db_session, monkeypatch)

    async def forget_the_chat() -> None:
        (await prefs_of(db_session, who)).chat_id = ""
        await db_session.commit()

    midway(api, forget_the_chat)
    refused = await client.post(VOICE)
    assert refused.status_code == 409 and code(refused) == "assistant_unavailable"
    assert await queued(db_session, who) == 0
    assert (await prefs_of(db_session, who)).voice_regenerating_at is None


class Outage:
    """数据库断开一会儿：接下来几次开会话依次抛这些错，之后恢复。"""

    def __init__(self, app: FastAPI) -> None:
        self.real = app.state.session_factory
        self.errors: list[Exception] = []
        app.state.session_factory = self

    def __call__(self) -> Any:
        if self.errors:
            raise self.errors.pop(0)
        return self.real()


async def test_a_database_error_after_reading_does_not_leave_it_marked_as_running(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    outage = Outage(app)

    async def cut(*errors: Exception) -> None:
        outage.errors = list(errors)

    midway(api, lambda: cut(ConnectionError("database is away")))
    with pytest.raises(ConnectionError):
        await client.post(VOICE)
    assert (await prefs_of(db_session, who)).voice_regenerating_at is None
    assert await queued(db_session, who) == 0
    # 恢复之后马上再点就能成。
    await db_session.commit()
    assert (await client.post(VOICE)).status_code == 200
    # 连清标记都没成：报的仍是原来的错，标记留着等它过期。
    midway(api, lambda: cut(ConnectionError("database is away"), TimeoutError("still away")))
    with pytest.raises(ConnectionError):
        await client.post(VOICE)
    assert code(await client.post(VOICE)) == "regenerate_in_progress"
    assert await queued(db_session, who) == 1


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_mark_set_by_a_later_request_is_left_alone(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    stopped: bool,
) -> None:
    """这一次读得太久，标记过期后另一个请求又立了一个：收尾时只清自己的。"""
    who, api = await owner(client, db_session, monkeypatch)
    marks: list[datetime] = []

    async def another_request() -> None:
        marks.append(utcnow() + timedelta(minutes=5))
        (await prefs_of(db_session, who)).voice_regenerating_at = marks[0]
        if stopped:
            await db_session.execute(
                update(Bot).where(Bot.id == who.bot.id).values(assistant_state="deprovisioning")
            )
        await db_session.commit()

    midway(api, another_request)
    assert (await client.post(VOICE)).status_code == (409 if stopped else 200)
    assert (await prefs_of(db_session, who)).voice_regenerating_at == marks[0]
