"""本人的凭证与定时任务在两处同时改：后到的按改完之后的样子处理，不改错对象，也不出错。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import personal_schedules as schedules
from coreman.core.db.models import AuditLog, Bot, CronJob, User
from coreman.core.personal_credentials import policy, store
from tests.api.conftest import login_existing
from tests.api.test_personal_credential_ownership import ITEMS, saved
from tests.api.test_personal_schedule_api import URL, auth, feishu_setup
from tests.api.test_personal_schedules import personal_job
from tests.integration.credential_helpers import owner
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.lockstep import at_once

KEY = "DEMO_PIN"


async def in_use(app: Any, session: AsyncSession, bot: Bot, user: User) -> dict[str, str]:
    """这位 AI 员工下一轮拿到的凭证。"""
    found = await store.injected(session, app.state.cipher, bot_id=bot.id, user_id=user.id)
    await session.commit()
    return found.env


async def two_credentials(
    client: Any, app: Any, session: AsyncSession
) -> tuple[Bot, User, Any, Any]:
    """本人有两条同名凭证，AI 员工此刻用的是旧的那条。"""
    bot, user, _, _ = await owner(session)
    newer = await store.create(
        session,
        app.state.cipher,
        user_id=user.id,
        env_key=KEY,
        label="新的",
        secret=True,
        value="pin-new-000111",
    )
    older = await saved(session, app, bot, user, KEY, "pin-old-778899")
    await login_existing(client, session, user)
    return bot, user, older, newer


async def test_a_value_replaced_while_the_employee_moves_to_another_credential(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """另一处正把 AI 员工改用新的那条：换的值要写进它改用的那条，员工才拿得到。"""
    bot, user, older, newer = await two_credentials(client, app, db_session)
    async with uncommitted(db_engine) as first:
        await store.set_bots(first, await first.get(type(newer), newer.id), {bot.id})
        reply, _ = await meanwhile(
            db_engine,
            first,
            lambda _: client.put(
                f"/api/me/credentials/{bot.id}/{KEY}", json={"value": "pin-latest-222"}
            ),
        )
    assert reply.status_code == 200, reply.text
    assert await in_use(app, db_session, bot, user) == {KEY: "pin-latest-222"}
    await db_session.refresh(older)
    kept = app.state.cipher.decrypt(older.value_enc, policy.value_aad(older.id, user.id))
    assert kept == "pin-old-778899"


async def test_unbinding_a_credential_the_employee_no_longer_uses(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """另一处已经把 AI 员工改用新的那条：从旧的那条上去掉它，不能把新的绑定一起删掉。"""
    bot, user, older, newer = await two_credentials(client, app, db_session)
    async with uncommitted(db_engine) as first:
        await store.set_bots(first, await first.get(type(newer), newer.id), {bot.id})
        reply, _ = await meanwhile(
            db_engine,
            first,
            lambda _: client.put(f"{ITEMS}/{older.id}/bots", json={"bot_ids": []}),
        )
    assert reply.status_code == 200, reply.text
    assert await in_use(app, db_session, bot, user) == {KEY: "pin-new-000111"}
    # 什么都没去掉，就不留「解绑」的记录。
    actions = await db_session.scalars(select(AuditLog.action))
    assert "personal_credential.bound" not in list(actions)


async def test_renaming_a_credential_being_deleted_says_it_is_gone(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, user, older, _ = await two_credentials(client, app, db_session)
    async with uncommitted(db_engine) as first:
        assert await store.delete(first, credential_id=older.id, user_id=user.id)
        reply, _ = await meanwhile(
            db_engine,
            first,
            lambda _: client.put(f"{ITEMS}/{older.id}/label", json={"label": "改个名"}),
        )
    assert reply.status_code == 404, reply.text
    assert reply.json()["message"] == "凭证不存在"


async def test_replacing_a_value_being_deleted_records_nothing(
    client: Any, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, user, older, _ = await two_credentials(client, app, db_session)
    async with uncommitted(db_engine) as first:
        assert await store.delete(first, credential_id=older.id, user_id=user.id)
        reply, _ = await meanwhile(
            db_engine,
            first,
            lambda _: client.put(f"{ITEMS}/{older.id}", json={"value": "pin-latest-222"}),
        )
    assert reply.status_code == 404, reply.text
    assert reply.json()["message"] == "凭证不存在"
    assert list(await db_session.scalars(select(AuditLog.action))) == []


async def own_schedule(app: Any, session: AsyncSession) -> tuple[Bot, User, CronJob, Any]:
    bot, user, task = await feishu_setup(session, app)
    job = personal_job(bot, user)
    session.add(job)
    await session.commit()
    return bot, user, job, await auth(app, task, user)


@pytest.mark.parametrize(
    ("steps", "late_code", "reason"),
    [
        (("run", "run"), 409, "任务正在执行或已等待触发"),
        (("pause", "run"), 409, "任务已暂停或过期，先启用再运行"),
        (("delete", "delete"), 404, "定时任务不存在"),
    ],
    ids=["run-twice", "run-while-pausing", "delete-twice"],
)
async def test_a_schedule_changed_twice_at_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    steps: tuple[str, str],
    late_code: int,
    reason: str,
) -> None:
    """后到的要听到确切原因，AI 员工才知道接下来怎么做。"""
    _, _, job, headers = await own_schedule(app, db_session)
    url = f"{URL}/{job.id}"
    replies = await at_once(
        db_engine,
        select(CronJob.id).where(CronJob.id == job.id),
        *(
            client.delete(url, headers=headers)
            if step == "delete"
            else client.post(f"{url}/{step}", headers=headers)
            for step in steps
        ),
    )
    assert [r.status_code for r in replies] == [200, late_code], [r.text for r in replies]
    assert replies[1].json()["message"] == reason


async def test_an_edit_confirmed_while_the_schedule_is_being_run_is_refused(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """本人刚点了立即运行还没落库，又确认了先前的修改：说明正等着运行，不改正要跑的那一份。"""
    bot, user, job, _ = await own_schedule(app, db_session)
    now = datetime.now(UTC)
    draft = {
        **schedules.draft_of(job),
        "action": "update",
        "job_id": str(job.id),
        "job_version": job.version,
        "prompt": "换成新的内容",
        "target_users": [str(user.id)],
        "target_chats": [],
    }

    async def confirm(session: AsyncSession) -> CronJob:
        actor = await session.get(User, user.id)
        its_bot = await session.get(Bot, bot.id)
        assert actor is not None and its_bot is not None
        return await schedules.apply_confirmed(session, its_bot, actor, "oc_private", draft, now)

    async with uncommitted(db_engine) as first:
        running = await first.get(CronJob, job.id)
        assert running is not None
        running.force_run_at, running.force_run_by = now, user.id
        await first.flush()
        with pytest.raises(schedules.ScheduleError) as refused:
            await meanwhile(db_engine, first, confirm)
    assert refused.value.code == "busy"
    await db_session.refresh(job)
    assert job.prompt == "总结我今天的飞书未读消息"
