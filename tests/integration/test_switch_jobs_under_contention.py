"""排切换作业时员工那一行正被别人锁着：等到之后按最新状态让开；等不到只算这一位失败。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from coreman.core.bots import auto_switch_act, evacuate
from coreman.core.bots.auto_switch_act import Act
from coreman.core.db.models import Bot, Task
from coreman.core.db.session import make_session_factory
from tests.integration import evacuate_helpers
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew, manager, switch_tasks
from tests.integration.test_auto_switch_act import act, events, scene

LOCK_EMPLOYEE = text("SELECT id FROM bots WHERE id = :id FOR UPDATE")
# 本库里正被别的会话的锁挡住的会话数。
WAITING = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
)


async def until_blocked(engine: AsyncEngine, running: asyncio.Task[Act]) -> None:
    """等到 `running` 停在数据库锁上。"""
    async with make_session_factory(engine)() as watcher:
        for _ in range(500):
            assert not running.done(), running.result()
            if await watcher.scalar(WAITING):
                return
            await watcher.rollback()
            await asyncio.sleep(0.01)
    raise AssertionError("一直没有等在锁上")


@pytest.mark.parametrize("first", ["job", "migrating"])
async def test_a_second_turn_out_of_quota_does_not_queue_another_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """两轮对话同时撞上额度，或管理员刚点了切换：先锁住员工的那边排好了，后来的看到就让开。"""
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()

    async with make_session_factory(db_engine)() as ahead:
        await ahead.execute(LOCK_EMPLOYEE, {"id": bot.id})
        if first == "job":
            payload = {"target_relay_server_id": str(spare.id)}
            ahead.add(Task(bot_id=bot.id, kind="relay_switch", status="queued", payload=payload))
        else:
            row = await ahead.get(Bot, bot.id)
            assert row is not None
            row.workspace_state = "migrating"
        await ahead.flush()
        behind = asyncio.create_task(act(db_engine, bot))
        try:
            await until_blocked(db_engine, behind)
            await ahead.commit()
            # 有切换在进行：这一轮放回去等它，不是又开始了一个。
            assert await asyncio.wait_for(behind, 10) == Act("relay")
        finally:
            behind.cancel()

    queued = await switch_tasks(db_session)
    assert len(queued) == (1 if first == "job" else 0)
    assert all("auto" not in task.payload for task in queued)
    # 没有记成一次失败，好用的那台不会因此半小时内被排除在外。
    assert await events(db_session) == []
    assert await auto_switch_act.tried_targets(db_session, bot.id, datetime.now(UTC)) == set()
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


@pytest.fixture
async def impatient(db_engine: AsyncEngine) -> AsyncIterator[AsyncEngine]:
    """等锁超过 0.2 秒就由数据库报错的连接。"""
    settings = {"lock_timeout": "200ms"}
    engine = create_async_engine(db_engine.url, connect_args={"server_settings": settings})
    yield engine
    await engine.dispose()


async def test_an_employee_locked_by_someone_else_does_not_stop_the_evacuation(
    db_engine: AsyncEngine, db_session: AsyncSession, impatient: AsyncEngine
) -> None:
    bots, _, node = await crew(db_session, 3)
    await other_relay(db_session, "node-2")
    actor = await manager(db_session)

    def told(report: evacuate.Report) -> list[tuple[uuid.UUID, str]]:
        return [(item.bot_id, item.status) for item in report.items]

    async with make_session_factory(db_engine)() as busy:
        await busy.execute(LOCK_EMPLOYEE, {"id": bots[1].id})
        report = await evacuate_helpers.run(impatient, node, actor)

    assert told(report) == [(bots[0].id, "queued"), (bots[1].id, "failed"), (bots[2].id, "queued")]
    failed = report.items[1]
    assert failed.reason == "数据库繁忙，稍后再试" and failed.task_id is None
    assert [task.bot_id for task in await switch_tasks(db_session)] == [bots[0].id, bots[2].id]

    # 管理员再点一次：只补上刚才没排上的那一位。
    again = await evacuate_helpers.run(impatient, node, actor)
    assert told(again) == [(bots[0].id, "skipped"), (bots[1].id, "queued"), (bots[2].id, "skipped")]
    assert len(await switch_tasks(db_session)) == 3
