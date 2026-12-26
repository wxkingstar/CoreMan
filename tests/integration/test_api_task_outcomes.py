"""API 任务最后怎么报给调用方：AI 反问、被人停下、记录过了保留期，都不能报成完成或失败；
排队期间令牌到期、被移出名单、本人或 AI 员工停用，开跑时拒绝。"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from coreman.core.api_tasks import service
from coreman.core.bus import tasks
from coreman.core.db.models import ApiTask, Bot, BotAllowedUser, ChatLog, OutboxItem, User
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_api_task_clients as by_client
from tests.integration import test_api_tasks as by_token
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.test_chat_handler import _until_dispatched
from tests.integration.worker_helpers import build_ctx


async def _started(session, caller: str) -> ApiTask:  # type: ignore[no-untyped-def]
    """发起一条并让触发消息发出，可以直接认领开跑。"""
    if caller == "token":
        _, owner, minted = await by_token._setup(session)
        row, _ = await by_token._create(session, minted, owner)
    else:
        _, _, client = await by_client._setup(session)
        row, _ = await by_client._create(session, client)
    await _trigger_sent(session, row)
    return row


@pytest.mark.parametrize("caller", ["token", "client"])
async def test_a_question_to_the_member_is_reported_as_waiting_for_them(
    db_engine, db_session, caller
):
    row = await _started(db_session, caller)
    await _run(db_engine, await _claim(db_session), FakeRelay("ask_user"))
    view = await service.view(db_session, row)
    # 这一轮本身正常收尾了，但问题还没人回答：不是完成。
    assert (await tasks.get(db_session, row.task_id)).status == "succeeded"
    assert view["status"] == "waiting_user"
    assert "用哪个" in view["reply"] and view["error_code"] is None


async def test_a_turn_the_member_stopped_is_reported_as_cancelled(db_engine, db_session):
    row = await _started(db_session, "token")
    fake = FakeRelay("slow", chunk_delay=0.25)
    ctx = build_ctx(
        db_engine, await _claim(db_session), relay_client_factory=lambda _r: fake.client()
    )
    runner = asyncio.create_task(ChatTaskHandler().run(ctx))
    await _until_dispatched(fake)
    assert await tasks.request_cancel(db_session, row.task_id, "user_stop")
    await db_session.commit()
    await ctx.heartbeat()
    await asyncio.wait_for(runner, 5)
    await ctx.chat_logs.drain(5)
    view = await service.view(db_session, row)
    assert view["status"] == "cancelled" and view["error_code"] is None


async def test_a_chat_log_marked_stopped_after_the_turn_ended_wins(db_engine, db_session):
    row = await _started(db_session, "token")
    await _run(db_engine, await _claim(db_session))
    assert (await service.view(db_session, row))["status"] == "succeeded"
    # 任务写完终态之后对话记录还可能改：两边不一致时以对话记录为准。
    await db_session.execute(
        update(ChatLog).where(ChatLog.task_id == row.task_id).values(status="stopped")
    )
    await db_session.commit()
    assert (await service.view(db_session, row))["status"] == "cancelled"


@pytest.mark.parametrize("caller", ["token", "client"])
async def test_a_task_past_its_retention_is_reported_as_expired(db_engine, db_session, caller):
    row = await _started(db_session, caller)
    await _run(db_engine, await _claim(db_session))
    now = utcnow()
    kept = timedelta(days=reaper.TASK_RETENTION_DAYS)
    assert await reaper.cleanup_tasks(db_session, now + kept - timedelta(days=1)) == 0
    assert (await service.view(db_session, row))["status"] == "succeeded"
    assert await reaper.cleanup_tasks(db_session, now + kept + timedelta(days=1)) == 1
    await db_session.commit()
    await db_session.refresh(row)
    view = await service.view(db_session, row)
    # 不是失败：调用方看到失败会重新发起一遍。
    assert view["status"] == "expired"
    assert (view["reply"], view["error_code"], view["finished_at"]) == (None, None, None)
    assert await service.cancel(db_session, row) is False


async def _assert_refused(session, fake, row, reason: str) -> None:  # type: ignore[no-untyped-def]
    assert fake.requests == []
    view = await service.view(session, row)
    assert (view["status"], view["error_code"]) == ("failed", "api_unavailable")
    assert view["error_message"] == reason
    said = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"api-task:{row.id}:refused")
    )
    assert reason in said.payload["markdown"]


async def test_a_token_that_expired_in_the_queue_runs_nothing(db_engine, db_session):
    _, owner, minted = await by_token._setup(db_session)
    row, _ = await by_token._create(db_session, minted, owner)
    await _trigger_sent(db_session, row)
    minted.row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    fake = await _run(db_engine, await _claim(db_session))
    await _assert_refused(db_session, fake, row, "令牌已吊销或已过期")


@pytest.mark.parametrize("caller", ["token", "client"])
async def test_a_member_dropped_from_the_list_in_the_queue_runs_nothing(
    db_engine, db_session, caller
):
    row = await _started(db_session, caller)
    other = await db_session.scalar(select(User).where(User.login_name == "creator"))
    db_session.add(BotAllowedUser(bot_id=row.bot_id, user_id=other.id))
    await db_session.commit()
    fake = await _run(db_engine, await _claim(db_session))
    await _assert_refused(db_session, fake, row, "发起人不在 AI 员工的可用名单里")


@pytest.mark.parametrize("caller", ["token", "client"])
@pytest.mark.parametrize(
    ("stopped", "reason"), [("member", "发起人账号不可用"), ("employee", "AI 员工已停用")]
)
async def test_a_member_or_employee_disabled_in_the_queue_runs_nothing(
    db_engine, db_session, caller, stopped, reason
):
    row = await _started(db_session, caller)
    if stopped == "member":
        (await db_session.get(User, row.user_id)).status = "disabled"
    else:
        (await db_session.get(Bot, row.bot_id)).enabled = False
    await db_session.commit()
    fake = await _run(db_engine, await _claim(db_session))
    await _assert_refused(db_session, fake, row, reason)
