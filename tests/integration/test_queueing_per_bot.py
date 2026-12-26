"""同一个群里有几个机器人：排队只看自己手上的事，别的机器人在忙不影响它。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import busy_choice
from coreman.core.db.models import Bot, OutboxItem, Task
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from tests.integration.worker_helpers import seed_bot

GROUP = "oc_group"


async def _two_bots(session: AsyncSession) -> tuple[Bot, Bot]:
    first, relay, _ = await seed_bot(session)
    first.platform = "feishu"
    second = Bot(
        bot_key="demo-bot",
        platform="feishu",
        name="demo-bot",
        created_by=first.created_by,
        relay_server_id=relay.id,
        model=first.model,
        working_dir="/data/demo-bot",
        credentials_enc=first.credentials_enc,
    )
    session.add(second)
    await session.commit()
    return first, second


async def _ask(session: AsyncSession, bot: Bot, text: str, *, user: str = "zs") -> Task:
    """群里 @ 这个机器人说一句。"""
    mid = f"om_{uuid.uuid4().hex}"
    message = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type="group",
        chat_id=GROUP,
        sender={"platform_user_id": user},
        message_id=mid,
        mentions_bot=True,
        parts=[{"type": "text", "text": text}],
        reply_context={"chat_id": GROUP, "chat_type": "group", "message_id": mid},
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    return task


async def _sent(session: AsyncSession, bot: Bot) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.bot_id == bot.id).order_by(OutboxItem.id)
    )
    return list(rows)


async def test_another_bot_working_for_the_same_person_does_not_hold_this_one_up(
    db_session: AsyncSession,
) -> None:
    busy, idle = await _two_bots(db_session)
    working = await _ask(db_session, busy, "导出全年订单")
    await db_session.execute(update(Task).where(Task.id == working.id).values(status="running"))
    await db_session.commit()

    fresh = await _ask(db_session, idle, "查一下库存")
    # 两个机器人在群里的会话键相同，只能靠机器人区分。
    assert fresh.session_key == working.session_key
    assert not fresh.payload.get("serialize_session")
    assert await _sent(db_session, idle) == []

    # 再找正忙的那个：照旧排队并给选择卡。
    follow_up = await _ask(db_session, busy, "再加上退货")
    assert follow_up.payload["serialize_session"] is True
    [offer] = await _sent(db_session, busy)
    assert offer.payload["card"]["task_id"] == busy_choice.card_task_id(follow_up.id)
    assert await _sent(db_session, idle) == []

    # 那边已经有一条在等他选，不顶替这边的：这边上一条也没做完时，照样给自己的选择卡。
    here_too = await _ask(db_session, idle, "按仓库分开")
    assert here_too.payload["serialize_session"] is True
    [own_offer] = await _sent(db_session, idle)
    assert own_offer.payload["card"]["task_id"] == busy_choice.card_task_id(here_too.id)


async def test_a_question_waiting_at_another_bot_is_not_answered_by_this_message(
    db_session: AsyncSession,
) -> None:
    """那边问着「这条还要不要做」：在这边说话不算回答，那条继续等他选。"""
    asking, other = await _two_bots(db_session)
    held = await _ask(db_session, asking, "导出全年订单")
    held.payload = {**held.payload, "stale_hold": "true"}
    await db_session.commit()

    fresh = await _ask(db_session, other, "查一下库存")
    assert not fresh.payload.get("serialize_session")
    await db_session.refresh(held)
    assert held.payload["stale_hold"] == "true" and "stale_confirmed" not in held.payload

    # 在问他的那个机器人这里再说一句，才算回答。
    await _ask(db_session, asking, "要的，继续")
    await db_session.refresh(held)
    assert "stale_hold" not in held.payload and held.payload["stale_confirmed"] is True


async def test_another_bot_working_for_someone_else_does_not_hold_this_one_up(
    db_session: AsyncSession,
) -> None:
    busy, idle = await _two_bots(db_session)
    await _ask(db_session, busy, "导出全年订单", user="ls")

    fresh = await _ask(db_session, idle, "查一下库存")
    assert not fresh.payload.get("serialize_session")
    assert await _sent(db_session, idle) == []

    queued = await _ask(db_session, busy, "查一下库存")
    assert queued.payload["serialize_session"] is True
    assert len(await _sent(db_session, busy)) == 1
