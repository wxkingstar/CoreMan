"""运行时流里的东西怎样到用户眼前：语音听到的话、计划清单、无效的提问。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, ChatLog, InteractionState, OutboxItem
from coreman.core.i18n.messages import msg
from coreman.core.platforms.feishu_media import FeishuMediaFetcher
from coreman.core.wecom.media import Media
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot, user_input

# ---- 语音 ----

VOICE = {"file_key": "file_voice", "message_id": "om_voice", "type": "file"}


class _Transcriber:
    async def transcribe(self, data: bytes, *, filename: str, mime: str) -> str:
        assert data == b"OggS-synthetic"
        return "查一下昨天的订单\n按渠道拆开"


async def _feishu_bot(session: AsyncSession) -> Bot:
    bot, _, cipher = await seed_bot(session)
    bot.platform = "feishu"
    bot.credentials_enc = encrypt_json(
        cipher, {"app_id": "cli_test", "app_secret": "synthetic"}, CREDENTIALS_AAD
    )
    await session.commit()
    return bot


class _WatchesTheCard(FakeRelay):
    """记下请求模型那一刻会话里已经看得到的字。"""

    def __init__(self, engine: AsyncEngine, task_id: int) -> None:
        super().__init__("normal")
        self.engine, self.task_id, self.shown = engine, task_id, ""

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            async with AsyncSession(self.engine) as other:
                self.shown = (await stream_of(other, self.task_id)).pending_text
        return await super()._handle(request)


async def test_feishu_voice_reply_starts_with_what_was_heard(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fetch(_self: object, ref: dict[str, Any], *, filename: str | None = None) -> Media:
        assert ref == VOICE
        return Media(b"OggS-synthetic", "application/octet-stream", "voice.ogg")

    monkeypatch.setattr(FeishuMediaFetcher, "fetch_file", fetch)
    bot = await _feishu_bot(db_session)
    task = await chat_task(db_session, bot, "", parts=[{"type": "audio", "ref": VOICE}])
    relay = _WatchesTheCard(db_engine, task.id)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: relay.client())
    ctx.transcriber = _Transcriber()
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    # 模型拿到的是原样的转写。
    assert user_input(relay.requests[0]) == "查一下昨天的订单\n按渠道拆开"
    stream = await stream_of(db_session, task.id)
    # 听错了一眼看得出来：一行写完（换行压成空格），排在回答前面。
    heard = "<font color='grey'>🎤 识别为：查一下昨天的订单 按渠道拆开</font>\n\n"
    # 模型还没开始答就先写出来，不用等第一个字。
    assert relay.shown.strip() == heard.strip()
    assert stream.pending_text.startswith(heard + "你好，世界")
    assert heard + "你好，世界" in stream.final_text


@pytest.mark.parametrize("message", ["wecom_voice", "feishu_text"])
async def test_only_feishu_voice_repeats_what_was_heard(
    db_engine: AsyncEngine, db_session: AsyncSession, message: str
) -> None:
    """企业微信的语音自己带着转写、会话里看得到；文字消息更不用重复。"""
    if message == "wecom_voice":
        bot, _, _ = await seed_bot(db_session)
        parts = [{"type": "audio", "ref": {}, "transcript": "查一下昨天的订单"}]
    else:
        bot = await _feishu_bot(db_session)
        parts = [{"type": "text", "text": "查一下昨天的订单"}]
    relay = FakeRelay("normal")
    task = await chat_task(db_session, bot, "查一下昨天的订单", parts=parts)
    await run(db_engine, task, relay)
    assert user_input(relay.requests[0]) == "查一下昨天的订单"
    stream = await stream_of(db_session, task.id)
    assert "你好，世界" in stream.final_text and "识别为" not in stream.final_text


# ---- 计划清单 ----


def _plan(*items: tuple[str, str]) -> str:
    listed = [{"text": text, "status": status} for text, status in items]
    return fake_relay._chunk({"role": "assistant", "content": None, "plan": listed})


async def test_plan_reported_by_the_model_is_kept_on_the_stream_for_the_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "planned",
        lambda: [
            _plan(("取数", "in_progress"), ("汇总", "pending")),
            fake_relay._text("取完了"),
            _plan(("取数", "completed"), ("汇总", "in_progress")),
            fake_relay._text("，正在汇总"),
            fake_relay.FINISH,
            fake_relay._chunk(None, usage=fake_relay.USAGE),
            fake_relay.DONE,
        ],
    )
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "出一份报表")
    await run(db_engine, task, FakeRelay("planned"))
    stream = await stream_of(db_session, task.id)
    # 每次整份重发，以最后一份为准；卡片就按这一列画「做到第几步」。
    assert stream.plan == [
        {"text": "取数", "status": "completed"},
        {"text": "汇总", "status": "in_progress"},
    ]
    assert stream.is_complete and "取完了，正在汇总" in stream.final_text


# ---- 无效的提问 ----


@pytest.mark.parametrize("questions", [[], ["用哪个？"]], ids=["empty", "malformed"])
async def test_question_without_content_ends_the_turn_as_failed(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    questions: list[Any],
) -> None:
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "blank_question",
        lambda: [
            fake_relay._text("先确认一下"),
            fake_relay._tool("AskUserQuestion", "t9", json.dumps({"questions": questions})),
            fake_relay.FINISH,
            fake_relay.DONE,
        ],
    )
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "帮我选")
    await run(db_engine, task, FakeRelay("blank_question"))
    # 说清楚这次没问成、换个说法再发，已经写出来的话留着；不发空卡片。
    stream = await stream_of(db_session, task.id)
    assert stream.is_complete and stream.pending_card is None
    assert "先确认一下" + msg("ask_user_invalid") in stream.final_text
    assert "查看实时执行过程" in stream.final_text
    row = await tasks.get(db_session, task.id)
    assert row is not None and (row.status, row.error_code) == ("failed", "ask_user_invalid")
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and (log.status, log.error_code) == ("error", "ask_user_invalid")
    # 会话没有停在等答案：接着发的消息照常回答。
    assert await db_session.scalar(select(InteractionState.id)) is None
    assert await db_session.scalar(select(OutboxItem.id)) is None
    again = await chat_task(db_session, bot, "选 A")
    await run(db_engine, again, FakeRelay("normal"))
    assert "你好，世界" in (await stream_of(db_session, again.id)).final_text
