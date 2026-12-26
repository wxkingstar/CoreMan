"""消息收下之后、开轮之前管理员改了员工的配置：这一轮等他存完，按新配置派。"""

from __future__ import annotations

import asyncio

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _held_up_by(engine: AsyncEngine, blocker: int, turn: asyncio.Task[None]) -> None:
    """等到有连接停在 `blocker` 那个连接的锁上；这一轮先跑完了说明它没等，直接失败。"""
    async with make_session_factory(engine)() as probe:
        while not await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND :blocker = ANY(pg_blocking_pids(pid))"
            ),
            {"blocker": blocker},
        ):
            await probe.rollback()
            assert not turn.done(), "没等管理员存完就开轮了"
            await asyncio.sleep(0.01)


async def test_a_change_saved_while_the_turn_is_opening_applies_to_this_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    assert bot.model != "vllm/claude-opus-4-6"
    task = await chat_task(db_session, bot, "你好")
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: relay.client())

    async with asyncio.timeout(15), make_session_factory(db_engine)() as admin:
        # 改好了还没提交：收消息那一步读到的仍是旧配置，开轮要锁这位员工时停下来等。
        await admin.execute(
            update(Bot)
            .where(Bot.id == bot.id)
            .values(model="vllm/claude-opus-4-6", merged_system_prompt="你是客服")
        )
        saving = await admin.scalar(text("SELECT pg_backend_pid()"))
        turn = asyncio.create_task(ChatTaskHandler().run(ctx))
        try:
            await _held_up_by(db_engine, saving, turn)
            assert relay.requests == []
            await admin.commit()
            await turn
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
    await ctx.chat_logs.drain(5)

    (body,) = relay.requests
    assert body["model"] == "vllm/claude-opus-4-6"
    system = body["messages"][0]["content"]
    assert "你是客服" in system and "你是销售" not in system
