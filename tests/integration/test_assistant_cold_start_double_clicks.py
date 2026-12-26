"""冷启动问题卡被连点：只算一次、只前进一题，每次点击只回一份。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import notes
from coreman.core.db.models import AssistantSettings, Bot, OutboxItem
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration import test_assistant_cold_start_cards as cold
from tests.integration.lifecycle_helpers import install
from tests.integration.lockstep import at_once
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)


async def updates(session: AsyncSession) -> list[dict[str, Any]]:
    """换上去的卡片，按先后。助理的内容封存在库里，一条条取才会还原。"""
    ids = await session.scalars(
        select(OutboxItem.id).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    cards = []
    for item_id in list(ids):
        item = await session.scalar(select(OutboxItem).where(OutboxItem.id == item_id))
        assert item is not None
        cards.append(item.payload["card"])
    return cards


def settings_of(bot: Bot) -> Select[Any]:
    return select(AssistantSettings.bot_id).where(AssistantSettings.bot_id == bot.id)


async def test_a_cold_start_question_answered_twice_at_once_keeps_the_first(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一张卡连点两下、同时处理：只记第一份答案、只前进一题，第二下说明已经处理过。"""
    bot, _, sent = await cold.asked(db_session)
    clicks = [
        await cold.click(db_session, bot, sent, "answer", selected={"answer": [said]})
        for said in ("上级是李四", "上级是王五")
    ]
    await at_once(
        db_engine,
        settings_of(bot),
        *(CardActionHandler().run(build_ctx(db_engine, click)) for click in clicks),
    )
    results = []
    for click in clicks:
        await db_session.refresh(click)
        results.append((click.result or {})["card"])
    assert results == ["cold_start_answered", "cold_start_stale"]
    page = await notes.read(db_session, bot.id, "profile/people.md")
    assert page is not None and (page.body, page.version) == ("上级是李四", 1)
    assert (await cold.reloaded(db_session, bot)).cold_start_step == "duties"
    # 两次点击各有回应。
    first, second = await updates(db_session)
    assert "profile/people.md" in str(first) and "已经处理过" in str(second)


async def test_one_cold_start_click_handled_twice_does_not_replace_its_own_answer(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一次点击被处理两遍：卡片上留着「已跳过」，不被「已经处理过」盖掉。"""
    bot, _, sent = await cold.asked(db_session)
    click = await cold.click(db_session, bot, sent, "skip")
    await at_once(
        db_engine,
        settings_of(bot),
        *(CardActionHandler().run(build_ctx(db_engine, click)) for _ in range(2)),
    )
    [shown] = await updates(db_session)
    assert "已跳过这一题" in str(shown)
    assert (await cold.reloaded(db_session, bot)).cold_start_step == "duties"
