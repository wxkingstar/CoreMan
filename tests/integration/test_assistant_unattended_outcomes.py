"""所有者不在场时助理收到的结局：合单各项逐条带回、审批系统一直连不上就放弃并说明；

切到被动模式之后，平台自己排的整理与口吻学习不再跑，本人要的照跑。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import cold_start, keys, sealed, settings, voice
from coreman.core.assistants.approvals import execute, service, tower
from coreman.core.assistants.kinds import APPROVAL_EXECUTE_KIND, APPROVAL_RESULT_KIND
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, Task
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.assistant_approvals import (
    MAX_ATTEMPTS,
    AssistantApprovalExecuteHandler,
    AssistantApprovalResultHandler,
)
from coreman.runtime.worker.assistant_cold_start import AssistantColdStartHandler
from tests.integration.approval_helpers import CFG, queued
from tests.integration.assistant_helpers import into_assistant
from tests.integration.credential_helpers import owner
from tests.integration.job_helpers import round_task, spawned
from tests.integration.test_assistant_approval_execute import approved, reload
from tests.integration.test_assistant_approval_result import _row, run_turn
from tests.integration.test_assistant_platform_turn_handler import assistant, run
from tests.integration.test_assistant_subtask_handler import run_as
from tests.integration.test_assistant_voice_turn import SAMPLES
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import build_ctx, user_input

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


# ---- 合单的结局 ------------------------------------------------------------------


async def two_items(session: AsyncSession, first: dict[str, Any], second: dict[str, Any]) -> Bot:
    """一张单里的两项操作，结果回合已经排上；提交它们的那一轮已结束。"""
    bot, user, origin, _ = await owner(session)
    await into_assistant(session, bot, user)
    await keys.ensure_key(session, sealed.master(), user.id)
    batch_id = uuid.uuid4()
    rows = [
        _row(
            bot.id,
            id=batch_id if position == 1 else uuid.uuid4(),
            batch_id=batch_id,
            args_enc={"calls": [], "abstract": f"私聊 → {name}", "item": position},
            origin_event_id=origin.inbound_event_id,
            session_key=origin.session_key,
            **values,
        )
        for position, name, values in ((1, "李四", first), (2, "王五", second))
    ]
    session.add_all(rows)
    await tasks.finish(session, origin.id, status="succeeded")
    await session.flush()
    assert await service.deliver(session, rows[0], bot, status="settled") is True
    await session.commit()
    return bot


async def test_every_item_of_a_combined_approval_is_reported_back(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    await two_items(
        db_session,
        {"status": "executed", "result_enc": {"results": [{"message_id": "om_9"}]}},
        {"status": "rejected", "reason_enc": "先别发给他"},
    )
    done, relay = await run_turn(db_engine, db_session)
    assert done.status == "succeeded"
    text = user_input(relay.requests[0])
    first, second = text.index("第 1 项："), text.index("第 2 项：")
    assert "2 项是同一张审批单" in text[:first]
    assert "私聊 → 李四" in text[first:second] and "om_9" in text[first:second]
    assert "已批准，平台已按提交时的参数原样执行" in text[first:second]
    assert "私聊 → 王五" in text[second:] and "被拒绝，没有执行" in text[second:]
    assert text.count("先别发给他") == 1


@pytest.mark.parametrize("unfinished", ["pending", "approved"])
async def test_a_combined_approval_is_not_reported_before_every_item_is_settled(
    db_engine: AsyncEngine, db_session: AsyncSession, unfinished: str
) -> None:
    await two_items(db_session, {"status": "withdrawn"}, {"status": unfinished})
    done, relay = await run_turn(db_engine, db_session)
    assert (done.status, done.error_code) == ("cancelled", "approval_result_inactive")
    assert relay.requests == []


async def test_a_combined_approval_whose_key_is_destroyed_is_not_reported(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """认领之后数据密钥才销毁：各项内容都读不出来，不拿空内容去跑一轮。"""
    bot = await two_items(db_session, {"status": "executed"}, {"status": "rejected"})
    claimed = await claim(db_session)
    assert bot.owner_id is not None
    await keys.destroy_key(db_session, bot.owner_id)
    await db_session.commit()
    done, relay = await run(db_engine, db_session, claimed, AssistantApprovalResultHandler())
    assert (done.status, done.error_code) == ("cancelled", "approval_result_inactive")
    assert relay.requests == []


# ---- 审批系统一直连不上 -------------------------------------------------------------


@pytest.mark.parametrize("last", [False, True])
async def test_an_approved_write_is_given_up_after_the_last_retry(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, last: bool
) -> None:
    row, task, feishu, fake = await approved(db_session, monkeypatch)
    monkeypatch.setattr(tower, "config", lambda _settings: CFG)
    fake.down = True
    # 之前已经认领过这么多次，每次都连不上；这一次认领再加一。
    earlier = MAX_ATTEMPTS - 1 if last else MAX_ATTEMPTS - 2
    await db_session.execute(update(Task).where(Task.id == task.id).values(attempts=earlier))
    await db_session.commit()
    claimed = await claim(db_session)
    assert claimed.kind == APPROVAL_EXECUTE_KIND and claimed.attempts == earlier + 1
    await AssistantApprovalExecuteHandler().run(build_ctx(db_engine, claimed))
    done = await db_session.get(Task, claimed.id, populate_existing=True)
    assert done is not None
    current = await reload(db_session, row)
    told = await queued(db_session, APPROVAL_RESULT_KIND)
    assert feishu.writes == []
    if not last:
        assert done.status == "queued" and done.run_after > utcnow()
        assert current.status == "approved" and told == []
        return
    # 到上限：任务结束，这张单记为没执行，并排上一轮告诉助理。
    assert done.status == "succeeded"
    assert (current.status, current.error_code) == ("failed", execute.Retry().code)
    assert [item.payload["status"] for item in told] == ["failed"]


# ---- 被动模式 --------------------------------------------------------------------


@pytest.mark.parametrize(("origin", "runs"), [("system", False), ("assistant", True)])
async def test_passive_mode_stops_only_the_subtasks_the_platform_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, origin: str, runs: bool
) -> None:
    bot, _ = await assistant(db_session)
    row = await spawned(db_session, bot, origin=origin)
    # 排上之后所有者才切成「只在我找它时才动」。
    (await settings.get(db_session, bot.id)).watch_enabled = False
    await db_session.commit()
    done, relay = await run_as(db_engine, db_session, await round_task(db_session, row))
    if runs:
        assert done.status == "succeeded" and len(relay.requests) == 1
    else:
        assert (done.status, done.error_code) == ("cancelled", "subtask_inactive")
        assert relay.requests == []


@pytest.mark.parametrize(
    ("watching", "asked_by_owner", "runs"),
    [(False, False, False), (False, True, True), (True, False, True)],
)
async def test_passive_mode_stops_only_the_voice_turn_of_the_cold_start(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    watching: bool,
    asked_by_owner: bool,
    runs: bool,
) -> None:
    bot, _ = await assistant(db_session)
    prefs = await settings.get(db_session, bot.id)
    prefs.cold_start_started_at = utcnow() - timedelta(minutes=5)
    # 本人点「重新生成」排的那一轮，编号与冷启动自己的不同。
    regenerated = cold_start._regenerate_nonce(prefs, utcnow(), 1)
    nonce = regenerated if asked_by_owner else cold_start.nonce(prefs)
    assert await voice.enqueue(db_session, bot, prefs, SAMPLES, nonce) is not None
    prefs.watch_enabled = watching
    await db_session.commit()
    done, relay = await run(
        db_engine, db_session, await claim(db_session), AssistantColdStartHandler()
    )
    assert done.status == ("succeeded" if runs else "cancelled")
    assert len(relay.requests) == int(runs)
