"""AI 员工互相求助：两件事撞在同一刻、或同一步来第二次时，只登记一次、只发一条。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import bot_collaboration as service
from coreman.core.chat import collaboration_setup
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotCollaboration,
    BotCollaborationRoute,
    OutboxItem,
    Task,
    User,
)
from tests.integration.test_background_phase_repeats import Step, beside, meet
from tests.integration.test_bot_collaboration import setup
from tests.integration.test_chat_handler import chat_task


@pytest.fixture(autouse=True)
def _peer_is_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """伙伴在不在群里、运行时能不能用要问飞书和节点：一律算在。"""
    monkeypatch.setattr(collaboration_setup, "check_current_group", AsyncMock())
    monkeypatch.setattr(collaboration_setup, "available", AsyncMock(return_value=True))
    monkeypatch.setattr(collaboration_setup, "begin_runtime", AsyncMock())


def asking(task: Task, actor: User) -> Step:
    async def step(session: AsyncSession) -> BotCollaboration:
        return await service.request_help(
            session,
            task_id=task.id,
            actor=str(actor.id),
            target_key="helper",
            question="库存多少?",
            cipher=Cipher(b"t" * 32),
        )

    return step


def closing(row: BotCollaboration, status: str) -> Step:
    async def step(session: AsyncSession) -> None:
        held = await session.get(BotCollaboration, row.id)
        assert held is not None
        await service.close(session, held, status, f"原因：{status}")

    return step


async def another(session: AsyncSession, bot: Bot, row: BotCollaboration) -> BotCollaboration:
    """同一个群里另一轮对话的求助。"""
    task = await chat_task(
        session, bot, "再问一件", sender="human-id", chat_type="group", chat_id="group"
    )
    twin = BotCollaboration(
        route_id=row.route_id,
        source_task_id=task.id,
        origin_user_id=row.origin_user_id,
        origin_platform_user_id=row.origin_platform_user_id,
        source_session_key=row.source_session_key,
        source_relay_session_id=row.source_relay_session_id,
        source_relay_id=row.source_relay_id,
        question="在哪个仓?",
        status="requested",
        expires_at=row.expires_at,
    )
    session.add(twin)
    await session.commit()
    return twin


async def sent(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).order_by(OutboxItem.id)))


async def count(session: AsyncSession, model: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_two_first_questions_to_the_same_peer_are_both_registered(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一位员工的两轮对话同时第一次问同一位伙伴：两件都登记上，伙伴关系只建一份。"""
    a, _, actor, _, task, _ = await setup(db_session)
    await db_session.execute(delete(BotCollaboration))
    await db_session.execute(delete(BotCollaborationRoute))
    await db_session.commit()
    other = await chat_task(
        db_session, a, "再问一件", sender="human-id", chat_type="group", chat_id="group"
    )
    await meet(db_engine, asking(task, actor), asking(other, actor))
    rows = list(await db_session.scalars(select(BotCollaboration)))
    assert {row.source_task_id for row in rows} == {task.id, other.id}
    assert len({row.route_id for row in rows}) == 1
    assert await count(db_session, BotCollaborationRoute) == 1


async def test_a_turn_being_stopped_cannot_ask_for_help(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, _, actor, _, task, _ = await setup(db_session)
    await db_session.execute(delete(BotCollaboration))
    await db_session.commit()
    with pytest.raises(ValueError, match="task cannot delegate"):
        await meet(
            db_engine,
            lambda session: tasks.request_cancel(session, task.id, "user_stop"),
            asking(task, actor),
        )
    assert await count(db_session, BotCollaboration) == 0


async def test_question_and_answer_are_each_sent_once(db_session: AsyncSession) -> None:
    a, _, _, route, _, row = await setup(db_session)
    twin = await another(db_session, a, row)
    for item in (row, row, twin):
        await service.send_message(db_session, item, route)
    for item in (row, twin):
        request = await db_session.get(OutboxItem, item.request_outbox_id)
        assert request is not None
        request.payload = {**request.payload, "_feishu_message_id": f"om_{item.question}"}
        item.response = f"答：{item.question}"
    await db_session.flush()
    for item in (row, row, twin):
        await service.send_message(db_session, item, route, response=True)
    await db_session.commit()
    assert [(i.bot_id, i.payload["markdown"]) for i in await sent(db_session)] == [
        (route.source_bot_id, "库存多少?"),
        (route.source_bot_id, "在哪个仓?"),
        (route.target_bot_id, "答：库存多少?"),
        (route.target_bot_id, "答：在哪个仓?"),
    ]


async def test_closing_a_request_from_two_places_tells_the_group_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    a, _, _, _, _, row = await setup(db_session)
    twin = await another(db_session, a, row)
    await meet(db_engine, closing(row, "cancelled"), closing(row, "failed"))
    assert len(await sent(db_session)) == 1
    # 另一件求助停掉时照样说。
    await closing(twin, "cancelled")(db_session)
    await db_session.commit()
    assert len(await sent(db_session)) == 2


async def test_the_patrol_skips_a_request_being_closed_and_handles_the_rest(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    a, _, _, _, _, row = await setup(db_session)
    row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    twin = await another(db_session, a, row)
    await beside(
        db_engine,
        closing(row, "cancelled"),
        lambda session: service.tick(session, datetime.now(UTC)),
    )
    await db_session.refresh(row)
    await db_session.refresh(twin)
    assert (row.status, twin.status) == ("cancelled", "timed_out")
    assert len(await sent(db_session)) == 2
