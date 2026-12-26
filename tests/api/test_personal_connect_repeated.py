"""「连接飞书」「连接企业微信」那一轮或点卡片的处理重做一遍：卡片只发一张，再说一次才有新的。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Bot, InboundEvent, OutboxItem, Task, TaskStream
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat import personal, wecom_personal
from tests.api import test_feishu_personal as feishu
from tests.api import test_feishu_personal_worker as feishu_turns
from tests.api import test_wecom_personal_worker as wecom_turns
from tests.integration.worker_helpers import build_ctx


async def _claim(session: AsyncSession, task: Task, lane: str = "normal") -> Task:
    claimed = await tasks.claim(session, lane=lane, instance_id="worker-test")
    await session.commit()
    assert claimed is not None and claimed.id == task.id
    return claimed


async def _redo(session: AsyncSession, task: Task, lane: str = "normal") -> Task:
    """处理到一半断了，放回队列又被认领。"""
    await session.refresh(task)
    task.status, task.finished_at = "queued", None
    await session.execute(delete(TaskStream).where(TaskStream.task_id == task.id))
    await session.commit()
    return await _claim(session, task, lane)


async def _say_again(session: AsyncSession, task: Task) -> Task:
    """同一个人在同一个私聊里把同样的话又发了一遍。"""
    said = await session.get(InboundEvent, task.inbound_event_id)
    assert said is not None
    message_id = f"m-{uuid.uuid4()}"
    columns = ("bot_id", "platform", "kind", "chat_type", "chat_id")
    event = InboundEvent(
        **{name: getattr(said, name) for name in columns},
        platform_msg_id=message_id,
        sender_platform_user_id=said.sender_platform_user_id,
        sender_open_id=said.sender_open_id,
        payload={**said.payload, "message_id": message_id},
        reply_context=said.reply_context,
    )
    session.add(event)
    await session.flush()
    new = await tasks.enqueue(
        session,
        NewTask(
            bot_id=task.bot_id,
            kind="chat",
            payload={**task.payload, "message": event.payload},
            session_key=task.session_key,
            inbound_event_id=event.id,
        ),
    )
    await session.commit()
    assert new is not None
    return await _claim(session, new)


async def _cards(session: AsyncSession, kind: str = "send") -> list[OutboxItem]:
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == kind).order_by(OutboxItem.id)
    )
    return list(items)


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_the_choice_card_is_sent_once_each_time_it_is_asked_for(
    db_session: AsyncSession, app: Any, db_engine: AsyncEngine, platform: str
) -> None:
    connect: Any
    if platform == "feishu":
        bot, _, task = await feishu.setup(db_session, app)
        intake_for, connect, words = feishu_turns.intake_for, personal.intercept, "连接飞书"
    else:
        bot, user, task = await wecom_turns.setup(db_session, app)
        await wecom_turns.supported(db_session, bot)
        await wecom_turns.bind(db_session, app, user)
        intake_for, connect = wecom_turns.intake_for, wecom_personal.intercept
        words = "连接企业微信"

    async def handle(turn: Task) -> None:
        intake = await intake_for(db_session, bot, turn, words)
        assert await connect(db_session, build_ctx(db_engine, turn), intake)
        await db_session.commit()

    await handle(task)
    await handle(await _redo(db_session, task))
    [card] = await _cards(db_session)
    assert str(task.id) in card.payload["card"]["task_id"]

    second = await _say_again(db_session, task)
    await handle(second)
    _, card = await _cards(db_session)
    assert str(second.id) in card.payload["card"]["task_id"]


async def test_a_choice_changes_the_card_once_for_each_click(
    db_session: AsyncSession, app: Any, db_engine: AsyncEngine
) -> None:
    bot: Bot
    bot, _, _, _ = await wecom_turns.connect(db_session, app, db_engine)
    card_id = await wecom_turns.card_id(db_session)
    for clicks, level in ((1, "readonly"), (2, "all")):
        await wecom_turns.click(db_session, db_engine, bot, card_id, level=level)
        click = await db_session.scalar(
            select(Task).where(Task.kind == "card_action").order_by(Task.id.desc()).limit(1)
        )
        assert click is not None
        again = await _redo(db_session, click, "fast")
        await CardActionHandler().run(build_ctx(db_engine, again))
        await db_session.refresh(again)
        assert again.result == {"card": "wecom_personal_connected"}
        assert len(await _cards(db_session, "card_update")) == clicks
