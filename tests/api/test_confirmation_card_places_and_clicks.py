"""确认卡：任务上写清卡会发到哪里；定时任务的卡只有发起人本人点了才算，群里人人看得到也一样。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from coreman.core import personal_schedules as schedules
from coreman.core.db.models import CronJob, InboundEvent, InteractionState, OutboxItem, WorkTask
from coreman.runtime.worker.chat import work
from tests.api.test_personal_schedule_api import URL, auth, body, colleague, wecom_click
from tests.api.test_systems_work_writes import _card, _work
from tests.api.test_systems_write_confirm import draft, fake, release, stage  # noqa: F401
from tests.api.test_wecom_personal import SENDER
from tests.api.test_wecom_personal import setup as wecom_setup
from tests.integration.test_chat_handler import chat_task

# ---- 任务停在等写操作的确认卡 -----------------------------------------------------------


WHERE = {
    "this group": "卡会发在群里，",
    "task group": "卡会由调度员发在任务群里 @ 他，",
    "dispatcher chat": "卡会由调度员私聊发给他，",
}


@pytest.mark.parametrize("place", list(WHERE))
async def test_the_task_says_where_the_confirmation_card_goes(
    client: Any,
    app: Any,
    db_session: Any,
    fake: Any,  # noqa: F811
    place: str,
) -> None:
    """任务上写的去处和卡真正发到的地方一致，他照着找得到。"""
    bot, lead, user, task, _, row = await _work(db_session, app, group=place != "dispatcher chat")
    if place == "this group":
        # 这一轮的回复就发在群里。
        event = await db_session.get(InboundEvent, task.inbound_event_id)
        event.chat_type, event.chat_id = "group", "oc_group"
        await db_session.commit()
    (out,) = await stage(client, app, task, user, draft("SKU-1"))
    assert out["status"] == "pending_confirmation"
    async with app.state.session_factory() as session:
        await work.settle_turn(
            session,
            code=row.code,
            bot_id=bot.id,
            chat_task_id=task.id,
            body="提交了，等他确认。",
            log_status="success",
            error_message=None,
            base_url="https://coreman.example.com",
        )
        await session.commit()
    row = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert row.status == "waiting" and row.waiting_on["write_card"]
    assert WHERE[place] in row.waiting_on["human_text"]

    assert await release(app, task)
    card = await _card(db_session)
    if place == "dispatcher chat":
        assert card.bot_id == lead.id and card.target["user_id"] == "human"
    else:
        assert card.bot_id == (bot.id if place == "this group" else lead.id)
        assert card.target["chat_id"] == "oc_group"


# ---- 企微的定时任务确认卡 ---------------------------------------------------------------


async def _drafted(client: Any, app: Any, db_session: Any, chat_type: str) -> tuple[Any, ...]:
    """发起人在这个会话里让员工建一个定时任务，确认卡已经发出；返回卡片编号等。"""
    bot, user, task = await wecom_setup(db_session, app, chat_type=chat_type)
    response = await client.post(
        URL + "/drafts",
        headers=await auth(app, task, user),
        json=body(run_at=None, cron_expression="0 9 * * 1"),
    )
    assert response.status_code == 200, response.text
    card = await db_session.scalar(select(OutboxItem).order_by(OutboxItem.id.desc()).limit(1))
    state = await db_session.scalar(select(InteractionState))
    return bot, user, state, card.payload["card"]["task_id"]


@pytest.mark.parametrize("chat_type", ["group", "single"])
async def test_a_registered_colleague_cannot_confirm_someone_elses_schedule(
    client: Any, app: Any, db_session: Any, db_engine: Any, chat_type: str
) -> None:
    """另一位登记过的同事点了发起人的确认卡：不建定时任务，卡片留着，本人照样能点。"""
    bot, user, state, card_id = await _drafted(client, app, db_session, chat_type)
    other = await colleague(db_session, bot, platform="wecom")
    chat_id = "group-1" if chat_type == "group" else None

    async def click(who: str) -> str:
        return await wecom_click(
            db_session, db_engine, bot, card_id, "confirm", who, chat_id=chat_id
        )

    assert await click(f"p-{other.login_name}") == "ignored"
    assert await db_session.scalar(select(CronJob)) is None
    updated = select(OutboxItem.id).where(OutboxItem.kind == "card_update")
    assert await db_session.scalar(updated) is None
    await db_session.refresh(state)
    assert state.status == "open"

    assert await click(SENDER) == "personal_schedule_created"
    job = await db_session.scalar(select(CronJob))
    assert job.created_by == user.id


async def test_a_card_only_confirms_the_draft_it_was_sent_for(
    client: Any, app: Any, db_session: Any, db_engine: Any
) -> None:
    """卡片编号里写的草稿不是这次对话里的：点的人虽是这次对话的本人，也不能确认别人的草稿。"""
    bot, _, state, _ = await _drafted(client, app, db_session, "group")
    other = await colleague(db_session, bot, platform="wecom")
    who = f"p-{other.login_name}"
    asked = await chat_task(
        db_session, bot, "也帮我建一个", sender=who, chat_type="group", chat_id="group-1"
    )
    event = await db_session.get(InboundEvent, asked.inbound_event_id)
    raw = {"chattype": "group", "chatid": "group-1", "from": {"userid": who}}
    event.payload = {**event.payload, "raw": {"cmd": "aibot_msg_callback", "body": raw}}
    await db_session.commit()
    mixed = schedules.wecom_card_task_id(asked.id, state.id)
    result = await wecom_click(db_session, db_engine, bot, mixed, "confirm", who, chat_id="group-1")
    assert result == "ignored" and await db_session.scalar(select(CronJob)) is None
    await db_session.refresh(state)
    assert state.status == "open"
