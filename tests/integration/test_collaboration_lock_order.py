"""看护停掉一次员工互助的同一刻，同一位员工又有别的事要处理：两边先后做完，不互相等死。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import bot_collaboration as service
from coreman.core.chat.collaboration_tools import invoke
from coreman.core.db.models import BotCollaboration, InboundEvent, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.commands import CommandHandler
from tests.integration.test_bot_collaboration import setup
from tests.integration.test_command_handler import _command_task, _receipt
from tests.integration.worker_helpers import build_ctx


async def stopped_on_a_lock(engine: AsyncEngine, running: asyncio.Task[None]) -> None:
    """等到 `running` 停在数据库的锁上，或者已经自己做完。"""
    async with make_session_factory(engine)() as probe:
        while not running.done() and not await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ):
            await probe.rollback()
            await asyncio.sleep(0.01)


async def both_finish(
    engine: AsyncEngine,
    row: BotCollaboration,
    other: Callable[[], Awaitable[None]],
    patrol: Callable[[AsyncSession, BotCollaboration], Awaitable[None]],
) -> None:
    """看护已锁住这次求助时 `other` 开始处理，然后看护接着做 `patrol`；两边都要做成。"""
    async with asyncio.timeout(15), make_session_factory(engine)() as session:
        held = await session.get(BotCollaboration, row.id, with_for_update=True)
        assert held is not None

        async def run() -> None:
            await other()

        running = asyncio.create_task(run())
        try:
            await stopped_on_a_lock(engine, running)
            await patrol(session, held)
            await session.commit()
            await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def time_out(session: AsyncSession, row: BotCollaboration) -> None:
    await service.close(session, row, "timed_out", "等待协作伙伴反馈超时")


@pytest.mark.parametrize("arrives", ["message", "tool", "stop"])
async def test_the_employee_is_needed_while_an_old_ask_times_out(
    db_engine: AsyncEngine, db_session: AsyncSession, arrives: str
) -> None:
    a, _, actor, _, task, row = await setup(db_session)
    factory = make_session_factory(db_engine)
    stop = (
        await _command_task(db_session, a, "stop", "group", sender="human-id")
        if arrives == "stop"
        else None
    )

    async def message() -> None:
        async with factory() as session:
            await enqueue_inbound(
                session,
                SimpleNamespace(id=a.id, bot_key=a.bot_key, welcome_message=None),
                InboundMessage(
                    platform="feishu",
                    bot_id=a.id,
                    kind="message",
                    chat_type="group",
                    chat_id="group",
                    sender={"platform_user_id": "human-id", "sender_type": "user"},
                    message_id="om_new",
                    mentions_bot=True,
                    parts=[{"type": "text", "text": "新要求"}],
                    raw={},
                    reply_context={"chat_id": "group", "message_id": "om_new"},
                ),
                lease_generation=1,
            )
            await session.commit()

    async def tool() -> None:
        async with factory() as session:
            # 看护已把这一轮停掉：工具照实答复不能再求助，不是数据库报错。
            with pytest.raises(ValueError, match="task cannot delegate"):
                await invoke(
                    session,
                    task_id=task.id,
                    actor=str(actor.id),
                    name="list_collaborators",
                    arguments={},
                )

    async def command() -> None:
        assert stop is not None
        await CommandHandler().run(build_ctx(db_engine, stop))

    other = {"message": message, "tool": tool, "stop": command}[arrives]
    await both_finish(db_engine, row, other, time_out)
    await db_session.refresh(row)
    assert row.status == "timed_out"
    assert await db_session.scalar(
        select(OutboxItem.id).where(OutboxItem.dedupe_key == f"collaboration:{row.id}:closed")
    )
    if arrives == "message":
        assert await db_session.scalar(
            select(InboundEvent.id).where(InboundEvent.platform_msg_id == "om_new")
        )
    if stop is not None:
        assert await _receipt(db_session, stop.id) == msg("nothing_running")
