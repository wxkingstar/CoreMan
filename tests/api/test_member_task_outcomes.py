"""成员本机的 Agent 派活：没开成工、被拒、有重名、隔一阵再派同样的活，都要如实返回。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import systems_catalog as router
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.api.test_systems_catalog_member import agent, call, fake, setup

__all__ = ["fake"]

ARGS = {
    "title": "修好价格筛选",
    "brief": "目标：修好筛选\n分支：feat/filter",
    "code_state": "pushed",
}


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router, "_member_limit", router._RateLimit(120))


async def _count(session: AsyncSession, model: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_a_task_that_could_not_start_says_why(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, member, _, access = await setup(db_session)
    # 他没有飞书身份：员工没法以他的身份做事。
    await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == member.id))
    await db_session.commit()
    async with agent(app, access) as client:
        made = await call(client, "task_create", {**ARGS, "assignee": bot.bot_key})
        assert "没有飞书身份" in made["start_error"] and made["status"] == "todo"
        assert made["now"]
        got = await call(client, "task_get", {"code": made["code"]})
        assert got["status"] == "todo" and got["assignee"] == bot.name
        # 只建不开工的没有原因可说。
        held = await call(
            client,
            "task_create",
            {**ARGS, "title": "先放着", "assignee": bot.bot_key, "start": False},
        )
        assert "start_error" not in held
    # 任务留着等人叫，经过里也写着没开成的原因；没有排出哪一轮。
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert row is not None and row.assignee_bot_id == bot.id and row.claimed_at is None
    kinds = await db_session.scalars(
        select(WorkTaskEvent.kind).where(WorkTaskEvent.work_task_id == row.id)
    )
    assert "start_failed" in list(kinds)
    queued = select(Task.id).where(Task.session_key == f"work:{row.code}")
    assert await db_session.scalar(queued) is None


async def test_a_refusal_halfway_leaves_no_task_behind(
    app: Any, db_engine: AsyncEngine, db_session: AsyncSession, fake: Any
) -> None:
    bot, member, _, access = await setup(db_session)
    other = User(login_name="other", display_name="别人")
    db_session.add(other)
    await db_session.commit()
    factory = make_session_factory(db_engine)
    async with (
        asyncio.timeout(20),
        agent(app, access) as client,
        factory() as admin,
        factory() as observer,
    ):
        # 同一个人的建任务要排队：趁它找到了员工、还在排队时，把他移出这位员工的可用名单。
        locked = select(User.id).where(User.id == member.id).with_for_update(key_share=True)
        await admin.execute(locked)
        pid = await admin.scalar(text("SELECT pg_backend_pid()"))
        making = asyncio.create_task(call(client, "task_create", {**ARGS, "assignee": bot.bot_key}))
        try:
            # 查 pg_locks：pg_stat_activity 在一个事务里只取一次，之后才连上的会话看不到。
            waiting = text(
                "SELECT count(*) FROM pg_locks"
                " WHERE NOT granted AND :pid = ANY (pg_blocking_pids(pid))"
            )
            while not await observer.scalar(waiting, {"pid": pid}):
                assert not making.done(), "建任务没有排队"
                await asyncio.sleep(0.01)
            admin.add(BotAllowedUser(bot_id=bot.id, user_id=other.id))
            await admin.commit()
            refused = await making
        finally:
            making.cancel()
    assert refused["error"] == "task_refused" and "可用名单" in refused["message"]
    assert "code" not in refused
    assert await _count(db_session, WorkTask) == 0


def _colleague(bot: Bot, key: str, **fields: Any) -> Bot:
    return Bot(
        **{
            "bot_key": key,
            "platform": "feishu",
            "name": bot.name,
            "created_by": bot.created_by,
            "relay_server_id": bot.relay_server_id,
            "model": bot.model,
            "working_dir": f"/data/skills/{key}",
            "credentials_enc": bot.credentials_enc,
            "env_vars_enc": bot.env_vars_enc,
            **fields,
        }
    )


async def test_same_named_employees_are_left_for_the_person_to_pick(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, _, _, access = await setup(db_session)
    twin = _colleague(bot, "sales_bot_2")
    reserved = _colleague(bot, "sales_bot_3")
    other = User(login_name="other", display_name="别人")
    # 候选里只有同名、在用、他也能用的：名字不同的、停用的、不对他开放的都不列。
    db_session.add_all(
        [
            twin,
            reserved,
            other,
            _colleague(bot, "data_bot", name="数据助手"),
            _colleague(bot, "sales_bot_4", enabled=False),
        ]
    )
    await db_session.flush()
    db_session.add(BotAllowedUser(bot_id=reserved.id, user_id=other.id))
    await db_session.commit()
    async with agent(app, access) as client:
        asked = await call(client, "task_create", {**ARGS, "assignee": bot.name})
        assert asked["error"] == "assignee_ambiguous" and "选一位" in asked["message"]
        assert sorted(c["key"] for c in asked["candidates"]) == ["sales_bot", "sales_bot_2"]
        assert {c["name"] for c in asked["candidates"]} == {bot.name}
        assert await _count(db_session, WorkTask) == 0
        # 用标识再派一次，交给选中的那位。
        made = await call(client, "task_create", {**ARGS, "assignee": "SALES_BOT_2"})
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert row is not None and row.assignee_bot_id == twin.id


async def test_the_same_work_can_be_handed_over_again_later(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, _, _, access = await setup(db_session)
    args = {**ARGS, "assignee": bot.bot_key, "start": False}

    async def row_of(code: str) -> WorkTask:
        row = await db_session.scalar(select(WorkTask).where(WorkTask.code == code))
        assert row is not None
        return row

    async with agent(app, access) as client:
        first = await call(client, "task_create", args)
        row = await row_of(first["code"])
        row.created_at = utcnow() - timedelta(minutes=9)
        await db_session.commit()
        retried = await call(client, "task_create", args)
        assert retried["existing"] is True and retried["code"] == first["code"]
        # 过了 10 分钟再派，就是新的一件（例如每周都派的活），不能把旧的那件还给他。
        row.created_at = utcnow() - timedelta(minutes=11)
        await db_session.commit()
        second = await call(client, "task_create", args)
        assert "existing" not in second and second["code"] != first["code"]
        # 刚做完又派一次同样的，也是新的一件。
        row = await row_of(second["code"])
        row.status, row.closed_at = "done", utcnow()
        await db_session.commit()
        third = await call(client, "task_create", args)
        assert "existing" not in third and third["code"] not in (first["code"], second["code"])
    assert await _count(db_session, WorkTask) == 3


async def test_only_an_exact_repeat_counts_as_a_retry(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, _, _, access = await setup(db_session)
    other = User(login_name="other", display_name="别人")
    db_session.add_all([other, _colleague(bot, "data_bot", name="数据助手")])
    await db_session.commit()
    args = {**ARGS, "assignee": bot.bot_key, "start": False}
    async with agent(app, access) as client:
        first = await call(client, "task_create", args)
        codes = {first["code"]}
        for changed in ({"title": "修好排序"}, {"brief": "换个目标"}, {"assignee": "data_bot"}):
            made = await call(client, "task_create", {**args, **changed})
            assert "existing" not in made, changed
            codes.add(made["code"])
        # 别人刚派过一模一样的活，不能把别人的那件当成他的。
        row = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
        assert row is not None
        row.requester_user_id = other.id
        await db_session.commit()
        mine = await call(client, "task_create", args)
        assert "existing" not in mine
        codes.add(mine["code"])
    assert len(codes) == await _count(db_session, WorkTask) == 5


async def test_work_can_be_handed_over_without_acceptance(
    app: Any, db_session: AsyncSession, fake: Any
) -> None:
    bot, member, _, access = await setup(db_session)
    args = {**ARGS, "assignee": bot.bot_key, "start": False, "review": False}
    async with agent(app, access) as client:
        made = await call(client, "task_create", args)
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert row is not None and row.principal_user_id == member.id
    assert row.review_required is False and row.reviewer_user_id is None
