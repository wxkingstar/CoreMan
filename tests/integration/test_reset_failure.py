"""「新会话」清理时出错：说明没有重置，清到一半的东西也要撤回。"""

from __future__ import annotations

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import interactions, sessions
from coreman.core.db.models import InteractionState
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.commands import CommandHandler
from tests.integration.test_command_handler import _command_task, _receipt
from tests.integration.worker_helpers import build_ctx, seed_bot


@pytest.mark.parametrize("broken", ["database", "other"])
async def test_a_failed_reset_says_so_and_keeps_the_conversation(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="choice",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={"questions": []},
        task_id_prefix="p",
    )
    await db_session.commit()

    async def fail(session: AsyncSession, *_args: object) -> None:
        if broken == "database":
            await session.execute(text("SELECT 1 / 0"))
        raise RuntimeError("boom")

    monkeypatch.setattr(sessions, "clear", fail)
    task = await _command_task(db_session, bot, "reset")
    await CommandHandler().run(build_ctx(db_engine, task))
    assert await _receipt(db_session, task.id) == msg("session_reset_failed")
    await db_session.refresh(task)
    assert task.status == "succeeded"
    # 说了没重置，就一样都没动：会话还在，等着回答的题也还在。
    assert len(await sessions.list_for_bot(db_session, bot.id)) == 1
    assert await db_session.scalar(select(InteractionState.id)) is not None
