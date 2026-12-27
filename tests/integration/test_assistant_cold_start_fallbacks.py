"""冷启动里存不下、提交不了时怎么往下走：不卡住这一位，也不挡后面的助理。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.assistants import cold_start, keys, notes, settings
from coreman.core.db.models import AssistantSettings, OutboxItem
from coreman.core.db.session import make_session_factory
from tests.integration.lifecycle_helpers import CIPHER
from tests.integration.watch_helpers import Hit, Watched, assistant, install

pytestmark = pytest.mark.usefixtures("assistant_master")
NOW = datetime(2026, 11, 18, 4, 0, tzinfo=UTC)


async def begun(session: AsyncSession, tag: str, step: str, *, minutes_ago: int = 1) -> Watched:
    """冷启动已开始、停在 `step` 且到点了的助理。"""
    who = await assistant(session, tag, cold_started=False)
    assert await cold_start.begin(session, who.bot.id, NOW - timedelta(minutes=minutes_ago))
    await session.commit()
    (await row_of(session, who)).cold_start_step = step
    await session.commit()
    return who


async def row_of(session: AsyncSession, who: Watched) -> AssistantSettings:
    row = await session.get(AssistantSettings, who.bot.id)
    assert row is not None
    await session.refresh(row)
    return row


async def asked(session: AsyncSession, who: Watched) -> list[str]:
    """发给这位所有者的冷启动卡片，按去重键末尾的那一步。"""
    found = await session.scalars(
        select(OutboxItem.dedupe_key).where(OutboxItem.bot_id == who.bot.id)
    )
    return [str(key).rsplit(":", 1)[1] for key in found]


async def test_losing_the_database_midway_pushes_one_back_and_serves_the_next(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读飞书的时候这一位的数据库连接断了，连提交都失败：另开事务往后推，排在后面的照常。"""
    api = install(monkeypatch)
    first = await begun(db_session, "a", "voice", minutes_ago=2)
    second = await begun(db_session, "b", "people")
    factory = make_session_factory(db_engine)

    async def drop_the_connection(_hit: Hit) -> None:
        # 读飞书时只有这一位的事务开着：按「开着事务、没在执行语句」找到它的连接。
        cut = await db_session.scalars(
            text(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                " WHERE datname = current_database() AND state = 'idle in transaction'"
                " AND pid <> pg_backend_pid()"
            )
        )
        assert list(cut) == [True]
        await db_session.commit()

    api.before = drop_the_connection
    assert await cold_start.tick(factory, CIPHER, NOW) == {"failed": 1, "asked": 1}
    row = await row_of(db_session, first)
    # 十分钟后再试，不是每 5 秒撞一次；还停在这一步。
    assert row.cold_start_next_at == NOW + cold_start.VOICE_RETRY
    assert row.cold_start_step == "voice"
    assert await asked(db_session, first) == [] and await asked(db_session, second) == ["people"]
    api.before = None
    api.hits.clear()
    assert await cold_start.tick(factory, CIPHER, NOW + timedelta(seconds=5)) == {}
    assert api.hits == []


class Outage:
    """数据库断开一会儿：先成功 `after` 次，再连着失败 `times` 次，之后恢复。"""

    def __init__(self, real: async_sessionmaker[AsyncSession], after: int, times: int) -> None:
        self.real, self.after, self.times = real, after, times

    def __call__(self) -> Any:
        self.after -= 1
        if self.after < 0 and self.times > 0:
            self.times -= 1
            raise ConnectionError("database is away")
        return self.real()


async def test_even_a_failed_push_back_does_not_stop_the_round(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    first = await begun(db_session, "a", "people", minutes_ago=2)
    second = await begun(db_session, "b", "people")
    # 取名单成功；推进第一位、把他往后推都连不上；轮到第二位时恢复了。
    outage: Any = Outage(make_session_factory(db_engine), after=1, times=2)
    assert await cold_start.tick(outage, CIPHER, NOW) == {"failed": 1, "asked": 1}
    assert outage.times == 0
    assert await asked(db_session, first) == [] and await asked(db_session, second) == ["people"]
    # 没推成也没有丢：下一次循环照样轮到他。
    assert await cold_start.tick(outage, CIPHER, NOW) == {"asked": 1}
    assert await asked(db_session, first) == ["people"]


async def test_only_the_first_focus_chats_are_taken_when_too_many_are_picked(
    db_session: AsyncSession,
) -> None:
    """卡片上只写了最多选几个，控件不限制：多勾了照样存下前几个，不整题作废。"""
    who = await begun(db_session, "a", "focus")
    row = await row_of(db_session, who)
    picked = [f"oc_team{n}" for n in range(settings.MAX_FOCUS + 1)]
    said = await cold_start.answer(db_session, who.bot, row, "focus", {"focus": picked}, NOW)
    await db_session.commit()
    assert said == f"已把 {settings.MAX_FOCUS} 个群设为重点群。"
    row = await settings.get(db_session, who.bot.id)
    assert settings.view(row, NOW)["focus_chats"] == picked[: settings.MAX_FOCUS]
    assert row.cold_start_step == "hours"


@pytest.mark.parametrize("trouble", ["full", "locked"])
async def test_an_answer_the_notes_refuse_does_not_hold_the_cold_start_up(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    who = await begun(db_session, "a", "people")
    row = await row_of(db_session, who)
    if trouble == "full":
        monkeypatch.setattr(notes, "MAX_TOTAL_BYTES", 10)
    else:
        await keys.destroy_key(db_session, who.owner.id)
        await db_session.commit()
    said = await cold_start.answer(
        db_session, who.bot, row, "people", {"answer": ["上级是李四，常找王五对账"]}, NOW
    )
    await db_session.commit()
    # 告诉他没有记下，并且照样问下一题。
    assert said == cold_start.NOT_SAVED
    row = await row_of(db_session, who)
    assert (row.cold_start_step, row.cold_start_next_at) == ("duties", NOW)
    pages = await db_session.scalar(text("SELECT count(*) FROM assistant_pages"))
    assert pages == 0
