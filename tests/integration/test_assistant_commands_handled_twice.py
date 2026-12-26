"""助理私聊里的命令与卡片：同一条消息、同一次点击处理了两遍只回一次；再发、再点各有回应。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import settings
from coreman.core.db.models import AssistantSettings, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import assistant_range, assistant_scope
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.lifecycle_helpers import CIPHER
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.shift_helpers import last_sent, say
from tests.integration.test_assistant_message_range import TEAM
from tests.integration.test_assistant_scope_card import CHOICES
from tests.integration.watch_helpers import Watched, assistant, install
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def _sent(session: AsyncSession, who: Watched, kind: str = "send") -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.bot_id == who.bot.id, OutboxItem.kind == kind)
        .order_by(OutboxItem.id)
    )
    return list(rows)


@pytest.mark.parametrize(
    ("word", "result"),
    [
        ("不开 G009", "gap_not_found"),
        ("授权范围", "range_offered"),
        ("托管设置", "scope_offered"),
        ("上班", "shift_on"),
        ("下班", "shift_off"),
        ("上班（已暂停）", "shift_paused"),
    ],
)
async def test_one_message_gets_one_reply(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    word: str,
    result: str,
) -> None:
    """工作进程回完话、还没记成做完就断了，这条消息会再处理一遍：所有者只看到一条回复。"""
    api = install(monkeypatch)
    api.chats = [TEAM]
    who = await assistant(db_session)
    prefs = await settings.get(db_session, who.bot.id)
    if result == "shift_paused":
        prefs.paused_at = utcnow()
    await db_session.commit()
    text = word.removesuffix("（已暂停）")

    async def send() -> Task:
        done, relay = await say(
            db_engine, db_session, who.bot, text, sender=who.pid, chat_id=who.chat_id
        )
        assert done.result == {"assistant": result} and relay.requests == []
        return done

    task = await send()
    [reply] = await _sent(db_session, who)
    assert reply.target == {"chat_id": who.chat_id}
    await db_session.execute(
        update(Task).where(Task.id == task.id).values(status="running", result=None)
    )
    await db_session.commit()
    again = await db_session.get(Task, task.id, populate_existing=True)
    assert again is not None
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, again, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    done = await db_session.get(Task, task.id, populate_existing=True)
    # 确实又处理了一遍，只是没有再回一条。
    assert done is not None and done.result == {"assistant": result}
    assert len(await _sent(db_session, who)) == 1
    await send()
    assert len(await _sent(db_session, who)) == 2


@pytest.mark.parametrize("which", ["range", "scope"])
async def test_one_click_updates_the_card_once(db_session: AsyncSession, which: str) -> None:
    """同一次点击处理两遍只改一次卡片；在同一张卡片上再点一次照样有回应。"""
    who = await assistant(db_session)
    issued = time.time() - 3600
    handler: Any
    if which == "range":
        handler = assistant_range
        card = assistant_range.card(CIPHER, who.bot.id, 7, issued, "all")
        button = next(item for item in card["body"]["elements"] if item["tag"] == "button")
    else:
        handler = assistant_scope
        row = await settings.get(db_session, who.bot.id)
        card = assistant_scope.card(CIPHER, who.bot.id, 7, issued, row, CHOICES)
        button = card["body"]["elements"][1]["elements"][-1]
    ctx = SimpleNamespace(cipher=CIPHER)

    async def click(event: int) -> int:
        inbound = SimpleNamespace(
            id=event,
            chat_id=who.chat_id,
            reply_context={"message_id": "om_card"},
            sender_platform_user_id=who.pid,
        )
        value = button["behaviors"][0]["value"]
        said = await handler.handle(db_session, ctx, who.bot, inbound, value)
        assert said == f"{which}_expired"
        await db_session.commit()
        return len(await _sent(db_session, who, "card_update"))

    assert [await click(1), await click(1), await click(2)] == [1, 1, 2]


async def test_clocking_in_while_the_page_is_pausing_the_assistant_does_not_undo_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """页面上正在保存「暂停使用」时发来「上班」：等它存好再看，按已暂停答复，不说已上班。"""
    who = await assistant(db_session, shift=None)
    running = None
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as page:
            await page.execute(
                update(AssistantSettings)
                .where(AssistantSettings.bot_id == who.bot.id)
                .values(paused_at=utcnow())
            )
            running = asyncio.create_task(
                say(db_engine, db_session, who.bot, "上班", sender=who.pid, chat_id=who.chat_id)
            )
            await waiting_on_locks(db_engine, [running])
            await page.commit()
            done, _ = await running
    finally:
        if running is not None:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert done.result == {"assistant": "shift_paused"}
    reply = await last_sent(db_session, who.bot)
    assert reply is not None and "已暂停使用" in reply.payload["markdown"]
    prefs = await db_session.get(AssistantSettings, who.bot.id, populate_existing=True)
    assert prefs is not None and prefs.paused_at is not None
    assert (prefs.shift_override, prefs.worked_on) == (None, None)
