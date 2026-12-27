"""卡片点击的回应：同一次点击被两个工作进程各处理一遍只回一份，每一次、每一张卡都有自己的回应。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_assistant_cloud_write_confirm as cloud
from tests.api import test_personal_schedule_api as schedule_api
from tests.api import test_wecom_personal as wecom
from tests.api.test_assistant_cloud_write_confirm import aliyun_mock
from tests.api.test_assistant_cloud_write_confirm import settings as cloud_settings
from tests.api.test_assistant_proxied_writes import LOW, slb_form, writes
from tests.integration.lockstep import at_once
from tests.integration.worker_helpers import build_ctx

# 沿用这个文件的夹具。
__all__ = ["aliyun_mock", "cloud_settings"]


async def updates(session: AsyncSession) -> list[OutboxItem]:
    found = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return list(found)


async def test_a_click_on_an_expired_wecom_schedule_card_is_answered_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, user, task = await wecom.setup(db_session, app)
    response = await client.post(
        schedule_api.URL + "/drafts",
        headers=await schedule_api.auth(app, task, user),
        json=schedule_api.body(run_at=None, cron_expression="0 9 * * 1"),
    )
    assert response.status_code == 200, response.text
    await db_session.execute(
        update(InteractionState).values(expires_at=utcnow() - timedelta(seconds=1))
    )
    await db_session.commit()
    sent = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()[-1]
    card_id = sent.payload["card"]["task_id"]

    class HandledTwice:
        """同一条点击任务同时在两个工作进程手里。"""

        async def run(self, ctx: Any) -> None:
            await at_once(
                db_engine,
                select(InteractionState.id),
                *(CardActionHandler().run(build_ctx(db_engine, ctx.task)) for _ in range(2)),
            )

    monkeypatch.setattr(schedule_api, "CardActionHandler", HandledTwice)
    for clicks in (1, 2):
        # 再点一次是另一个事件，企微那边等着各自的回应。
        result = await schedule_api.wecom_click(
            db_session, db_engine, bot, card_id, "confirm", wecom.SENDER
        )
        assert result == "expired"
        titles = [i.payload["card"]["main_title"]["title"] for i in await updates(db_session)]
        assert titles == ["卡片已过期"] * clicks


@pytest.mark.usefixtures("cloud_settings")
async def test_each_cancelled_cloud_write_card_is_answered_and_resumed_once(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine, aliyun_mock: Any
) -> None:
    """同一位助理先后两轮各有一张确认卡，都取消：两张卡都换掉，两轮都接着往下说。"""
    bot, owner, first = await cloud.owner_present(db_session)
    event = await db_session.get(InboundEvent, first.inbound_event_id)
    assert event is not None
    again = InboundEvent(
        **{
            name: getattr(event, name)
            for name in (
                "bot_id",
                "platform",
                "kind",
                "chat_type",
                "chat_id",
                "sender_platform_user_id",
                "sender_open_id",
                "payload",
                "reply_context",
            )
        },
        platform_msg_id="om_second_turn",
    )
    db_session.add(again)
    await db_session.flush()
    second = Task(
        bot_id=bot.id,
        kind=first.kind,
        lane=first.lane,
        user_id=owner.id,
        session_key=first.session_key,
        payload=dict(first.payload),
        status="running",
        inbound_event_id=again.id,
    )
    db_session.add(second)
    await db_session.commit()

    for turn, body in ((first, LOW), (second, slb_form("8.8.4.4"))):
        staged = await cloud.post(client, app, bot, owner, turn, body)
        assert staged.status_code == 202, staged.text
        assert await cloud.release(app, turn)
        state = await db_session.scalar(
            select(InteractionState).where(InteractionState.scope_key == str(turn.id))
        )
        assert state is not None
        click = await cloud.press(db_session, bot, turn, state.id, "cancel")
        await at_once(
            db_engine,
            select(InteractionState.id).where(InteractionState.id == state.id),
            *(CardActionHandler().run(build_ctx(db_engine, click)) for _ in range(2)),
        )
        assert "取消" in (await cloud.resumed(db_session, state) or "")

    assert writes(aliyun_mock) == []
    assert len(await updates(db_session)) == 2
    resumed = await db_session.scalars(
        select(Task.inbound_event_id)
        .where(Task.dedupe_key.like("cloud-write:%"))
        .order_by(Task.inbound_event_id)
    )
    assert list(resumed) == [event.id, again.id]
