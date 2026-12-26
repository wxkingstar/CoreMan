"""等着外部条件的任务正被人改动时，外部条件恰好解开：以先写下的改动为准，不盖掉、不重复叫。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import service, wakeups
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.test_work_task_stuck import _fresh, _queued, _started

QUOTA = {"kind": wakeups.RETRY, "reason": "quota", "human_text": "额度用完，晚点自动接着做"}
APPROVAL = {"kind": service.APPROVAL, "approval": {"ref": "AP-1"}, "human_text": "等审批"}


async def _parked(session: AsyncSession, waiting: dict):
    """排过的那一轮已经结束，任务停在 `waiting`。"""
    bot, row, turn, _alice, bob, _carol = await _started(session)
    turn.status = "succeeded"
    row.status, row.waiting_on = "waiting", waiting
    await session.commit()
    return bot, row, bob


async def _taken_up(first: AsyncSession, row: WorkTask) -> None:
    """有人先叫它接着做了：不再等，改动还没提交。"""
    mine = await first.get(WorkTask, row.id, with_for_update=True)
    mine.status, mine.waiting_on = "in_progress", None
    await first.flush()


def _in_an_hour() -> dict:
    return {**QUOTA, "resume_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}


async def _assert_left_alone(session: AsyncSession, row: WorkTask) -> None:
    row = await _fresh(session, row)
    assert (row.status, row.waiting_on) == ("in_progress", None)
    moved = await session.scalars(
        select(WorkTaskEvent.id).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == wakeups.PARKED
        )
    )
    assert list(moved) == []


async def _renamed(first: AsyncSession, row: WorkTask) -> None:
    """有人改了标题，还没提交：任务照旧在等。"""
    (await first.get(WorkTask, row.id, with_for_update=True)).title = "换个标题"
    await first.flush()


async def test_an_account_change_skips_a_task_someone_is_resuming(db_engine, db_session):
    """换账号不等这一行，也不把已经接着做的任务改回等额度；他名下别的照样提前。"""
    bot, row, bob = await _parked(db_session, _in_an_hour())
    other = await service.create(
        db_session, bob, title="另一件", assignee=service.Assignee("bot", bot.id)
    )
    other.status, other.waiting_on = "waiting", _in_an_hour()
    await db_session.commit()
    now = datetime.now(UTC)
    async with uncommitted(db_engine) as first:
        await _taken_up(first, row)
        moved, waited = await meanwhile(
            db_engine, first, lambda s: wakeups.quota_restored(s, now, bot_id=bot.id)
        )
    assert (moved, waited) == (1, False)
    await _assert_left_alone(db_session, row)
    other = await _fresh(db_session, other)
    assert datetime.fromisoformat(other.waiting_on["resume_at"]) == now


@pytest.mark.parametrize("resumed", [True, False], ids=["resumed", "only-renamed"])
async def test_an_auto_switch_respects_the_change_being_saved(db_engine, db_session, resumed):
    """换好运行时只提前这一次：已经接着做的不改回等额度，还在等的不能漏掉。"""
    _bot, row, _bob = await _parked(db_session, _in_an_hour())
    now, code = datetime.now(UTC), row.code
    async with uncommitted(db_engine) as first:
        await (_taken_up if resumed else _renamed)(first, row)
        moved, _waited = await meanwhile(
            db_engine, first, lambda s: wakeups.quota_switched(s, code, "seat", now, now)
        )
    if resumed:
        assert moved is False
        await _assert_left_alone(db_session, row)
        return
    row = await _fresh(db_session, row)
    assert moved is True and row.title == "换个标题"
    assert datetime.fromisoformat(row.waiting_on["resume_at"]) == now


@pytest.mark.parametrize("resumed", [True, False], ids=["resumed", "only-renamed"])
async def test_an_approval_result_respects_the_change_being_saved(db_engine, db_session, resumed):
    """审批结果只通知一次：任务正被改动时等它写完，不再等的不动，还在等的照样叫到。"""
    _bot, row, _bob = await _parked(db_session, APPROVAL)
    now = datetime.now(UTC)
    async with uncommitted(db_engine) as first:
        await (_taken_up if resumed else _renamed)(first, row)
        woke, _waited = await meanwhile(
            db_engine,
            first,
            lambda s: wakeups.decided(s, ref="AP-1", requester="", status="approved", now=now),
        )
    if resumed:
        assert woke == 0
        await _assert_left_alone(db_session, row)
        return
    row = await _fresh(db_session, row)
    assert woke == 1 and row.title == "换个标题"
    assert row.waiting_on["approval"]["ref"] == "AP-1"
    assert row.waiting_on["approval"]["next_at"] == now.isoformat()
    assert row.waiting_on["approval"]["notice"]["status"] == "approved"


async def test_two_credentials_saved_together_resume_the_task_once(db_engine, db_session):
    """他几乎同时存好任务在等的两个凭证：只排一轮，后存的那次不用等前一次。"""
    waiting = {"kind": "human", "human_text": "缺 GH_TOKEN、NPM_TOKEN"}
    bot, row, bob = await _parked(db_session, waiting)
    row.waiting_on = {**waiting, "user_id": str(bob.id)}
    await db_session.commit()

    async def save(session: AsyncSession, key: str) -> int:
        user = await session.get(User, bob.id)
        return await wakeups.credential_saved(session, user, [bot.id], [key])

    async with uncommitted(db_engine) as first:
        assert await save(first, "GH_TOKEN") == 1
        await first.flush()
        woke, waited = await meanwhile(db_engine, first, lambda s: save(s, "NPM_TOKEN"))
    assert (woke, waited) == (0, False)
    (queued,) = await _queued(db_session, row)
    assert "GH_TOKEN" in queued.payload["work_note"]
