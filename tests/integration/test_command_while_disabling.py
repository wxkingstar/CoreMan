"""管理员正在停用员工时发来的停止、重置命令：停用生效后不再执行，回没有权限。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.commands import CommandHandler
from tests.integration.test_bot_collaboration import setup
from tests.integration.test_command_handler import _command_task, _receipt
from tests.integration.worker_helpers import build_ctx


@pytest.mark.parametrize("command", ["stop", "reset"])
async def test_a_command_typed_while_the_employee_is_being_disabled(
    db_engine: AsyncEngine, db_session: AsyncSession, command: str
) -> None:
    bot, *_, running_turn, _ = await setup(db_session)
    task = await _command_task(db_session, bot, command, "group", sender="human-id")
    async with asyncio.timeout(15), make_session_factory(db_engine)() as admin:
        await admin.execute(update(Bot).where(Bot.id == bot.id).values(enabled=False))
        handling = asyncio.create_task(CommandHandler().run(build_ctx(db_engine, task)))
        try:
            async with make_session_factory(db_engine)() as probe:
                while not handling.done() and not await probe.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                ):
                    await probe.rollback()
                    await asyncio.sleep(0.01)
            await admin.commit()
            await handling
        finally:
            handling.cancel()
            await asyncio.gather(handling, return_exceptions=True)
    assert await _receipt(db_session, task.id) == msg("no_permission")
    turn = await db_session.get(Task, running_turn.id, populate_existing=True)
    assert turn is not None and turn.cancel_requested_at is None
