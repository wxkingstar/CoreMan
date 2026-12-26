"""单会话上下文上限：到限后成功收尾滚动 relay 会话，下一轮自动续接；未超限/旧驱动不滚。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import sessions
from coreman.core.db.models import BackgroundRun, Bot, ChatLog, ChatSession
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.settings_store import SettingsStore
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot, turn_block

LIMIT = 40000


async def run(engine: AsyncEngine, task: Any, relay: FakeRelay) -> None:
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await asyncio.wait_for(ChatTaskHandler().run(ctx), 30)
    await ctx.chat_logs.drain(5)


async def set_limit(engine: AsyncEngine, value: int | None) -> None:
    await SettingsStore(make_session_factory(engine)).set("max_context_tokens", value)


async def latest_log(session: AsyncSession, bot: Bot) -> ChatLog:
    row = await session.scalar(
        select(ChatLog).where(ChatLog.bot_id == bot.id).order_by(ChatLog.id.desc()).limit(1)
    )
    assert row is not None
    return row


async def test_context_limit_rolls_over_after_success_and_next_turn_carries_context(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await set_limit(db_engine, LIMIT)
    old_session = uuid.uuid4()
    started_day = date(2026, 12, 25)
    db_session.add(
        ChatSession(
            bot_id=bot.id,
            session_key="zs",
            relay_session_id=old_session,
            backend="claude",
            local_day=started_day,
        )
    )
    await db_session.commit()

    fake = FakeRelay("context_limit")
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    body = fake.requests[0]
    assert body["session_id"] == str(old_session)
    assert body["max_context_tokens"] == LIMIT

    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    assert row.relay_session_id != old_session
    assert row.inherited_from == old_session
    assert row.lineage == [{"id": str(old_session), "backend": "claude"}]
    assert row.backend == "claude"
    # 个人助理主会话的每日换新记号、每日规则不被滚动破坏。
    assert row.local_day == started_day
    # 同底座滚动走 carried_context 原文续接，不必写换底座摘要。
    assert sessions.handoff_target(row) is None

    log = await latest_log(db_session, bot)
    assert msg("context_limit_rollover_notice", "zh") in (log.response_content or "")

    fake2 = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake2)
    body2 = fake2.requests[0]
    assert body2["session_id"] == str(row.relay_session_id)
    assert body2["max_context_tokens"] == LIMIT
    block = turn_block(body2)
    assert "previous_conversation" in block and "第一问" in block
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    assert row.inherited_from is None
    assert row.lineage == [{"id": str(old_session), "backend": "claude"}]


@pytest.mark.parametrize(
    ("scenario", "limit", "expected_sent_limit"),
    [
        # 累加的 prompt_tokens 很大（200000），但单次上下文占用 20000 < 上限：不滚。
        ("context_under_limit", LIMIT, LIMIT),
        # 旧驱动没有 x_context_tokens：不能拿累加的 prompt_tokens 误滚。
        ("context_unreported", LIMIT, LIMIT),
        # 未配置上限：驱动超限也不滚。
        ("context_limit", None, None),
        # 本轮失败：不滚。
        ("context_limit_error", LIMIT, LIMIT),
    ],
)
async def test_context_limit_does_not_roll_when_not_exceeded_configured_or_successful(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    scenario: str,
    limit: int | None,
    expected_sent_limit: int | None,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    if limit is not None:
        await set_limit(db_engine, limit)
    fake = FakeRelay(scenario)
    await run(db_engine, await chat_task(db_session, bot, "问一句"), fake)
    body = fake.requests[0]
    if expected_sent_limit is None:
        assert "max_context_tokens" not in body
    else:
        assert body["max_context_tokens"] == expected_sent_limit

    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    assert row.relay_session_id == uuid.UUID(body["session_id"])
    assert row.inherited_from is None
    assert row.lineage == []
    log = await latest_log(db_session, bot)
    assert msg("context_limit_rollover_notice", "zh") not in (log.response_content or "")


async def test_rollover_context_limit_ignores_stale_session(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    old = uuid.uuid4()
    db_session.add(
        ChatSession(
            bot_id=bot.id,
            session_key="zs",
            relay_session_id=old,
            backend="claude",
        )
    )
    await db_session.commit()
    assert (
        await sessions.rollover_context_limit(
            db_session, bot_id=bot.id, session_key="zs", relay_session_id=uuid.uuid4()
        )
        is False
    )
    assert (
        await sessions.rollover_context_limit(
            db_session, bot_id=bot.id, session_key="zs", relay_session_id=old
        )
        is True
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "zs"), populate_existing=True)
    assert row is not None
    assert row.relay_session_id != old and row.inherited_from == old


async def test_context_limit_does_not_roll_over_while_joined_turn_has_running_background_tasks(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """写进后台进程的一轮（live_joined）还有后台任务在跑：达到上限也不换新会话。"""
    from tests.fakes.fake_relay import DONE, FINISH, USAGE, _chunk, _text
    from tests.integration.test_background_runs import (
        LiveRelay,
        bg_task,
        feishu_bot,
        feishu_task,
        run_chat,
        runtime,
    )

    bot, _ = await feishu_bot(db_session)
    await set_limit(db_engine, LIMIT)
    first = LiveRelay(
        chats=[
            [
                runtime({"background_tasks": [bg_task("a")]}),
                runtime({"background": {"tasks": [bg_task("a")], "deadline": 4102444800}}),
                _text("开工"),
                FINISH,
                _chunk(None, usage=USAGE),
                DONE,
            ]
        ]
    )
    await run_chat(db_engine, await feishu_task(db_session, bot, "开工"), first)
    before = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert before is not None
    old_session = before.relay_session_id

    joined = LiveRelay(
        chats=[
            [
                runtime({"live_joined": {"tasks": [bg_task("a")]}}),
                _text("还在跑"),
                FINISH,
                _chunk(None, usage={**USAGE, "x_context_tokens": 42000}),
                DONE,
            ]
        ]
    )
    await run_chat(db_engine, await feishu_task(db_session, bot, "现在什么进展"), joined)
    [body] = joined.bodies("/v1/chat/completions")
    assert body["live_join"] is True and body["max_context_tokens"] == LIMIT

    row = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert row is not None
    assert row.relay_session_id == old_session
    assert row.inherited_from is None and row.lineage == []
    log = await latest_log(db_session, bot)
    assert msg("context_limit_rollover_notice", "zh") not in (log.response_content or "")


async def test_context_limit_does_not_roll_over_when_turn_enters_background_phase(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """主回合结束时带后台任务进入后台阶段：本轮达到上限也不滚动会话。"""
    from tests.fakes.fake_relay import DONE, FINISH, USAGE, _chunk, _text
    from tests.integration.test_background_runs import (
        LiveRelay,
        bg_task,
        feishu_bot,
        feishu_task,
        run_chat,
        runtime,
    )

    bot, relay = await feishu_bot(db_session)
    await set_limit(db_engine, LIMIT)
    script = [
        runtime({"background_tasks": [bg_task("a")]}),
        _text("已在后台开始 1 项"),
        runtime(
            {
                "background": {
                    "tasks": [bg_task("a")],
                    "deadline": 4102444800,
                }
            }
        ),
        FINISH,
        _chunk(None, usage={**USAGE, "x_context_tokens": 42000}),
        DONE,
    ]
    live = LiveRelay(chats=[script])
    t = await feishu_task(db_session, bot, "帮我跑个后台任务")
    await run_chat(db_engine, t, live)

    [body] = live.bodies("/v1/chat/completions")
    assert body["max_context_tokens"] == LIMIT
    row = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert row is not None and str(row.relay_session_id) == body["session_id"]
    assert row.inherited_from is None and row.lineage == []
    background = await db_session.scalar(select(BackgroundRun))
    assert background is not None and background.state == "running"
    assert str(background.relay_session_id) == body["session_id"]
    log = await latest_log(db_session, bot)
    assert msg("context_limit_rollover_notice", "zh") not in (log.response_content or "")
