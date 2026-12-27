"""换走一位员工时给他在新账号上预留多少：按他在原账号用得多的那个窗口里的占比算，已经重置的
窗口留着的是上一个周期的读数，不算。"""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.switch_weight import weight
from coreman.core.db.models import Bot, ChatLog, RelayServer
from coreman.core.timeutils import utcnow
from tests.integration.worker_helpers import seed_bot


def _used(bot: Bot, relay: RelayServer, tokens: int, at: datetime) -> ChatLog:
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        relay_server_id=relay.id,
        chat_type="single",
        message_type="text",
        status="success",
        request_at=at,
        input_tokens=tokens,
    )


async def _shared_relay(session: AsyncSession, now: datetime) -> tuple[Bot, RelayServer]:
    """两位员工在同一个实例上：他前天用了 300，同事一小时前用了 100。5 小时窗口的读数是 90%，
    7 天窗口 20%。7 天窗口三天前才开始：同事五天前用的 1000 算在上一个周期里。"""
    bot, relay, _ = await seed_bot(session)
    colleague = Bot(
        bot_key="second_bot",
        platform="wecom",
        name="同事",
        created_by=bot.created_by,
        relay_server_id=relay.id,
        model=bot.model,
        working_dir="/data/skills/second_bot",
        credentials_enc=bot.credentials_enc,
    )
    session.add(colleague)
    await session.flush()
    session.add_all(
        [
            _used(bot, relay, 300, now - timedelta(days=2)),
            _used(colleague, relay, 100, now - timedelta(hours=1)),
            _used(colleague, relay, 1000, now - timedelta(days=5)),
        ]
    )
    relay.rate_limit_5h_used_pct = Decimal(90)
    relay.rate_limit_7d_used_pct = Decimal(20)
    relay.rate_limit_7d_resets_at = now + timedelta(days=4)
    return bot, relay


@pytest.mark.parametrize(
    ("since_reset", "expected"),
    [
        # 还没重置：5 小时窗口用得多，他在这五小时里没说过话，按最低的 1 个百分点。
        (timedelta(minutes=-1), 1.0),
        # 到点就算重置了：改看 7 天窗口，400 里他用了 300，占 20% 的四分之三。
        (timedelta(0), 15.0),
        (timedelta(minutes=10), 15.0),
    ],
)
async def test_window_that_has_reset_no_longer_counts(
    db_session: AsyncSession, since_reset: timedelta, expected: float
) -> None:
    now = utcnow()
    bot, relay = await _shared_relay(db_session, now)
    relay.rate_limit_5h_resets_at = now - since_reset
    await db_session.commit()
    assert await weight(db_session, bot.id, relay, now) == expected


async def test_nothing_is_estimated_when_both_windows_have_reset(db_session: AsyncSession) -> None:
    """账号刚重置、新读数还没到：不拿上一个周期的用量估，由调用方按默认值预留。"""
    now = utcnow()
    bot, relay = await _shared_relay(db_session, now)
    relay.rate_limit_5h_resets_at = now - timedelta(hours=1)
    relay.rate_limit_7d_resets_at = now - timedelta(minutes=5)
    await db_session.commit()
    assert await weight(db_session, bot.id, relay, now) is None
