"""驱动在正文里报的失败：登录类按诊断码归类，撞额度按这一轮报回来的时间重跑。"""

from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.chat.liveness import clock
from coreman.core.db.models import ApiTask, ChatLog, Task
from coreman.core.timeutils import utcnow
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_task_clients import _create, _setup
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.worker_helpers import seed_bot


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("⚠️ account_on_hold: Claude account is on hold", "account_restricted"),
        ("⚠️ session_expired: Claude login session has expired", "session_expired"),
        ("⚠️ authentication_error: Claude authentication failed", "authentication_error"),
    ],
)
async def test_driver_reported_login_failure_is_recorded_as_such(
    db_engine, db_session, monkeypatch, text, code
):
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "login_failure",
        lambda: [
            fake_relay._chunk({"role": "assistant", "content": text}, error=True),
            fake_relay._chunk({"role": "", "content": ""}, finish="stop", error=True),
            fake_relay.DONE,
        ],
    )
    bot, relay, _ = await seed_bot(db_session)
    await run(db_engine, await chat_task(db_session, bot, "你好"), FakeRelay("login_failure"))
    await db_session.refresh(relay)
    assert (relay.health_status, relay.model_health["error_code"]) == ("auth_fail", code)


async def test_reset_time_reported_by_the_turn_itself_is_used(db_engine, db_session, monkeypatch):
    resets = utcnow().replace(microsecond=0) + timedelta(hours=3)
    full = {
        "five_hour": {"used_percentage": 100, "resets_at": int(resets.timestamp())},
        "observed_at": utcnow().isoformat(),
    }
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "rate_limit_with_reset",
        lambda: [
            fake_relay._text("You've hit your limit · resets 3pm"),
            fake_relay.FINISH,
            fake_relay._chunk(None, usage=fake_relay.USAGE, extra={"x_rate_limits": full}),
            fake_relay.DONE,
        ],
    )
    _, _, client = await _setup(db_session)
    row, _ = await _create(db_session, client)
    await _trigger_sent(db_session, row)
    first = await _claim(db_session)
    await _run(db_engine, first, FakeRelay("rate_limit_with_reset"))
    row = await db_session.get(ApiTask, row.id, populate_existing=True)
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == first.id))
    retry = await db_session.get(Task, row.task_id)
    assert row.resume_at == retry.run_after == resets
    assert clock(resets, utcnow()) in log.response_content
