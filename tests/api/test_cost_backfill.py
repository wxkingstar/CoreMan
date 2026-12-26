"""补算历史记录的成本：同一模型分段计价按对话当天的那一段；服务启动时自动补一次，只有一个实例执行。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.main import create_app
from coreman.core.db.models import ChatLog, ModelPrice
from coreman.core.db.session import make_session_factory
from coreman.core.pricing import backfill_costs, backfill_on_startup

MODEL = "vllm/example"


def price(effective_from: date, usd: str) -> ModelPrice:
    return ModelPrice(
        provider="claude",
        model=MODEL,
        effective_from=effective_from,
        input_usd=Decimal(usd),
        output_usd=Decimal(0),
        cache_read_usd=Decimal(0),
        cache_write_usd=Decimal(0),
    )


def log(at: datetime, **values: Any) -> ChatLog:
    """一条用了一百万输入 Token、还没有成本的记录。"""
    return ChatLog(
        **{
            "bot_id": uuid.uuid4(),
            "bot_key": "bot",
            "platform": "feishu",
            "chat_type": "single",
            "message_type": "text",
            "status": "success",
            "request_at": at,
            "model": MODEL,
            "input_tokens": 1_000_000,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            **values,
        }
    )


async def costs(engine: AsyncEngine) -> list[Decimal | None]:
    """另开会话看落库的成本，按对话时间排。"""
    async with make_session_factory(engine)() as session:
        return list(await session.scalars(select(ChatLog.cost_usd).order_by(ChatLog.request_at)))


async def test_each_record_is_priced_by_the_period_it_falls_in(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    db_session.add_all(
        [
            price(date(2026, 9, 1), "2"),
            price(date(2026, 10, 1), "5"),
            price(date(2026, 11, 1), "7"),
            log(datetime(2026, 8, 31, 23, 59, 59, tzinfo=UTC)),
            log(datetime(2026, 9, 1, tzinfo=UTC)),
            log(datetime(2026, 9, 30, 23, 59, 59, tzinfo=UTC)),
            log(datetime(2026, 10, 1, tzinfo=UTC)),
            log(datetime(2026, 10, 15, tzinfo=UTC)),
            log(datetime(2026, 11, 20, tzinfo=UTC)),
        ]
    )
    await db_session.commit()
    assert await backfill_costs(db_session) == 5
    await db_session.commit()
    # 第一段生效之前没有价格，成本仍是未知；换价当天零点起按新价。
    assert await costs(db_engine) == [None, *map(Decimal, ("2", "2", "5", "5", "7"))]


async def test_startup_backfill_is_saved_and_only_one_instance_runs_it(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    factory = make_session_factory(db_engine)
    db_session.add_all([price(date(2026, 9, 1), "2"), log(datetime(2026, 9, 2, tzinfo=UTC))])
    await db_session.commit()
    async with factory() as other:
        # 另一个实例正在补算（拿着同一把锁）：这个实例不等也不做。
        await other.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('coreman-cost-backfill', 0))")
        )
        async with asyncio.timeout(10):
            await backfill_on_startup(factory)
        assert await costs(db_engine) == [None]
    await backfill_on_startup(factory)
    assert await costs(db_engine) == [Decimal("2")]


async def test_api_start_backfills_records_left_without_a_cost(
    api_settings: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """发版带来新模型的价格：不用任何人操作，服务起来后历史记录就有成本了。"""
    db_session.add(log(datetime(2026, 9, 2, tzinfo=UTC), model="claude-sonnet-4-6"))
    await db_session.commit()
    app = create_app(api_settings)
    async with app.router.lifespan_context(app):
        await asyncio.gather(*app.state.background_tasks)
        assert await costs(db_engine) == [Decimal("3")]
