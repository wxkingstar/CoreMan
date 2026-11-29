"""换了账号之后，把等额度而放回队列的任务提前（tasks.wake_quota_waiters）。"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, due, parked


async def test_only_this_employees_parked_quota_waiters_are_brought_forward(
    db_session: AsyncSession,
) -> None:
    bots, _, _ = await crew(db_session, 2)
    mine, other = bots
    waiting = await parked(db_session, mine)
    later = await parked(db_session, mine, waiting=False)
    running = await parked(db_session, mine, status="running")
    theirs = await parked(db_session, other)

    assert await tasks.wake_quota_waiters(db_session, bot_id=mine.id) == 1
    await db_session.commit()

    assert await due(db_session, waiting)
    # 本来就定在以后的任务、正在跑的任务、别的员工的任务都不动。
    assert not await due(db_session, later)
    assert not await due(db_session, running)
    assert not await due(db_session, theirs)
    # 再叫一次没有可提前的了。
    assert await tasks.wake_quota_waiters(db_session, bot_id=mine.id) == 0


async def test_everyone_on_the_instance_is_brought_forward_after_a_seat_switch(
    db_session: AsyncSession,
) -> None:
    bots, relay, _ = await crew(db_session, 3)
    elsewhere = await other_relay(db_session, "node-2")
    bots[2].relay_server_id = elsewhere.id
    await db_session.commit()
    here = [await parked(db_session, bots[0]), await parked(db_session, bots[1])]
    away = await parked(db_session, bots[2])

    assert await tasks.wake_quota_waiters(db_session, relay_id=relay.id) == 2
    await db_session.commit()

    assert [await due(db_session, t) for t in here] == [True, True]
    assert not await due(db_session, away)


async def test_a_failure_while_waking_is_swallowed_and_leaves_the_transaction_usable(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bots, _, _ = await crew(db_session)
    waiting = await parked(db_session, bots[0])

    async def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("notify failed")

    monkeypatch.setattr(tasks, "notify", broken)
    bots[0].name = "改过名字"

    assert await tasks.wake_quota_waiters(db_session, bot_id=bots[0].id) == 0
    await db_session.commit()

    # 调用方自己的改动照常提交；没提前成的任务还在原定时间。
    await db_session.refresh(bots[0])
    assert bots[0].name == "改过名字"
    assert not await due(db_session, waiting)


async def test_a_personal_assistants_waiters_are_not_matched(
    db_session: AsyncSession, assistant_master: None
) -> None:
    from coreman.core.db.models import User
    from tests.integration.assistant_helpers import into_assistant

    bots, relay, _ = await crew(db_session)
    owner = await db_session.get(User, bots[0].created_by)
    assert owner is not None
    bots[0].platform = "feishu"
    await into_assistant(db_session, bots[0], owner)
    waiting = await parked(db_session, bots[0])

    # 助理的任务载荷是封存的，等额度的标记不在明文里：筛不到，照旧等到原定时间。
    raw = await db_session.scalar(
        text("SELECT payload FROM tasks WHERE id = :id"), {"id": waiting.id}
    )
    assert "_sealed" in raw and tasks.QUOTA_WAIT_KEY not in raw
    assert await tasks.wake_quota_waiters(db_session, relay_id=relay.id) == 0
    await db_session.commit()
    assert not await due(db_session, waiting)
