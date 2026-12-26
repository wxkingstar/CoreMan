"""审批结果同时来两份、同一份来两次，或续接时定时任务正被占用：只续一次、只说一次；别的审批照常。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.cloud_proxy import decisions, resume
from coreman.core.db.models import ChatSession, CronJob, CronRun, OutboxItem, Task
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from tests.api.test_tower_callback import pending_chat
from tests.integration.credential_helpers import owner
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_approval_resume import _cron_row


async def _row(session: AsyncSession, external_id: str) -> CloudPendingApproval:
    row = await session.get(CloudPendingApproval, external_id, populate_existing=True)
    assert row is not None
    return row


async def _resumed(session: AsyncSession) -> Sequence[str | None]:
    """为审批排上的续接，按去重键给出。"""
    keys = await session.scalars(
        select(Task.dedupe_key).where(Task.dedupe_key.like("approval:%")).order_by(Task.id)
    )
    return keys.all()


async def _two_in_one_chat(session: AsyncSession) -> tuple[str, str]:
    """同一轮对话提交的两张审批，都已批准、还没续接。"""
    _, _, _, first = await pending_chat(session, "cm-1")
    copied = ("task_id", "bot_id", "user_id", "session_key", "origin_event_id")
    session.add(
        CloudPendingApproval(
            external_id="cm-2",
            origin_relay_session_id=first.origin_relay_session_id,
            product="slb",
            action="RemoveAccessControlListEntry",
            request_hash="h2",
            **{name: getattr(first, name) for name in copied},
        )
    )
    await session.flush()
    for number in ("1", "2"):
        row = await _row(session, f"cm-{number}")
        row.status, row.approval_id = "approved", f"apv-{number}"
        await session.flush()
    await session.commit()
    return "cm-1", "cm-2"


async def test_the_first_of_two_decisions_at_once_stands(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """批准和过期同时送到：先记下的作数，后到的不改结论、不再叫醒员工；编号对不上的不认。"""
    await pending_chat(db_session, "cm-1")

    async def decide(
        session: AsyncSession, status: str, approval_id: str = "apv-1"
    ) -> decisions.Applied:
        return await decisions.apply(
            session,
            approval_id=approval_id,
            external_id="cm-1",
            status=status,
            reason=None,
            decided_at=None,
        )

    async with uncommitted(db_engine) as callback:
        assert (await decide(callback, "approved")).resumed
        late, _ = await alongside(db_engine, callback, lambda s: decide(s, "expired"))
    assert late == decisions.Applied(known=True, resumed=False)
    assert await decide(db_session, "expired", "apv-2") == decisions.Applied(known=False)
    row = await _row(db_session, "cm-1")
    assert row.status == "approved" and row.resume_task_id is not None
    assert await _resumed(db_session) == ["approval:apv-1:resume"]


@pytest.mark.parametrize("replaced", [False, True], ids=["resumed", "conversation_changed"])
async def test_each_approval_in_a_chat_is_followed_up_once(
    db_session: AsyncSession, replaced: bool
) -> None:
    """同一对话的两张审批各续一次；对话已换掉时各说一次没有继续。同一张再处理一遍不多出来。"""
    ids = await _two_in_one_chat(db_session)
    if replaced:
        await db_session.execute(update(ChatSession).values(relay_session_id=uuid.uuid4()))
    for external_id in (*ids, *ids):
        await resume.start(db_session, await _row(db_session, external_id))
        await db_session.commit()
    told = [
        item.payload["markdown"].split("（")[0]
        for item in await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    ]
    if replaced:
        assert told == ["Tower 审批 apv-1", "Tower 审批 apv-2"]
        assert await _resumed(db_session) == []
    else:
        assert told == []
        assert await _resumed(db_session) == ["approval:apv-1:resume", "approval:apv-2:resume"]


async def test_each_approval_of_a_job_runs_once(db_session: AsyncSession) -> None:
    """定时任务的审批再处理一遍（执行位已空出来）不会再跑一次；另一个任务的审批照跑。"""
    bot, user, _, _ = await owner(db_session)
    for name in ("one", "two"):
        await _cron_row(db_session, bot, user, name, job=True)
    started = []
    for name in ("one", "one", "two", "two"):
        started.append(await resume.start(db_session, await _row(db_session, name)) is not None)
        await db_session.execute(update(CronJob).values(running_task_id=None))
        await db_session.commit()
    assert started == [True, False, True, False]
    assert await _resumed(db_session) == ["approval:apv-one:resume", "approval:apv-two:resume"]
    runs = await db_session.scalars(
        select(CronRun.job_name).where(CronRun.trigger_kind == "approval")
    )
    assert sorted(runs) == ["one", "two"]


async def test_a_job_just_taken_by_another_run_is_not_run_over(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """要续接时另一次执行刚占上：不同时跑两份、不抢它的位置；等它跑完看护再补上。"""
    bot, user, _, _ = await owner(db_session)
    await _cron_row(db_session, bot, user, "one", job=True)

    async def start(session: AsyncSession) -> bool:
        return await resume.start(session, await _row(session, "one")) is not None

    async with uncommitted(db_engine) as scheduler:
        await scheduler.execute(update(CronJob).values(running_task_id=999_999))
        started, _ = await alongside(db_engine, scheduler, start)
    assert started is False
    assert await db_session.scalar(select(CronJob.running_task_id)) == 999_999
    assert await _resumed(db_session) == []
    await db_session.execute(update(CronJob).values(running_task_id=None))
    assert await resume.tick(db_session, datetime.now(UTC)) == 1
    assert await _resumed(db_session) == ["approval:apv-one:resume"]


async def test_an_approval_the_employee_is_using_is_not_run_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """员工自己正用掉这张审批：看护让开它，不再排一次执行，也不为它耽误后面的。"""
    bot, user, _, _ = await owner(db_session)
    for name in ("in_use", "ready"):
        await _cron_row(db_session, bot, user, name, job=True)
    async with uncommitted(db_engine) as agent:
        await agent.execute(
            update(CloudPendingApproval)
            .where(CloudPendingApproval.external_id == "in_use")
            .values(status="executed")
        )
        swept = await alongside(
            db_engine, agent, lambda session: resume.tick(session, datetime.now(UTC))
        )
    assert swept == (1, False)
    assert (await _row(db_session, "in_use")).status == "executed"
    assert await _resumed(db_session) == ["approval:apv-ready:resume"]


@pytest.mark.parametrize("stuck", ["busy", "resumed"])
async def test_approvals_that_cannot_run_do_not_hold_up_a_later_one(
    db_session: AsyncSession, stuck: str
) -> None:
    """攒了一百张任务一直被占、或早已续过的审批：看护这一轮仍轮得到后来能跑的那张。"""
    bot, user, _, _ = await owner(db_session)
    now = datetime.now(UTC)
    for number in range(100):
        await _cron_row(db_session, bot, user, f"old-{number}", job=True)
    await db_session.execute(
        update(CloudPendingApproval).values(
            decided_at=now - timedelta(hours=1), resume_task_id=1 if stuck == "resumed" else None
        )
    )
    if stuck == "busy":
        await db_session.execute(update(CronJob).values(running_task_id=999_999))
    await _cron_row(db_session, bot, user, "ready", job=True)
    await db_session.execute(
        update(CloudPendingApproval)
        .where(CloudPendingApproval.external_id == "ready")
        .values(decided_at=now)
    )
    await db_session.commit()
    assert await resume.tick(db_session, now) == 1
    assert await _resumed(db_session) == ["approval:apv-ready:resume"]
