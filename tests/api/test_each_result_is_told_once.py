"""结果各说一次：同一次点击、同一个任务被处理两遍只发一份；换一张卡、换一个任务，两份都要发到。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    CronJob,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import permissions
from coreman.core.reminders import handle_request
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.api import test_feishu_card_outcomes as outcomes
from tests.api import test_feishu_group_docs as feishu_docs
from tests.api import test_feishu_group_write as feishu_write
from tests.api import test_personal_schedules as schedules
from tests.api import test_self_reminders as reminders
from tests.api import test_systems_catalog_member as member_writes
from tests.api.test_feishu_card_outcomes import feishu
from tests.api.test_feishu_personal import URL, headers, rpc, value
from tests.api.test_feishu_personal_cards import prepare as authorization_card
from tests.api.test_systems_catalog_member import fake as member_system
from tests.api.test_systems_catalog_member import fresh_caches
from tests.integration import test_cron_handler as cron
from tests.integration import test_rate_limit_switch as switching
from tests.integration.test_rate_limit_switch import _skip_memory_transfer
from tests.integration.worker_helpers import build_ctx, seed_bot

# 沿用这几个文件的夹具。
__all__ = ["_skip_memory_transfer", "feishu", "fresh_caches", "member_system"]


async def pending(session: AsyncSession) -> list[uuid.UUID]:
    """还没点的确认卡，按发出的先后。"""
    rows = await session.scalars(
        select(InteractionState.id)
        .where(InteractionState.status == "open")
        .order_by(InteractionState.created_at)
    )
    return list(rows)


async def sent(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
    )
    return [str(row.payload.get("markdown")) for row in rows]


async def test_two_document_writes_in_one_group_each_get_their_result(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task = await feishu_docs.group(db_session, app, "写到那篇文档")
    await feishu_write.connected(db_session, app, bot, user)
    with respx.mock as mock:
        route = feishu_write.append(mock)
        for line in ("第一段", "第二段"):
            blocks = [{"type": "text", "text": line}]
            out = await feishu_write.call(
                client,
                app,
                task,
                "feishu_append_document",
                {**feishu_write.BLOCKS, "blocks": blocks},
            )
            assert out["status"] == "pending_confirmation"
        for state_id in await pending(db_session):
            pressed = await feishu_write.press(db_session, bot, task, state_id)
            assert await outcomes.press(db_engine, db_session, pressed) == "feishu_group_write_done"
    assert route.call_count == 2
    cards = await outcomes.updates(db_session)
    assert ["已确认并执行" in card for card in cards] == [True, True]


@pytest.mark.usefixtures("fresh_caches")
@pytest.mark.parametrize(
    ("expired", "result", "shown"),
    [(False, "member_write_ok", "已完成"), (True, "expired", "过期")],
    ids=["confirmed", "expired"],
)
async def test_two_member_writes_in_one_chat_each_get_their_result(
    app: Any,
    db_session: AsyncSession,
    member_system: Any,  # noqa: F811
    expired: bool,
    result: str,
    shown: str,
) -> None:
    bot, _, _, access = await member_writes.setup(db_session)
    confirmations = []
    async with member_writes.agent(app, access) as mine:
        for sku in ("SKU-1", "SKU-2"):
            body = {"sku": sku, "quantity": 3}
            arguments = {"system": "stock", "operation_id": "createDraft", "body": body}
            out = await member_writes.call(mine, "systems_call", arguments)
            confirmations.append(out["confirmation_id"])
    if expired:
        for state in await db_session.scalars(select(InteractionState)):
            state.expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
    for confirmation in confirmations:
        assert await member_writes.click(app, db_session, bot, confirmation, "confirm") == result
    cards = await outcomes.updates(db_session)
    assert [shown in card for card in cards] == [True, True]
    posted = [r.method for r in member_system.requests].count("POST")
    assert posted == (0 if expired else 2)


async def test_two_schedule_cards_in_one_chat_each_get_their_result(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, user, task, _ = await schedules.propose(client, app, db_session, name="早报")
    second = {"name": "晚报", "prompt": "总结今天", "cron_expression": "0 18 * * *"}
    auth = await headers(app, task, user)
    out = value(await client.post(URL, headers=auth, json=rpc("schedule_propose", second)))
    assert out["status"] == "awaiting_confirmation"
    for state_id in await pending(db_session):
        pressed = await schedules.click(db_session, bot, task, "confirm", state_id)
        done = await outcomes.press(db_engine, db_session, pressed)
        assert done == "personal_schedule_created"
    cards = await outcomes.updates(db_session)
    assert ["早报" in cards[0], "晚报" in cards[1]] == [True, True] and len(cards) == 2


async def test_a_click_on_an_expired_schedule_card_is_answered_once_per_click(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """过期卡片每点一次都说明没有创建；同一次点击被处理两遍，不多改一次卡片。"""
    bot, _, task, _ = await schedules.propose(client, app, db_session)
    state = await db_session.scalar(select(InteractionState))
    assert state is not None
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()

    pressed = await schedules.click(db_session, bot, task, "confirm", state.id)
    assert await outcomes.press(db_engine, db_session, pressed) == "expired"
    pressed.status = "running"
    await db_session.commit()
    assert await outcomes.press(db_engine, db_session, pressed) == "expired"
    assert len(await outcomes.updates(db_session)) == 1

    again = await schedules.click(db_session, bot, task, "confirm", state.id)
    assert await outcomes.press(db_engine, db_session, again) == "expired"
    cards = await outcomes.updates(db_session)
    assert ["没有创建定时任务" in card for card in cards] == [True, True]
    assert await db_session.scalar(select(CronJob)) is None


async def test_a_failed_authorization_click_is_answered_once_and_again_when_retried(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    feishu: respx.MockRouter,  # noqa: F811
) -> None:
    """同一次点击处理两遍，只改一次卡片；人再点一次，要再给一次答复。"""
    bot, _, _, event, task, _ = await authorization_card(db_session, app, db_engine)
    feishu.get(f"{outcomes.OPEN}/application/v6/applications/{outcomes.APP}").respond(
        json=outcomes.app_detail(*permissions.MESSAGE_SCOPES)
    )

    async def handled(click: InboundEvent) -> None:
        run = Task(
            bot_id=bot.id,
            kind="card_action",
            lane="fast",
            payload=task.payload,
            session_key=task.session_key,
            inbound_event_id=click.id,
            status="running",
        )
        db_session.add(run)
        await db_session.commit()
        done = await outcomes.press(db_engine, db_session, run)
        assert done == "personal_authorization_unavailable"

    await handled(event)
    await handled(event)
    assert len(await outcomes.updates(db_session)) == 1
    copied = {
        name: getattr(event, name)
        for name in (
            "bot_id",
            "platform",
            "kind",
            "chat_type",
            "chat_id",
            "sender_platform_user_id",
            "sender_open_id",
            "reply_context",
            "payload",
        )
    }
    retried = InboundEvent(**copied, platform_msg_id=str(uuid.uuid4()))
    db_session.add(retried)
    await db_session.flush()
    await handled(retried)
    assert len(await outcomes.updates(db_session)) == 2


async def test_a_runtime_switch_is_reported_once_per_switch(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """同一个切换任务被重新领走再跑一遍，群里不多说一句；之后再切一次，仍要说结果。"""
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    idle = await switching._second_relay(db_session)
    creator = await switching._creator_identity(db_session, bot)

    async def ask() -> Task:
        state = InteractionState(
            bot_id=bot.id,
            kind="relay_switch",
            scope_key=f"scope:{uuid.uuid4()}",
            state={},
            status="submitted",
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
        db_session.add(state)
        await db_session.flush()
        return await switching._switch_task(
            db_session, bot, state, user_id=creator.id, target_id=idle.id
        )

    first = await ask()
    await RelaySwitchHandler().run(build_ctx(db_engine, first))
    again = await db_session.get(Task, first.id, populate_existing=True)
    assert again is not None and again.status == "succeeded"
    again.status = "running"
    await db_session.commit()
    await RelaySwitchHandler().run(build_ctx(db_engine, again))
    assert len(await sent(db_session)) == 1
    await db_session.refresh(bot)
    assert bot.relay_server_id == idle.id

    await RelaySwitchHandler().run(build_ctx(db_engine, await ask()))
    assert len(await sent(db_session)) == 2


async def test_two_reminders_are_both_delivered(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """同一个人设的两条提醒各发一条；同一条被处理两遍不重复发。"""
    await reminders.confirmed(db_session, app)
    origin = await db_session.scalar(select(Task))
    assert origin is not None
    origin.status = "running"
    for words in ("三分钟后提醒我喝水", "确认提醒"):
        await reminders.set_text(db_session, origin, words)
        assert await handle_request(db_session, origin, app.state.cipher)
    origin.status = "succeeded"
    await db_session.commit()
    due = max(await db_session.scalars(select(CronJob.run_at)))
    assert await run_tick(make_session_factory(db_engine), due) == 2
    await db_session.commit()
    for _ in range(2):
        ctx = build_ctx(db_engine, await cron.claim(db_session))
        await CronRunHandler().run(ctx)
        await CronRunHandler().run(ctx)
    assert sorted(await sent(db_session)) == ["提醒：喝水", "提醒：检查接口"]
