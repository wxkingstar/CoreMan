"""API 任务上同一件事做了两遍：取消只说一声、撞额度只重排一轮、引用的原任务只带进来一次。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import control, quota, recall
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ChatSession,
    OutboxItem,
    Task,
)
from coreman.core.timeutils import utcnow
from tests.integration import test_api_task_client_groups as group_client
from tests.integration import test_api_task_clients as member_client
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.worker_helpers import MASTER


async def test_cancelling_again_after_a_follow_up_says_it_once(db_session: AsyncSession) -> None:
    """取消之后又冒出一轮续接，业务系统再取消一次：那一轮也停下，群里不再说第二遍。"""
    bot, _, client = await group_client._setup(db_session)
    row, _ = await group_client._create(db_session, client)
    other, _ = await group_client._create(db_session, client, prompt="另一条告警")
    assert await control.cancel(db_session, client, row)
    follow_up = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            session_key=row.chat_id,
            inbound_event_id=(await tasks.get(db_session, row.task_id)).inbound_event_id,
            dedupe_key="follow-up",
            payload={"api_task_id": str(row.id)},
        ),
    )
    assert follow_up is not None
    assert await control.cancel(db_session, client, row)
    # 已经都停了，再取消不算。
    assert not await control.cancel(db_session, client, row)
    await db_session.commit()
    await db_session.refresh(follow_up)
    assert follow_up.cancel_requested_at is not None

    async def notices() -> list[str]:
        said = OutboxItem.payload["markdown"].astext
        return list(await db_session.scalars(select(said).where(said.contains("取消了这条任务"))))

    assert len(await notices()) == 1
    # 另一条任务照常另说一声。
    assert await control.cancel(db_session, client, other)
    assert len(await notices()) == 2


async def test_one_limited_turn_queues_only_one_rerun(db_session: AsyncSession) -> None:
    """同一轮的重排做了两遍也只排一轮；重跑的那轮又撞上时照常再排。"""
    _, _, client = await member_client._setup(db_session)
    row, _ = await member_client._create(db_session, client)
    first = await tasks.get(db_session, row.task_id)
    assert await quota.requeue(db_session, first, row, None, utcnow()) is not None
    rerun = await tasks.get(db_session, row.task_id)
    await quota.requeue(db_session, first, row, None, utcnow())
    everything = select(Task.id).order_by(Task.id)
    assert list(await db_session.scalars(everything)) == [first.id, rerun.id]
    assert row.task_id == rerun.id
    assert await quota.requeue(db_session, rerun, row, None, utcnow()) is not None
    assert list(await db_session.scalars(everything)) == [first.id, rerun.id, row.task_id]


@pytest.mark.parametrize("same", [True, False], ids=["same_task", "two_tasks"])
async def test_quoting_from_two_messages_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession, same: bool
) -> None:
    """连发两条都带引用：引用同一条任务只带进来一次；引用两条各带一次，都记着带过。"""
    bot, member, client = await member_client._setup(db_session)
    relay_session_id = uuid.uuid4()
    db_session.add(
        ChatSession(
            bot_id=bot.id,
            session_key="p2p-alice",
            relay_session_id=relay_session_id,
            backend="claude",
        )
    )
    for number in ("1", "2"):
        row, _ = await member_client._create(db_session, client, prompt=f"识别截图 {number}")
        trigger = await db_session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:trigger")
        )
        assert trigger is not None
        trigger.payload = {**trigger.payload, "_feishu_message_id": f"om_{number}"}
    await db_session.commit()

    async def quoted(session: AsyncSession, number: str) -> Any:
        return await recall.recall(
            session,
            bot_id=bot.id,
            chat_id="p2p-alice",
            user_id=member.id,
            parent_id=f"om_{number}",
            session_key="p2p-alice",
            relay_session_id=relay_session_id,
            cipher=Cipher(MASTER),
            base_url="https://coreman.example.com",
            now=utcnow(),
        )

    second = "1" if same else "2"
    async with uncommitted(db_engine) as gate:
        brought = await quoted(gate, "1")
        await gate.flush()
        again, _ = await meanwhile(db_engine, gate, lambda s: quoted(s, second))
    assert "识别截图 1" in brought.text
    if same:
        assert again is None
    else:
        assert "识别截图 2" in again.text
    for number in {"1", second}:
        assert await quoted(db_session, number) is None
