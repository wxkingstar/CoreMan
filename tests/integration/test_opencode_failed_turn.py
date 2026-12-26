"""OpenCode 员工的一轮中途失败：用户看到驱动给的原因，任务与对话记录按运行时报错收尾。"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import ChatLog
from coreman.core.i18n.messages import msg
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import seed_bot


async def test_model_failure_shows_the_reason_and_is_logged_as_a_runtime_error(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "opencode_error",
        lambda: [
            fake_relay._text("查到一半"),
            fake_relay._text("\n\n[opencode error] Invalid credential"),
            fake_relay._chunk(None, finish="error"),
            fake_relay.DONE,
        ],
    )
    bot, relay, _ = await seed_bot(db_session, model="opencode/opencode-go/kimi-k3")
    relay.model_provider = "opencode"
    task = await chat_task(db_session, bot, "查一下")
    await run(db_engine, task, FakeRelay("opencode_error"))

    # 原因已经写明，后面不再接一句笼统的「连接出现错误」，也不配完成标记。
    text = (await stream_of(db_session, task.id)).final_text
    assert text is not None
    assert text.endswith("查到一半\n\n[opencode error] Invalid credential")
    assert msg("done_suffix").strip() not in text

    done = await tasks.get(db_session, task.id)
    assert done is not None and (done.status, done.error_code) == ("failed", "x_relay_error")
    log = (await db_session.execute(select(ChatLog).where(ChatLog.task_id == task.id))).scalar_one()
    assert (log.status, log.error_code) == ("error", "x_relay_error")
