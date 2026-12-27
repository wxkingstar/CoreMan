"""平台主动找所有者的动作什么时候忍住：免打扰时段里不发私信，有维护公告时不排交回。"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import delivery, settings
from coreman.core.assistants import delivery_checks as checks
from coreman.core.db.models import (
    Announcement,
    AssistantDelivery,
    Bot,
    FeishuPersonalGrant,
    OutboxItem,
)
from coreman.core.timeutils import utcnow
from tests.integration.delivery_helpers import boxed, handovers, inbox_rows, ready, spend

pytestmark = pytest.mark.usefixtures("assistant_master")
# 后天所有者那边（上海）的凌晨两点与上午九点：前者在默认的免打扰时段（22:00–08:00）里，后者
# 不在；同一天，每日预算与「今天提醒过没有」都不会跨天重算。
NIGHT = datetime.combine(utcnow().date() + timedelta(days=1), time(18), tzinfo=UTC)
MORNING = NIGHT + timedelta(hours=7)


async def notices(session: AsyncSession, bot: Bot, prefix: str) -> list[str]:
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.bot_id == bot.id, OutboxItem.dedupe_key.like(f"{prefix}:%"))
        .order_by(OutboxItem.id)
    )
    return [str(row.dedupe_key) for row in rows]


async def told(session: AsyncSession, bot: Bot) -> AssistantDelivery:
    row = await session.get(AssistantDelivery, bot.id, populate_existing=True)
    assert row is not None
    return row


async def test_the_budget_notice_waits_until_quiet_hours_end(db_session: AsyncSession) -> None:
    bot, _ = await ready(db_session)
    prefs = await settings.get(db_session, bot.id)
    prefs.daily_turn_budget = 10
    await db_session.commit()
    assert settings.quiet(prefs, NIGHT) and not settings.quiet(prefs, MORNING)
    await spend(db_session, bot, 10, NIGHT)
    await boxed(db_session, bot, "om_batch", level="batch", hold_until=NIGHT - timedelta(minutes=1))
    assert await delivery.dispatch(db_session, bot, NIGHT) is None
    await db_session.commit()
    # 半夜不打扰他，也没把「今天告诉过了」记下，不然天亮后就再也不说了。
    assert await notices(db_session, bot, "assistant-budget") == []
    assert (await told(db_session, bot)).budget_notified_on is None
    assert await delivery.dispatch(db_session, bot, MORNING) is None
    await db_session.commit()
    today = settings.local_today(prefs, MORNING)
    assert await notices(db_session, bot, "assistant-budget") == [
        f"assistant-budget:{bot.id}:{today.isoformat()}"
    ]
    assert (await told(db_session, bot)).budget_notified_on == today


async def test_the_reauthorization_reminder_waits_until_quiet_hours_end(
    db_session: AsyncSession,
) -> None:
    bot, _ = await ready(db_session)
    await db_session.execute(
        update(FeishuPersonalGrant)
        .where(FeishuPersonalGrant.bot_id == bot.id)
        .values(authorized_at=NIGHT - timedelta(days=355))
    )
    await db_session.commit()
    prefs = await settings.get(db_session, bot.id)

    async def remind(now: datetime) -> int:
        row = await delivery.state(db_session, bot.id)
        assert row is not None
        sent = await checks.remind_reauth(db_session, bot, prefs, row, now)
        await db_session.commit()
        return sent

    assert await remind(NIGHT) == 0
    assert await notices(db_session, bot, "assistant-reauth") == []
    assert (await told(db_session, bot)).reauth_reminded_on is None
    assert await remind(MORNING) == 1
    assert len(await notices(db_session, bot, "assistant-reauth")) == 1


@pytest.mark.parametrize("scope", ["global", "relay", "bot"])
async def test_no_handover_is_queued_while_an_announcement_is_up(
    db_session: AsyncSession, scope: str
) -> None:
    """维护期间开的轮次都会被公告拦下：不排，条目原样留着；公告撤掉后马上能交回，不用等退避。"""
    bot, _ = await ready(db_session)
    await boxed(db_session, bot, "om_1")
    notice = Announcement(
        scope=scope,
        content="今晚维护",
        bot_id=bot.id if scope == "bot" else None,
        relay_server_id=bot.relay_server_id if scope == "relay" else None,
    )
    db_session.add(notice)
    await db_session.commit()
    now = utcnow()
    assert await delivery.dispatch(db_session, bot, now) is None
    await db_session.commit()
    assert await handovers(db_session, bot) == []
    (row,) = await inbox_rows(db_session, bot)
    assert (row.status, row.delivered_task_id, row.hold_until) == ("pending", None, None)
    assert (await told(db_session, bot)).handover_retry_at is None
    notice.is_active = False
    await db_session.commit()
    task = await delivery.dispatch(db_session, bot, now)
    await db_session.commit()
    assert task is not None and await handovers(db_session, bot) == [task.id]
