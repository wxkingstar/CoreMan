"""总表各组里谁排在前面、什么算有进展、看板上的排期列到哪一天。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import board, digest, followups
from coreman.core.assistants import settings as assistant_settings
from coreman.core.db.models import AssistantFollowup, AssistantJob, Bot
from tests.integration.delivery_helpers import ready
from tests.integration.job_helpers import spawned
from tests.integration.test_assistant_digest import sent, texts

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
WED_NOON = datetime(2026, 11, 18, 4, 0, tzinfo=UTC)  # 北京周三 12:00
LAST_FRI = datetime(2026, 11, 13, 4, 0, tzinfo=UTC)
TODAY = WED_NOON.date()


async def noted(
    session: AsyncSession,
    bot: Bot,
    title: str,
    *,
    category: str = "promised",
    progress_at: datetime = WED_NOON,
    **kw: Any,
) -> AssistantFollowup:
    """记一条待跟进，最后一次进展在 `progress_at`。"""
    row = await followups.add(session, bot.id, category=category, title=title, **kw)
    await session.execute(
        update(AssistantFollowup)
        .where(AssistantFollowup.id == row.id)
        .values(progress_at=progress_at)
    )
    await session.commit()
    return row


async def built(session: AsyncSession, bot: Bot) -> board.Board:
    prefs = await assistant_settings.get(session, bot.id)
    return await board.build(session, bot.id, prefs, WED_NOON)


def titles(result: board.Board, group: str) -> list[str]:
    return [str(item.row.title_enc) for item in result.groups[group]]


async def test_the_most_pressing_items_come_first_in_every_group(
    db_session: AsyncSession,
) -> None:
    """每组只列前几条：顺序错了，最急的那件就只剩「另有 3 件」。"""
    bot, _ = await ready(db_session)
    in_days = {n: TODAY + timedelta(days=n) for n in range(-1, 8)}
    # 每组都故意先记不急的：按编号排就全反了。
    await noted(db_session, bot, "没有期限", category="decide")
    await noted(db_session, bot, "下周到期", category="decide", due_on=in_days[7])
    await noted(db_session, bot, "今天到期", category="decide", due_on=in_days[0])
    await noted(db_session, bot, "不急的回复", category="waiting")
    await noted(db_session, bot, "过几天的回复", category="waiting", due_on=in_days[5])
    await noted(db_session, bot, "明天的回复", category="waiting", due_on=in_days[1])
    # 没有期限、两个工作日以上没动静的也该催了，排在有期限但还没到的前面。
    await noted(db_session, bot, "没期限该催了", category="waiting", progress_at=LAST_FRI)
    await noted(db_session, bot, "过期该催了", category="waiting", due_on=in_days[-1])
    await noted(db_session, bot, "三天没动", progress_at=LAST_FRI)
    await noted(db_session, bot, "六天没动", progress_at=WED_NOON - timedelta(days=8))
    await noted(db_session, bot, "下周启动", review_on=in_days[6])
    await noted(db_session, bot, "后天启动", review_on=in_days[2])
    result = await built(db_session, bot)
    assert titles(result, "owner") == ["今天到期", "下周到期", "没有期限"]
    assert titles(result, "others") == [
        "过期该催了",
        "没期限该催了",
        "明天的回复",
        "过几天的回复",
        "不急的回复",
    ]
    assert titles(result, "stalled") == ["六天没动", "三天没动"]
    assert [item.idle_days for item in result.groups["stalled"]] == [6, 3]
    assert titles(result, "scheduled") == ["后天启动", "下周启动"]


async def test_a_subtask_that_just_changed_counts_as_progress(db_session: AsyncSession) -> None:
    """交给子任务的事：子任务刚做完，待跟进自己还没更新，不能就说它几天没人管。"""
    bot, _ = await ready(db_session)
    job = await spawned(db_session, bot)
    row = await noted(db_session, bot, "查退货", progress_at=LAST_FRI, handler="job", job_id=job.id)

    async def job_changed(at: datetime) -> board.Item:
        await db_session.execute(
            update(AssistantJob)
            .where(AssistantJob.id == job.id)
            .values(status="done", updated_at=at)
        )
        await db_session.commit()
        [item] = [one for group in (await built(db_session, bot)).groups.values() for one in group]
        return item

    item = await job_changed(WED_NOON)
    assert (item.stage, item.idle_days) == ("working", 0)
    item = await job_changed(LAST_FRI)
    assert (item.stage, item.reason, item.idle_days) == ("stalled", "idle", 3)
    # 反过来，待跟进自己刚有进展时不看早就做完的子任务。
    await db_session.execute(
        update(AssistantFollowup).where(AssistantFollowup.id == row.id).values(progress_at=WED_NOON)
    )
    item = await job_changed(LAST_FRI)
    assert (item.stage, item.idle_days) == ("working", 0)


async def test_the_board_only_lists_what_starts_within_a_week(db_session: AsyncSession) -> None:
    bot, _ = await ready(db_session)
    edge = TODAY + timedelta(days=board.SCHEDULE_DAYS)
    await noted(db_session, bot, "下个月续约", review_on=edge + timedelta(days=1))
    await noted(db_session, bot, "一周后对账", review_on=edge)
    prefs = await assistant_settings.get(db_session, bot.id)
    await digest.send_board(db_session, bot, prefs, WED_NOON, key_suffix="1")
    await db_session.commit()
    (card,) = await sent(db_session, bot)
    said = texts(card.payload["card"])
    assert "一周后对账" in said and "下个月续约" not in said
    # 更远的只进总数，不占这一节。
    assert f"{digest.GROUP_TITLES['scheduled']} 2" in said.split("\n")[0]
    assert f"**{digest.GROUP_TITLES['scheduled']}（1）**" in said
