"""人正点着暂停、取消，还没写完，平台同时要叫员工接着做：以人的为准，不冲掉、不多排一轮。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Task, User, WorkTask, WorkTaskFeishuGrant
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import execute, retest
from coreman.core.work_tasks import feishu_access as fa
from tests.api.test_work_task_feishu_access import ask, fresh, only_grant, queued, scene
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.test_work_task_progress import BASE, _setup

PAUSED = {"kind": "paused", "human_text": "他暂停了"}
STOPS = [
    pytest.param("waiting", PAUSED, id="paused"),
    pytest.param("cancelled", None, id="cancelled"),
]


async def _while_he_stops(
    db_engine: AsyncEngine,
    row_id: int,
    status: str,
    waiting_on: dict[str, Any] | None,
    step: Callable[[AsyncSession], Awaitable[Any]],
) -> None:
    """他改好了还没提交时，另一个进程做 `step`；它停在这一行的锁上以后才提交他的。"""
    factory = make_session_factory(db_engine)

    async def other() -> None:
        async with factory() as session:
            await step(session)
            await session.commit()

    async with asyncio.timeout(TIMEOUT), factory() as person:
        mine = await person.get(WorkTask, row_id, with_for_update=True)
        mine.status, mine.waiting_on = status, waiting_on
        await person.flush()
        running = asyncio.create_task(other())
        try:
            await waiting_on_locks(db_engine, [running])
            await person.commit()
            await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(("status", "waiting_on"), STOPS)
@pytest.mark.parametrize("agrees", [True, False])
async def test_answering_the_feishu_card(app, db_session, db_engine, status, waiting_on, agrees):
    """点「同意以我的身份操作飞书」（或不同意）。"""
    bot, user, row, turn = await scene(db_session, app)
    await ask(db_session, app, row, bot, turn)
    grant_id, user_id, row_id = (await only_grant(db_session)).id, user.id, row.id
    turn.status = "succeeded"
    await db_session.commit()

    async def answers(session: AsyncSession) -> None:
        mine = await session.get(WorkTaskFeishuGrant, grant_id, with_for_update=True)
        # 前面不加锁读过这件事，还拿在手里。
        seen = await session.get(WorkTask, row_id)
        if agrees:
            await fa.activate(session, mine, await session.get(User, user_id))
        else:
            await fa.close(session, mine, "declined", "本人不同意", "他不同意")
        assert seen is not None

    await _while_he_stops(db_engine, row_id, status, waiting_on, answers)
    row = await fresh(db_session, WorkTask, row_id)
    kept = row.waiting_on and {k: row.waiting_on[k] for k in PAUSED}
    assert (row.status, kept) == (status, waiting_on)
    assert await queued(db_session, row) == []
    # 他点的照样记下。
    assert (await only_grant(db_session)).status == ("active" if agrees else "declined")


@pytest.mark.parametrize(("status", "waiting_on"), STOPS)
@pytest.mark.parametrize("way", ["comment", "retest", "batch"])
async def test_other_news_for_the_same_task(
    db_session, db_engine, monkeypatch: pytest.MonkeyPatch, status, waiting_on, way
):
    """子任务上补了话、要安排复测、直接写测试系统的一批停下了。"""
    settings = SimpleNamespace(public_base_url=BASE)
    monkeypatch.setattr(work_writes, "get_settings", lambda: settings)
    lead, helper, alice, root = await _setup(db_session)
    before = {"kind": "writes" if way == "batch" else "human", "human_text": "等着"}
    root.status, root.waiting_on = "waiting", before
    child = WorkTask(
        title="改页面",
        status="done",
        parent_id=root.id,
        root_id=root.id,
        depth=1,
        assignee_bot_id=helper.id,
        principal_user_id=alice.id,
    )
    db_session.add(child)
    turn = Task(bot_id=helper.id, kind="chat", session_key="x", status="succeeded", payload={})
    db_session.add(turn)
    await db_session.flush()
    turn.payload = {"work_task_id": root.id}
    await db_session.commit()
    root_id, child_id, alice_id, turn_id = root.id, child.id, alice.id, turn.id

    async def news(session: AsyncSession) -> None:
        # 三处都是先不加锁读到这件事，再锁住它。
        seen = await session.get(WorkTask, root_id)
        mine = await session.get(WorkTask, child_id)
        if way == "comment":
            await execute.tell_parent(session, mine, await session.get(User, alice_id), "再改改")
        elif way == "retest":
            await retest._tell_lead(session, mine, "没找到人", again=False)
        else:
            state: Any = SimpleNamespace(id=1, state={"origin_task_id": turn_id})
            assert await work_writes.left_off(session, state, "改价", done=1, rest=2)
        assert seen is not None

    await _while_he_stops(db_engine, root_id, status, waiting_on, news)
    root = await fresh(db_session, WorkTask, root_id)
    kept = root.waiting_on and {k: root.waiting_on[k] for k in PAUSED}
    assert (root.status, kept) == (status, waiting_on)
    turns = await db_session.scalars(select(Task).where(Task.session_key == f"work:{root.code}"))
    assert turns.all() == []
