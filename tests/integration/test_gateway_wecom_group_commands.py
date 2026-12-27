"""企微群里发命令：正文带着「@机器人名」，网关照样认得出「停止」「到哪了」。"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, OutboxItem, Task
from coreman.core.wecom.messages import text_of
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.gateway_wecom.inbound import normalize_frame
from coreman.runtime.gateway_wecom.runner import BotInfo
from tests.integration.worker_helpers import seed_bot


async def _say(session: AsyncSession, bot: Bot, content: str) -> Task | None:
    info = BotInfo(
        id=bot.id,
        bot_key=bot.bot_key,
        name="demo-bot",
        welcome_message=None,
        wecom_bot_id="wx",
        secret="s",
        credentials_fingerprint="f",
    )
    frame = {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": uuid.uuid4().hex},
        "body": {
            "msgid": uuid.uuid4().hex,
            "chattype": "group",
            "chatid": "g1",
            "from": {"userid": "zs"},
            "msgtype": "text",
            "text": {"content": content},
        },
    }
    message = normalize_frame(info, frame, gateway_instance="gw", now=datetime.now(UTC))
    assert message is not None
    task = await enqueue_inbound(session, info, message, lease_generation=1)
    await session.commit()
    return task


async def _running_turn(session: AsyncSession) -> Bot:
    bot, _relay, _cipher = await seed_bot(session)
    first = await _say(session, bot, "@demo-bot 导出上周订单")
    assert first is not None and first.kind == "chat"
    await session.execute(
        update(Task)
        .where(Task.id == first.id)
        .values(status="running", started_at=datetime.now(UTC))
    )
    await session.commit()
    return bot


@pytest.mark.parametrize("text", ["@demo-bot 停止", "@demo-bot\u2005停止", "停止 @demo-bot"])
async def test_a_mentioned_stop_takes_effect_while_a_turn_is_running(
    db_session: AsyncSession, text: str
) -> None:
    bot = await _running_turn(db_session)
    task = await _say(db_session, bot, text)
    assert task is not None
    assert (task.kind, task.lane, task.payload["command"]) == ("command", "fast", "stop")
    assert await db_session.scalar(select(OutboxItem)) is None  # 没有「上一条还在处理」的卡


async def test_a_mentioned_reset_is_a_command(db_session: AsyncSession) -> None:
    bot = await _running_turn(db_session)
    task = await _say(db_session, bot, "@demo-bot 重置")
    assert task is not None and task.payload.get("command") == "reset"


async def test_a_mentioned_progress_question_is_answered_at_once(db_session: AsyncSession) -> None:
    bot = await _running_turn(db_session)
    assert await _say(db_session, bot, "@demo-bot 到哪了") is None  # 不排队
    reply = await db_session.scalar(select(OutboxItem))
    # 企微出站只读 markdown：写到别的字段里，他收到的是一条空消息。
    assert reply is not None and set(reply.payload) == {"markdown"} and reply.payload["markdown"]


@pytest.mark.parametrize("said", ["停止这个活动的投放", "@小王 停止", "到哪了这几个字翻译成英文"])
async def test_an_ordinary_sentence_still_queues_as_a_message(
    db_session: AsyncSession, said: str
) -> None:
    bot = await _running_turn(db_session)
    task = await _say(db_session, bot, f"@demo-bot {said}")
    assert task is not None and task.kind == "chat"
    assert task.payload["message"]["parts"] == [{"type": "text", "text": said}]


async def test_a_single_chat_text_is_left_alone() -> None:
    info = BotInfo(uuid.uuid4(), "b", "demo-bot", None, "wx", "s", "f")
    body = {"msgid": "m", "chattype": "single", "from": {"userid": "zs"}, "msgtype": "text"}
    message = normalize_frame(
        info,
        {"cmd": "aibot_msg_callback", "body": {**body, "text": {"content": "@demo-bot 停止"}}},
        gateway_instance="gw",
        now=datetime.now(UTC),
    )
    assert message is not None and text_of(message) == "@demo-bot 停止"
