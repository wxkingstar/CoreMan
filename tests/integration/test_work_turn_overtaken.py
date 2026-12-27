"""任务会话的一轮读到任务时，任务正被别人改着（暂停、取消，还没提交）：等他改完，按改后的办。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import Task, WorkTask, WorkTaskRun
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs
from tests.integration.test_work_task_pause import PAUSED, _said
from tests.integration.test_work_task_recover import _claimed
from tests.integration.test_work_task_stuck import _fresh, _started
from tests.integration.test_work_turn_outcomes import _handled

TIMEOUT = 15
WAITING = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
)


@asynccontextmanager
async def being_changed(engine: AsyncEngine, row_id: int, **values: Any) -> AsyncIterator[None]:
    """另一个事务改了这件任务、还没提交；等到里面的操作停在锁上（或做完了）才提交。"""
    factory = make_session_factory(engine)
    over = asyncio.Event()

    async def commit_once_awaited() -> None:
        async with factory() as probe:
            while not over.is_set() and not await probe.scalar(WAITING):
                await probe.rollback()
                await asyncio.sleep(0.01)
        await other.commit()

    async with asyncio.timeout(TIMEOUT), factory() as other:
        row = await other.get(WorkTask, row_id, with_for_update=True)
        assert row is not None
        for name, value in values.items():
            setattr(row, name, value)
        await other.flush()
        committing = asyncio.create_task(commit_once_awaited())
        try:
            yield
        finally:
            over.set()
            await committing


async def _working(db_session, monkeypatch: pytest.MonkeyPatch):
    """调度员牵头的事正在做着一轮。"""
    lead, _, alice, *_, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "in_progress", None
    turn, _ = await _said(db_session, row, lead, alice, f"{row.code} 看下")
    assert row.status == "in_progress"
    return lead, row, turn


async def test_a_queued_turn_whose_task_is_being_cancelled_is_not_done(db_engine, db_session):
    _, row, _, *_ = await _started(db_session)
    turn = await _claimed(db_session)
    async with being_changed(db_engine, row.id, status="cancelled"):
        relay = await _handled(db_engine, db_session, turn)
    assert relay.requests == []
    assert (turn.status, turn.error_code) == ("cancelled", "work_inactive")
    assert (await _fresh(db_session, row)).status == "cancelled"


async def test_a_pause_landing_as_the_turn_starts_is_kept(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, _, alice, *_, row = await _group(db_session, monkeypatch)
    await _finish_runs(db_session, row)
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等补充"}
    await db_session.commit()
    start = work.mark_started

    async def while_pausing(*args: Any) -> None:
        async with being_changed(db_engine, row.id, status="waiting", waiting_on=PAUSED):
            await start(*args)

    monkeypatch.setattr(work, "mark_started", while_pausing)
    await _said(db_session, row, lead, alice, f"{row.code} 看下")
    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        pytest.param({"status": "waiting", "waiting_on": PAUSED}, False, id="paused"),
        pytest.param({"status": "cancelled"}, False, id="cancelled"),
        pytest.param({"title": "改个名字"}, True, id="renamed"),
    ],
)
async def test_a_turn_entering_background_as_its_task_changes(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], kept: bool
):
    """暂停、取消了的不留到后台阶段收尾再交回，照常收尾；只是改了别的，照常留着。"""
    lead, row, turn = await _working(db_session, monkeypatch)
    ctx = SimpleNamespace(task=turn)
    intake = SimpleNamespace(session_key=f"work:{row.code}", bot=lead)
    async with make_session_factory(db_engine)() as session:
        async with being_changed(db_engine, row.id, **change):
            held, state = await work.hold_for_background(session, ctx, intake)  # type: ignore[arg-type]
            await session.commit()
    assert held is kept
    assert (state is not None) is kept


async def test_a_turn_breaking_off_as_it_is_paused_keeps_the_pause(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """断掉的一轮收尾时人正点着暂停：任务仍是「已暂停」，不改成卡住找人、也不自己重来。"""
    lead, row, turn = await _working(db_session, monkeypatch)
    async with make_session_factory(db_engine)() as session:
        async with being_changed(db_engine, row.id, status="waiting", waiting_on=PAUSED):
            await work.settle_turn(
                session,
                code=row.code,
                bot_id=lead.id,
                chat_task_id=turn.id,
                body="",
                log_status="error",
                error_message="连接断了",
                base_url=BASE,
            )
            await session.commit()
    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on, row.ask) == ("waiting", PAUSED, None)
    run = await db_session.scalar(
        select(WorkTaskRun)
        .where(WorkTaskRun.chat_task_id == turn.id)
        .execution_options(populate_existing=True)
    )
    assert run.status == "cancelled" and run.ended_at is not None
    queued = await db_session.scalars(
        select(Task.id).where(Task.session_key == f"work:{row.code}", Task.status == "queued")
    )
    assert list(queued) == []
