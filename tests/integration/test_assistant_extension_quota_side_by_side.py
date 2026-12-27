"""一轮里能用几次扩展工具是有上限的：两次调用同时来，只剩一次时后到的被拒。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import extension_tools
from coreman.core.db.models import AssistantTranscript
from tests.integration.approval_helpers import assistant_turn
from tests.integration.assistant_helpers import identified
from tests.integration.first_writer import meanwhile, uncommitted

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def test_the_last_call_of_a_turn_is_not_used_twice(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, scope = await assistant_turn(db_session)
    await identified(db_session, bot)
    sid = uuid.uuid4()
    db_session.add(
        AssistantTranscript(
            bot_id=bot.id,
            session_id=sid,
            pending_transfer=uuid.uuid4(),
            pending_extensions={
                "task": scope.task.id,
                "domains": ["docs.example.com"],
                "reads": extension_tools.MAX_CALLS - 1,
            },
        )
    )
    await db_session.commit()

    async def read_page(session: AsyncSession) -> dict[str, Any]:
        # 这个域名此刻没有开放：即使多放行了一次，也不会真的去访问。
        return await extension_tools.dispatch(
            session,
            None,  # type: ignore[arg-type]
            scope,
            sid,
            extension_tools.WEB,
            {"url": "https://docs.example.com/"},
            None,  # type: ignore[arg-type]
            None,
        )

    async with uncommitted(db_engine) as first:
        data = await extension_tools.snapshot(first, scope, sid, lock=True)
        assert data["reads"] == extension_tools.MAX_CALLS - 1
        out, waited = await meanwhile(
            db_engine,
            first,
            read_page,
            finish=lambda s: extension_tools.charge(s, scope, sid, data),
        )
    assert out == {"error": "extension_read_limit"} and waited
