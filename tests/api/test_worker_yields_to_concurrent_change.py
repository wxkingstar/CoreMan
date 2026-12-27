"""动手之前那一刻别处正在改同一件事：等对方落定，再按新的情况决定做不做。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants.approvals import tower
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, InteractionState, Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import member_tower
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import member_write_tower
from coreman.runtime.worker.member_write_tower import MemberWriteExecuteHandler
from coreman.runtime.worker.skill_install import SkillInstallHandler
from tests.api import test_member_write_recheck as recheck
from tests.api import test_skill_install_guards as installs
from tests.api import test_systems_catalog_member_tower as approvals
from tests.api.test_bot_skills import prepare
from tests.api.test_skill_install_guards import node
from tests.api.test_systems_catalog_member import fake, fresh_caches, setup
from tests.api.test_systems_catalog_member_tower import towered
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.worker_helpers import build_ctx

# 沿用这几个文件的夹具。
__all__ = ["fake", "fresh_caches", "node", "towered"]


async def approved_write(app: Any, session: AsyncSession) -> tuple[str, Task]:
    """审批系统已批准、等着执行的一次写操作，和它的执行任务。"""
    _, _, _, access = await setup(session)
    confirmation = await recheck.approved(app, session, access)
    task = await session.scalar(select(Task).where(Task.kind == member_tower.EXECUTE_KIND))
    assert task is not None
    task.status = "running"
    # 已到最后一次尝试：再连不上审批系统就记为没执行。
    task.attempts = member_write_tower.MAX_ATTEMPTS
    await session.commit()
    return confirmation, task


@pytest.mark.usefixtures("fresh_caches")
async def test_an_approved_write_picked_up_by_two_workers_runs_once(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: approvals.FakeTower,  # noqa: F811
) -> None:
    confirmation, task = await approved_write(app, db_session)
    row = select(InteractionState.id).where(InteractionState.id == uuid.UUID(confirmation))

    await at_once(
        db_engine,
        row,
        *(MemberWriteExecuteHandler().run(build_ctx(db_engine, task)) for _ in range(2)),
    )

    assert len(approvals.posts(fake)) == 1
    state = await approvals.state_of(db_session, confirmation)
    assert towered.reported == [(state.state["approval_id"], "executed", None)]
    assert state.state["result"]["status"] == "ok"


@pytest.mark.usefixtures("fresh_caches")
async def test_giving_up_does_not_deny_a_write_another_worker_is_running(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: approvals.FakeTower,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一边连不上审批系统正要记「没有执行」，另一边已经接手在做：不能对外说没执行。"""
    confirmation, task = await approved_write(app, db_session)
    real = tower.token
    running: list[asyncio.Task[None]] = []

    def work() -> asyncio.Task[None]:
        handler = MemberWriteExecuteHandler()
        running.append(asyncio.create_task(handler.run(build_ctx(db_engine, task))))
        return running[-1]

    async def token(cfg: tower.Config, approval_id: str) -> str:
        if len(running) == 1:
            # 先来的这个占着这一行时，第二个已经在后面排队；它一放手就轮到第二个。
            await waiting_on_locks(db_engine, [work()])
            raise tower.TowerError("tower_unavailable", 503)
        # 第二个接手后，等先来的停在「记为没执行」那一步再往下做。
        await waiting_on_locks(db_engine, running[:1])
        return await real(cfg, approval_id)

    monkeypatch.setattr(tower, "token", token)
    try:
        async with asyncio.timeout(TIMEOUT):
            await work()
            await running[1]
    finally:
        for one in running:
            one.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    assert len(approvals.posts(fake)) == 1
    state = await approvals.state_of(db_session, confirmation)
    assert towered.reported == [(state.state["approval_id"], "executed", None)]
    assert state.state["result"]["status"] == "ok"


@pytest.mark.parametrize(
    ("change", "reason"),
    [("cancelled", "安装任务已取消或已结束"), ("moved", installs.TARGET_CHANGED)],
)
async def test_an_install_waits_for_a_change_being_saved_and_then_stops(
    client: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    node: list[dict[str, Any]],  # noqa: F811
    change: str,
    reason: str,
) -> None:
    """正要开装时有人在取消任务、或在改这位员工的工作目录：等那边存完，按新的情况不装。"""
    bot, skill, _ = await prepare(client, db_session)
    task = await db_session.get(Task, await installs.submit(client, bot.id, skill.id))
    assert task is not None
    task.status, task.claimed_at, task.heartbeat_at = "running", utcnow(), utcnow()
    await db_session.commit()
    async with make_session_factory(db_engine)() as admin, asyncio.timeout(TIMEOUT):
        if change == "cancelled":
            assert await tasks.request_cancel(admin, task.id, "user_stop")
        else:
            await admin.execute(
                update(Bot).where(Bot.id == bot.id).values(working_dir="/data/skills/moved")
            )
        running = asyncio.create_task(SkillInstallHandler().run(build_ctx(db_engine, task)))
        try:
            await waiting_on_locks(db_engine, [running])
            await admin.commit()
            await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
    assert node == []
    await db_session.refresh(task)
    await installs.assert_refused(db_session, task, skill.id, reason)
