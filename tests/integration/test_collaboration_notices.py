"""协作与求助发到群里的话：从按钮点出来的一轮也发得出去，停下的原因写中文。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import bot_collaboration, human_collaboration
from coreman.core.db.models import BotAllowedUser, InboundEvent, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_feishu.transport import FeishuTransport
from tests.integration import test_bot_collaboration, test_human_collaboration


async def _clicked(session: AsyncSession, task: Task) -> None:
    """群里点了卡片上的回复按钮引出的一轮：网关给的消息编号就是这个形状。"""
    event = await session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    event.platform_msg_id = "action:om_card:row1"
    event.reply_context = {**event.reply_context, "message_id": "om_card"}
    await session.commit()


class Client:
    def __init__(self) -> None:
        self.paths: list[str] = []

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.paths.append(path)
        return {"data": {"message_id": "om_sent"}}


async def _send(engine: AsyncEngine, bot_id: Any) -> Client:
    async def leased() -> None:
        return None

    client = Client()
    transport = FeishuTransport(
        make_session_factory(engine),
        client,  # type: ignore[arg-type]
        bot_id=bot_id,
        instance_id="t",
        generation=1,
        lease_fence=leased,
    )
    assert await transport.consume_one()
    return client


async def test_a_question_asked_from_a_button_click_reaches_the_colleague(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, origin, helper, _, task = await test_human_collaboration.setup(db_session)
    await _clicked(db_session, task)
    row = await test_human_collaboration.register(db_session, task, origin, helper)
    await human_collaboration.send_ask(db_session, row)
    await db_session.commit()
    client = await _send(db_engine, bot.id)
    item = await db_session.get(OutboxItem, row.request_outbox_id, populate_existing=True)
    assert item is not None
    assert (item.status, item.last_error) == ("sent", None)
    # 回复在被点的那张卡片下面。
    assert any("om_card" in path for path in client.paths)


async def test_the_stop_notice_gives_the_reason_in_chinese(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    a, b, _, _, _, row = await test_bot_collaboration.setup(db_session)
    db_session.add(BotAllowedUser(bot_id=b.id, user_id=b.created_by))
    await db_session.commit()
    await bot_collaboration.tick(db_session, datetime.now(UTC))
    await db_session.commit()
    await _send(db_engine, a.id)
    item = await db_session.scalar(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
        .execution_options(populate_existing=True)
    )
    assert item is not None
    assert item.payload["text"].startswith(
        "本次协作已停止：提问人不在参与协作的 AI 员工的可用名单里。"
    )
    assert (item.status, item.last_error) == ("sent", None)
