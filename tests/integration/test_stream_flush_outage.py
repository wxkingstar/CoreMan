"""回答写到一半数据库断开：那一次写库等库恢复后重写，已经生成的内容不丢，这一轮也不中断。"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams
from coreman.core.db import outage
from coreman.core.db.models import TaskStream
from coreman.core.db.session import make_engine, make_session_factory
from coreman.runtime.worker.stream_writer import StreamWriter
from tests.fakes.db_proxy import database_proxy
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot


async def test_text_written_while_the_database_is_down_is_saved_once_it_is_back(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    migrated_database: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.02)
    monkeypatch.setattr(outage, "_MAX_DELAY", 0.05)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await streams.create(
        db_session,
        task_id=task.id,
        bot_id=bot.id,
        platform=bot.platform,
        stream_id="s1",
        reply_context={},
        lease_generation=1,
        running_since=datetime.now(UTC),
    )
    await db_session.commit()

    async def saved() -> TaskStream:
        async with make_session_factory(db_engine)() as session:
            row = await session.get(TaskStream, task.id)
        assert row is not None
        return row

    async with database_proxy(migrated_database) as proxy:
        engine = make_engine(proxy.url)
        ctx = build_ctx(engine, task)
        attempts = 0

        def connect() -> Any:
            nonlocal attempts
            attempts += 1
            return factory()

        factory = ctx.session_factory
        writer = StreamWriter(dataclasses.replace(ctx, session_factory=connect), min_interval=0.0)
        try:
            writer.add_text("前半段")
            assert await writer.flush()
            before = await saved()
            assert before.pending_text == "前半段"

            await proxy.cut()
            attempts = 0
            writer.add_tool("Bash", "查库存")
            writer.add_text("后半段")
            flushing = asyncio.create_task(writer.flush())
            try:
                async with asyncio.timeout(10):
                    # 断着的时候一直在重试，既不报错也不当成写完了。
                    while attempts < 3:  # noqa: ASYNC110 条件是计数，没有事件可等
                        assert not flushing.done(), "数据库还断着，这次写库就结束了"
                        await asyncio.sleep(0.01)
                await proxy.restore()
                assert await asyncio.wait_for(flushing, 10) is True
            finally:
                flushing.cancel()
                await asyncio.gather(flushing, return_exceptions=True)
            after = await saved()
            assert after.pending_text == "前半段\n\n后半段"
            assert "查库存" in after.thinking_md
            # 网关按版本号发现新内容：重写成功只算一次更新。
            assert after.version == before.version + 1

            # 恢复之后照常往下写。
            writer.add_text("，完")
            assert await writer.flush()
            assert (await saved()).pending_text == "前半段\n\n后半段，完"
        finally:
            await engine.dispose()
