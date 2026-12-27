"""旁听、调度回合收尾时断了：恢复终稿不能把写到一半的原始输出发到群里。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from coreman.core.bus import streams, tasks
from coreman.core.chat.group_observe import NO_REPLY
from coreman.core.db.models import OutboxItem, TaskStream
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from tests.integration.job_helpers import owner_with_key
from tests.integration.test_assistant_sealed_outbox import _transport

pytestmark = pytest.mark.usefixtures("assistant_master")


@pytest.mark.parametrize("status", ["succeeded", "failed"])
@pytest.mark.parametrize("mode", ["stream", "proactive"])
async def test_a_half_written_decision_never_reaches_the_group(
    db_engine, db_session, status, mode
) -> None:
    bot, _ = await owner_with_key(db_session)
    task = await tasks.enqueue(
        db_session, tasks.NewTask(bot_id=bot.id, kind="chat", session_key="oc_group")
    )
    assert task is not None
    await streams.create(
        db_session,
        task_id=task.id,
        bot_id=bot.id,
        platform="feishu",
        stream_id="s-observe",
        reply_context={"chat_id": "oc_group", "_observe": True},
        lease_generation=1,
        running_since=utcnow(),
    )
    raw = '{"action": "assign", "reason": "内部理由"}'
    await streams.update(db_session, task.id, pending_text=raw, bot_id=bot.id)
    row = await db_session.get(TaskStream, task.id, populate_existing=True)
    row.delivery_mode = mode
    await tasks.finish(db_session, task.id, status=status)
    await db_session.commit()

    assert await reaper.recover_terminal_streams(db_session, utcnow() + timedelta(seconds=90)) == 1
    await db_session.commit()

    row = await db_session.get(TaskStream, task.id, populate_existing=True)
    assert row.is_complete and row.final_text == NO_REPLY
    transport, api = await _transport(db_session, db_engine, bot)
    await transport.push(row)
    assert api.calls == []
    assert await db_session.scalar(select(func.count()).select_from(OutboxItem)) == 0
