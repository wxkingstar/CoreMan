"""自动切换的数据结构：员工上的开关、节点共享记录、决定记录。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AutoSwitchEvent, Bot, RuntimeNodeLink
from tests.fakes.runtime_node import add_node
from tests.integration.worker_helpers import seed_bot


async def test_bots_default_to_auto_switch_on_and_reject_unknown_values(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await db_session.refresh(bot)
    assert bot.auto_switch == "on"
    for value in ("same_model", "seat_only", "off", "on"):
        bot.auto_switch = value
        await db_session.commit()
    bot.auto_switch = "sometimes"
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_event_and_node_link_rows_round_trip(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    bot_id = bot.id
    other = await add_node(db_session, name="node-2")
    assert relay.runtime_node_id is not None
    first, second = sorted((relay.runtime_node_id, other.id), key=str)
    db_session.add(RuntimeNodeLink(node_a=first, node_b=second, shared=True))
    db_session.add(
        AutoSwitchEvent(bot_id=bot_id, trigger="limit_hit", mode="observe", outcome="observed")
    )
    await db_session.commit()
    link = await db_session.scalar(select(RuntimeNodeLink))
    assert link is not None and link.shared is True and link.checked_at is not None
    event = await db_session.scalar(select(AutoSwitchEvent))
    assert event is not None and event.id is not None
    # 没给的列各有缺省：选中的候选为空、不算有损、明细是空对象。
    assert (event.tier, event.kind, event.target_relay_id, event.resume_at) == (
        None,
        None,
        None,
        None,
    )
    assert event.lossy is False and event.detail == {}
    assert event.created_at <= datetime.now(UTC)
    # 档位、原因、结果都只接受约定的取值。
    db_session.add(
        AutoSwitchEvent(bot_id=bot_id, trigger="limit_hit", mode="off", outcome="observed")
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
    # 员工删除时记录跟着删。
    await db_session.delete(await db_session.get(Bot, bot_id))
    await db_session.commit()
    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []
