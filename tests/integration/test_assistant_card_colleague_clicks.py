"""助理私聊里的五张卡片：平台认得出的同事点了也不算，只有所有者点才算。

卡片平时只在所有者的私聊里，外层也核对卡片发到了哪个会话；转发、或外层放宽之后，靠的就是这一层。
每条都先让同事点、再让所有者点同一张卡：前者什么都没变，后者照常生效，说明卡片本身是有效的。
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import gaps, notes, settings
from coreman.core.chat.identity import resolve_speaker
from coreman.core.db.models import Bot, OutboxItem, Task, User, UserIdentity
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import assistant_range, assistant_scope
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration import test_assistant_cold_start_cards as cold
from tests.integration import test_assistant_gap_tools as gap_cards
from tests.integration import test_assistant_message_range as ranges
from tests.integration import test_assistant_scope_card as scopes
from tests.integration import test_assistant_stop_command as stop
from tests.integration.lifecycle_helpers import CIPHER, active_assistant, flow_of, install
from tests.integration.watch_helpers import Watched, assistant
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
COLLEAGUE = "pid_colleague"


async def _colleague(session: AsyncSession) -> None:
    """一位登录过、绑了飞书身份的在职同事：平台认得出他是谁。"""
    user = User(login_name="colleague", display_name="李四", source="sync", role="platform_admin")
    session.add(user)
    await session.flush()
    session.add(
        UserIdentity(
            user_id=user.id,
            platform="feishu",
            platform_user_id=COLLEAGUE,
            open_id=f"ou_{COLLEAGUE}",
        )
    )
    await session.commit()
    speaker = await resolve_speaker(session, platform="feishu", platform_user_id=COLLEAGUE)
    assert speaker.user_id == user.id


async def _card_updates(session: AsyncSession, bot: Bot) -> int:
    rows = await session.scalars(
        select(OutboxItem.id).where(OutboxItem.bot_id == bot.id, OutboxItem.kind == "card_update")
    )
    return len(list(rows))


async def test_stop_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    bot, owner, _ = await active_assistant(db_session)
    await _colleague(db_session)
    _, _, sent = await stop.stop_card(db_engine, db_session, bot)

    async def click(who: str) -> tuple[Any, str]:
        task = await stop.click(db_session, bot, sent, who=who)
        await CardActionHandler().run(build_ctx(db_engine, task))
        done = await db_session.get(Task, task.id, populate_existing=True)
        found = await db_session.get(Bot, bot.id, populate_existing=True)
        assert done is not None and found is not None
        return done.result, str(found.assistant_state)

    assert await click(COLLEAGUE) == ({"card": "ignored"}, "active")
    assert await flow_of(db_session, owner.id) is None and await _card_updates(db_session, bot) == 0
    assert await click("owner_pid") == ({"card": "assistant_stopping"}, "deprovisioning")


async def test_scope_card(db_session: AsyncSession) -> None:
    who = await assistant(db_session)
    await _colleague(db_session)
    await settings.update(db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_li"])
    row = await settings.get(db_session, who.bot.id)
    card = assistant_scope.card(CIPHER, who.bot.id, 7, time.time(), row, scopes.CHOICES)

    async def submit(sender: str) -> tuple[str, list[str]]:
        said = await scopes._submit(db_session, who, card, ["oc_team"], sender=sender)
        shown = settings.view(await settings.get(db_session, who.bot.id), utcnow())
        return said, shown["ignored_chats"]

    assert await submit(COLLEAGUE) == ("ignored", ["oc_li"])
    assert await _card_updates(db_session, who.bot) == 0
    assert await submit(who.pid) == ("scope_saved", ["oc_team"])


async def test_message_range_card(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who: Watched = await assistant(db_session)
    await _colleague(db_session)
    _, revoked = ranges.authorizing(monkeypatch, who)
    before = await ranges.grant_row(db_session, who)
    kept = (before.message_range, before.status, before.token_enc)
    card = assistant_range.card(CIPHER, who.bot.id, 7, time.time(), "all")
    value = next(
        item["behaviors"][0]["value"]
        for item in card["body"]["elements"]
        if item["tag"] == "button" and item["text"]["content"] == "只群聊"
    )
    ctx: Any = SimpleNamespace(cipher=CIPHER, log=SimpleNamespace(warning=lambda *a, **k: None))

    async def click(sender: str) -> tuple[str, tuple[Any, ...]]:
        inbound: Any = SimpleNamespace(
            id=1,
            chat_id=who.chat_id,
            reply_context={"message_id": "om_card"},
            sender_platform_user_id=sender,
        )
        said = await assistant_range.handle(db_session, ctx, who.bot, inbound, value)
        await db_session.commit()
        grant = await ranges.grant_row(db_session, who)
        return said, (grant.message_range, grant.status, grant.token_enc)

    # 原来的授权原样留着：没换范围、没作废令牌。
    assert await click(COLLEAGUE) == ("ignored", kept)
    assert revoked == [] and await _card_updates(db_session, who.bot) == 0
    said, now = await click(who.pid)
    assert said == "range_changed" and now[:2] == ("group", "pending") and len(revoked) == 1


async def test_cold_start_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    bot, _, sent = await cold.asked(db_session)
    await _colleague(db_session)

    async def submit(who: str, said: str) -> tuple[Any, str | None, str | None]:
        task = await cold.click(
            db_session, bot, sent, "answer", who=who, selected={"answer": [said]}
        )
        result = await cold.result_of(db_engine, db_session, task)
        page = await notes.read(db_session, bot.id, "profile/people.md")
        step = (await cold.reloaded(db_session, bot)).cold_start_step
        return result, step, page.body if page else None

    assert await submit(COLLEAGUE, "上级是王五") == ("ignored", "people", None)
    skipped = await cold.click(db_session, bot, sent, "skip", who=COLLEAGUE)
    assert await cold.result_of(db_engine, db_session, skipped) == "ignored"
    assert (await cold.reloaded(db_session, bot)).cold_start_step == "people"
    assert await _card_updates(db_session, bot) == 0
    assert await submit("owner_pid", "上级是李四") == (
        "cold_start_answered",
        "duties",
        "上级是李四",
    )


async def test_access_request_card(db_session: AsyncSession) -> None:
    bot, owner, scope = await gap_cards._requestable(db_session)
    await _colleague(db_session)
    sent = await gap_cards._stage(db_session, scope)
    submit = gap_cards._value(sent, "提交申请")
    drop = gap_cards._value(sent, "不提交")
    for value in (submit, drop):
        assert await gap_cards._click(db_session, bot, value, who=COLLEAGUE) == "ignored"
    assert await gap_cards._requests(db_session) == []
    assert (await gaps.get(db_session, bot.id, 1)).status == "open"
    assert await _card_updates(db_session, bot) == 0
    # 同事点的「不提交」没有作废这张卡：所有者照样能提交，单子记在他名下。
    assert await gap_cards._click(db_session, bot, submit) == "gap_request_submitted"
    [row] = await gap_cards._requests(db_session)
    assert (row.status, row.requested_by) == ("pending", owner.id)
