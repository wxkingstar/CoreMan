"""任务上重复点、几个人同时点：只算一次，不报错。"""

from __future__ import annotations

import asyncio
import json

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Task, User, UserIdentity, UserReached, WorkTask, WorkTaskWatcher
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import tools
from tests.api.conftest import login_as
from tests.api.test_work_task_tools import URL, _call, _setup
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks


async def test_watching_twice_is_the_same_as_once(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    *_, task, _ = await _setup(db_session)
    me = await login_as(client, db_session, role="platform_admin")
    for _ in range(2):
        response = await client.post(f"/api/admin/work-tasks/{task.code}/watch", json={"on": True})
        assert response.status_code == 200, response.text
    watching = await db_session.scalars(
        select(WorkTaskWatcher.work_task_id).where(WorkTaskWatcher.user_id == me.id)
    )
    assert list(watching) == [task.id]


async def test_watching_from_two_windows_at_once_is_not_an_error(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """另一个窗口点的关注还没存完：这一次等它存好，照样算成功，仍只有一条。"""
    *_, task, _ = await _setup(db_session)
    me = await login_as(client, db_session, role="platform_admin")
    async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as other:
        other.add(WorkTaskWatcher(work_task_id=task.id, user_id=me.id))
        await other.flush()
        clicking = asyncio.create_task(
            client.post(f"/api/admin/work-tasks/{task.code}/watch", json={"on": True})
        )
        try:
            await waiting_on_locks(db_engine, [clicking])
            await other.commit()
            response = await clicking
        finally:
            clicking.cancel()
    assert response.status_code == 200, response.text
    watching = await db_session.scalars(
        select(WorkTaskWatcher.work_task_id).where(WorkTaskWatcher.user_id == me.id)
    )
    assert list(watching) == [task.id]


async def test_two_people_starting_the_same_task_start_it_once(
    client: httpx.AsyncClient, app, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """后叫的那位得知已经开工；只排一轮，以先叫的人的身份做。"""
    bot, alice, turn, task, _ = await _setup(db_session)
    carol = User(login_name="carol", display_name="carol", email="carol@example.test")
    db_session.add(carol)
    await db_session.flush()
    for user in (alice, carol):
        pid = f"ou_{user.login_name}"
        db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
        db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=f"oc_{pid}"))
    await db_session.commit()

    async def start(user: User) -> dict:
        token = tools.issue_capability(
            app.state.cipher, task_id=turn.id, bot_id=bot.id, actor_id=user.id, kind="chat"
        )
        response = await client.post(
            URL,
            json=_call("start_task", {"codes": [task.code]}),
            headers={"Authorization": f"Bearer {token}"},
        )
        return json.loads(response.json()["result"]["content"][0]["text"])["results"][0]

    first, second = await at_once(
        db_engine, select(WorkTask).where(WorkTask.id == task.id), start(carol), start(alice)
    )
    assert first["started"] is True
    assert second["started"] is False and "已经开工" in second["reason"]
    queued = select(func.count()).where(Task.session_key == f"work:{task.code}")
    assert await db_session.scalar(queued) == 1
    await db_session.refresh(task)
    assert task.principal_user_id == carol.id
