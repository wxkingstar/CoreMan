"""后台推送重来一遍：收尾只有一条，提交后断线重排不会发两条；前后几段、别的任务各发各的。"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import exc, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams
from coreman.core.db import outage
from coreman.core.db.models import Bot, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.runtime.gateway_wecom.pusher import StreamPusher
from coreman.runtime.worker.background import TimeoutSupervisor
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.replies import open_stream
from coreman.runtime.worker.stream_writer import StreamWriter
from tests.integration.test_background_push import FAST
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot


async def switched(
    engine: AsyncEngine, session: AsyncSession, bot: Bot, text: str
) -> tuple[TaskContext, TimeoutSupervisor]:
    """一轮已经转到后台、终稿是 `text` 的对话。"""
    ctx = build_ctx(engine, await chat_task(session, bot, text))
    async with make_session_factory(engine)() as opened:
        await open_stream(opened, ctx, reply_context={"req_id": "r", "chat_id": "zs"})
        await streams.update(opened, ctx.task.id, final_text=text)
        await opened.commit()
    supervisor = TimeoutSupervisor(
        ctx, StreamWriter(ctx), agent_timeout=1, timing=FAST, session_url="u", chat_id="zs"
    )
    supervisor.start_proactive(0)
    return ctx, supervisor


async def pushed(session: AsyncSession) -> list[tuple[int, str]]:
    """依次推出去的（任务编号，正文）。"""
    rows = await session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    return [(int(row.dedupe_key.split(":")[0]), row.payload["markdown"]) for row in rows]


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("gateway_first", [True, False])
async def test_the_final_text_goes_out_once_whoever_sends_it_first(
    db_engine: AsyncEngine, db_session: AsyncSession, gateway_first: bool, success: bool
) -> None:
    """网关发现流断了会自己补发终稿，worker 收尾也推：两边都做只有一条，下一轮照样有自己的。"""
    bot, _, _ = await seed_bot(db_session)
    gateway = StreamPusher(cast(Any, SimpleNamespace(bot=SimpleNamespace(bot_key=bot.bot_key))))
    expected = []
    for text in ("第一轮的结论", "第二轮的结论"):
        ctx, supervisor = await switched(db_engine, db_session, bot, text)

        async def from_gateway(task_id: int = ctx.task.id) -> None:
            async with make_session_factory(db_engine)() as session:
                await gateway.deliver_final(session, task_id, offset=0)
                await session.commit()

        if gateway_first:
            await from_gateway()
        for _ in range(2):  # 收尾重来一遍
            await supervisor.on_finish(text, success=success)
        if not gateway_first:
            await from_gateway()
        expected.append((ctx.task.id, text))
    sent = await pushed(db_session)
    assert [task_id for task_id, _ in sent] == [task_id for task_id, _ in expected]
    assert all(text in body for (_, text), (_, body) in zip(expected, sent, strict=True))


class _ReplyLost:
    """每次提交都已落库，但头一次的回执在路上断了：调用方看到的是连接断开。"""

    def __init__(self, engine: AsyncEngine) -> None:
        self.factory = make_session_factory(engine)
        self.lost = False

    def __call__(self) -> AsyncSession:
        session = self.factory()
        commit = session.commit

        async def committed() -> None:
            await commit()
            if not self.lost:
                self.lost = True
                raise exc.DisconnectionError("connection dropped")

        session.commit = committed  # type: ignore[method-assign]
        return session


async def test_a_push_retried_after_a_lost_commit_reply_is_not_sent_twice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.01)
    bot, _, _ = await seed_bot(db_session)
    expected = []
    for final in ("甲的终稿", "乙的终稿"):  # 同一位员工前后两件任务，各自从第一段数起
        ctx, supervisor = await switched(db_engine, db_session, bot, final)
        for text in ("第一段", "第二段", final):
            database = _ReplyLost(db_engine)
            supervisor.ctx = dataclasses.replace(ctx, session_factory=cast(Any, database))
            if text == final:
                await supervisor.on_finish(text, success=False)
            else:
                await supervisor.push(text)
            assert database.lost
            expected.append((ctx.task.id, text))
    sent = await pushed(db_session)
    assert [task_id for task_id, _ in sent] == [task_id for task_id, _ in expected]
    assert all(text in body for (_, text), (_, body) in zip(expected, sent, strict=True))
