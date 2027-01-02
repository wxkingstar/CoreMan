"""外部系统的写操作确认单有了结果：按令牌找回发起的那一轮，在原对话里续接。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.token_issues import IssuedRecord, record_issues
from coreman.core.bus import tasks
from coreman.core.cloud_proxy import resume
from coreman.core.db.models import ChatLog, ChatSession, OutboxItem, Task
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.approval_resume import ApprovalResumeHandler
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.test_approval_callback import post, secured  # noqa: F401
from tests.fakes.fake_relay import FakeRelay
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.credential_helpers import DEMO_RELAY_SESSION, owner, seed_chat_session
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job as seed_job
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_task_wakeups import _await_approval
from tests.integration.worker_helpers import build_ctx, user_input

CONFIRMED = {
    "source": "demo-writes",
    "ref": "65",
    "requester": "owner",
    "token_id": "jti-1",
    "title": "合并 demo/web#12",
}


async def _issued(session: AsyncSession, task: Task | None) -> None:
    expires = int((datetime.now(UTC) + timedelta(hours=1)).timestamp())
    await record_issues(
        session,
        [IssuedRecord("demo", "sso", "demo", "jti-1", expires)],
        purpose="chat" if task else "proxy",
        subject="owner",
        task_id=task.id if task else None,
    )
    await session.commit()


async def _asked(session: AsyncSession) -> tuple[Any, Any, Task]:
    """员工在对话里发起了一次写操作，没等到确认就结束了。"""
    bot, user, task, _ = await owner(session, platform="wecom")
    await seed_chat_session(session, bot, task)
    assert task.user_id is None  # 和线上一样：人发消息开的轮次，任务行上没有用户
    session.add(
        ChatLog(
            task_id=task.id,
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform=bot.platform,
            user_id=user.id,
            platform_user_id="owner_pid",
            session_key=task.session_key,
            relay_session_id=DEMO_RELAY_SESSION,
            request_at=datetime.now(UTC),
            chat_type="single",
            message_type="text",
            status="success",
        )
    )
    await _issued(session, task)
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    return bot, user, task


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("approved", "完全相同的参数再调用一次"),
        ("rejected", "不要重新发起"),
        ("expired", "确认单已过期"),
    ],
)
async def test_a_decision_brings_the_employee_back_to_the_conversation(
    client: Any,
    secured: None,  # noqa: F811
    db_engine: Any,
    db_session: AsyncSession,
    status: str,
    expected: str,
) -> None:
    _, user, task = await _asked(db_session)
    assert (await post(client, **CONFIRMED, status=status)).json() == {"ok": True, "woke": 1}
    assert (await post(client, **CONFIRMED, status=status)).json() == {"duplicate": True}

    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.kind == resume.RESUME_KIND
    assert (claimed.user_id, claimed.session_key) == (user.id, task.session_key)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, claimed, relay_client_factory=lambda _r: fake.client())
    await ApprovalResumeHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    body = fake.requests[0]
    assert body["session_id"] == str(DEMO_RELAY_SESSION)
    text = user_input(body)
    assert "合并 demo/web#12（确认单 #65）" in text and expected in text
    assert "aliyun" not in text


async def test_a_reset_conversation_only_tells_the_person(
    client: Any,
    secured: None,  # noqa: F811
    db_session: AsyncSession,
) -> None:
    bot, _, task = await _asked(db_session)
    await db_session.delete(await db_session.get(ChatSession, (bot.id, task.session_key)))
    await db_session.commit()
    assert (await post(client, **CONFIRMED, status="approved")).json() == {"ok": True, "woke": 0}
    (told,) = await db_session.scalars(select(OutboxItem))
    assert told.payload["markdown"].startswith(
        "你要确认的操作：合并 demo/web#12（确认单 #65）已批准"
    )


async def test_a_scheduled_run_goes_on_in_its_own_session(
    client: Any,
    secured: None,  # noqa: F811
    db_engine: Any,
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    await seed_job(db_session, now)
    await run_tick(make_session_factory(db_engine), now)
    first = await claim(db_session)
    fake = FakeRelay("normal")
    ctx = build_ctx(db_engine, first, relay_client_factory=lambda _r: fake.client())
    await CronRunHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    await _issued(db_session, first)
    assert (await post(client, **CONFIRMED, status="approved")).json() == {"ok": True, "woke": 1}
    follow = await claim(db_session)
    assert follow.id != first.id and follow.kind == "cron_run"
    again = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, follow, relay_client_factory=lambda _r: again.client())
    )
    body = again.requests[0]
    assert body["session_id"] == fake.requests[0]["session_id"]
    assert "完全相同的参数再调用一次" in user_input(body)


async def test_what_an_assistant_was_doing_is_not_kept_in_the_clear(
    client: Any,
    secured: None,  # noqa: F811
    assistant_master: None,
    db_session: AsyncSession,
) -> None:
    bot, _ = await seed_assistant(db_session)
    turn = Task(bot_id=bot.id, kind="chat", payload={}, status="succeeded")
    db_session.add(turn)
    await db_session.flush()
    await _issued(db_session, turn)
    assert (await post(client, **CONFIRMED, status="approved")).status_code == 200
    (kept,) = await db_session.scalars(select(CloudPendingApproval))
    assert kept.action == "写操作（确认单 #65）"


async def test_a_token_that_belongs_to_no_turn_wakes_nobody(
    client: Any,
    secured: None,  # noqa: F811
    db_session: AsyncSession,
) -> None:
    """成员自己电脑上发起的，或平台不认识的令牌：不能退回去按申请人叫醒别的任务。"""
    bot, row, _, alice, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row)
    alice.login_name = "owner"
    await db_session.commit()
    assert (await post(client, **CONFIRMED, status="approved")).json() == {"ok": True, "woke": 0}
    await _issued(db_session, None)
    again = {**CONFIRMED, "ref": "66"}
    assert (await post(client, **again, status="approved")).json() == {"ok": True, "woke": 0}
    assert "notice" not in (await _fresh(db_session, row)).waiting_on["approval"]


async def test_a_turn_working_on_a_task_wakes_that_task(
    client: Any,
    secured: None,  # noqa: F811
    db_session: AsyncSession,
) -> None:
    bot, row, _, _, _, _ = await _started(db_session)
    row = await _await_approval(db_session, bot, row, ref="65")
    turn = Task(bot_id=bot.id, kind="chat", payload={"work_task_id": row.id}, status="succeeded")
    db_session.add(turn)
    await db_session.flush()
    await _issued(db_session, turn)
    assert (await post(client, **CONFIRMED, status="approved")).json() == {"ok": True, "woke": 1}
    assert (await _fresh(db_session, row)).waiting_on["approval"]["notice"]["matched"] is True


async def test_a_confirmation_without_its_number_is_refused(
    client: Any,
    secured: None,  # noqa: F811
) -> None:
    body = {**CONFIRMED, "ref": ""}
    assert (await post(client, **body, status="approved")).status_code == 400
