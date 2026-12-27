"""设置、授权、定时任务被同时改动：先到的先办完，后到的按最新状态处理，不盖掉前一个。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import settings as assistant_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AssistantSettings,
    AuditLog,
    CronJob,
    OAuthGrant,
    Setting,
    Task,
)
from coreman.core.errors import VERSION_CONFLICT
from coreman.runtime.scheduler import reaper
from tests.api.conftest import login_as, login_existing
from tests.api.test_batch_alert import URL as BATCH_ALERT
from tests.api.test_batch_alert import body as batch_alert
from tests.api.test_feishu_personal import setup as feishu_setup
from tests.api.test_mail_and_webhook_delivery import SETTINGS as SMTP
from tests.api.test_oauth_server import tokens
from tests.api.test_personal_schedule_api import URL as SCHEDULES
from tests.api.test_personal_schedule_api import auth
from tests.api.test_personal_schedule_control import saved_job, start
from tests.integration.job_helpers import owner_with_key
from tests.integration.lockstep import at_once, waiting_on_locks
from tests.integration.overlap import alongside, uncommitted

MY_ASSISTANT = "/api/me/assistant"


def smtp(**changes: Any) -> dict[str, Any]:
    return {"host": "smtp.example.com", "sender": "robot@example.com", **changes}


def smtp_saved_by(value: dict[str, Any], cipher: Cipher) -> str:
    """发件人和密码得是同一个人填的，不能一人一半。"""
    who = str(value["sender"]).split("@")[0]
    assert cipher.decrypt(value["password_enc"], "notifications.smtp_password") == f"pw-{who}"
    return who


# 设置键、地址、甲乙各自填的内容、看谁的留下了。
FORMS = [
    pytest.param(
        "notification_smtp",
        SMTP,
        [smtp(sender=f"{who}@example.com", password=f"pw-{who}") for who in ("first", "second")],
        smtp_saved_by,
        id="smtp",
    ),
    pytest.param(
        "batch_alert",
        BATCH_ALERT,
        [batch_alert(threshold=n) for n in (11, 22)],
        lambda value, _: {11: "first", 22: "second"}[value["threshold"]],
        id="batch_alert",
    ),
]


async def _put(client: httpx.AsyncClient, url: str, form: Any, version: int) -> httpx.Response:
    return await client.put(url, json=form, headers={"If-Match": f'"{version}"'})


async def _kept(session: AsyncSession, key: str) -> dict[str, Any]:
    row = await session.get(Setting, key, populate_existing=True)
    assert row is not None
    return dict(row.value)


@pytest.mark.parametrize(("key", "url", "forms", "whose"), FORMS)
async def test_the_later_of_two_saves_is_told_to_refresh(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    app: Any,
    key: str,
    url: str,
    forms: list[Any],
    whose: Any,
) -> None:
    """两位管理员打开同一版后都点了保存：后到的不能悄悄盖掉前一位刚填的地址和密码。"""
    await login_as(client, db_session, role="platform_admin")
    assert (await _put(client, url, forms[1], 0)).status_code == 200

    replies = await at_once(
        db_engine,
        select(Setting.key).where(Setting.key == key),
        *(_put(client, url, form, 1) for form in forms),
    )

    assert [r.status_code for r in replies] == [200, 409], [r.text for r in replies]
    assert replies[1].json()["code"] == VERSION_CONFLICT
    kept = await _kept(db_session, key)
    assert (whose(kept, app.state.cipher), kept["version"]) == ("first", 2)


@pytest.mark.parametrize(("key", "url", "forms", "whose"), FORMS)
async def test_two_first_saves_at_once_leave_one(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    app: Any,
    key: str,
    url: str,
    forms: list[Any],
    whose: Any,
) -> None:
    """还没存过时没有行可锁：两份同时保存，后到的同样是请他刷新，不是报错。"""
    await login_as(client, db_session, role="platform_admin")
    saving: list[asyncio.Task[httpx.Response]] = []
    try:
        async with uncommitted(db_engine) as gate:
            # 占住这个键、最后放弃：两个保存都会停在写入之前或写入那一步。
            gate.add(Setting(key=key, value={}))
            await gate.flush()
            for form in forms:
                saving.append(asyncio.create_task(_put(client, url, form, 0)))
                await waiting_on_locks(db_engine, saving)
            await gate.rollback()
            replies = await asyncio.gather(*saving)
    finally:
        for task in saving:
            task.cancel()
        await asyncio.gather(*saving, return_exceptions=True)

    assert [r.status_code for r in replies] == [200, 409], [r.text for r in replies]
    assert replies[1].json()["code"] == VERSION_CONFLICT
    kept = await _kept(db_session, key)
    assert (whose(kept, app.state.cipher), kept["version"]) == ("first", 1)


async def test_going_on_shift_right_after_pausing_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """一个页面刚点了暂停、另一个页面同时点上班：上班要看到已暂停，不能回「好了」却不上班。"""
    bot, owner = await owner_with_key(db_session)
    await assistant_settings.get(db_session, bot.id)
    await db_session.commit()
    await login_existing(client, db_session, owner)

    paused, on_shift = await at_once(
        db_engine,
        select(AssistantSettings.bot_id).where(AssistantSettings.bot_id == bot.id),
        client.post(f"{MY_ASSISTANT}/pause", json={"paused": True}),
        client.post(f"{MY_ASSISTANT}/shift", json={"state": "on"}),
    )

    assert paused.status_code == 200, paused.text
    assert on_shift.status_code == 409, on_shift.text
    assert "已暂停使用" in on_shift.json()["message"]
    row = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert row is not None and row.paused_at is not None and row.shift_override is None


async def test_revoking_a_grant_twice_at_once_is_recorded_once(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await tokens(client, db_session)
    [grant] = (await client.get("/api/me/oauth-grants")).json()["data"]
    url = f"/api/me/oauth-grants/{grant['id']}"

    replies = await at_once(
        db_engine,
        select(OAuthGrant.id).where(OAuthGrant.id == grant["id"]),
        client.delete(url),
        client.delete(url),
    )

    # 第二次也算撤好了，但审计里只有一次撤销。
    assert [r.status_code for r in replies] == [200, 200]
    logged = await db_session.scalars(
        select(AuditLog.target_id).where(AuditLog.action == "oauth.revoke")
    )
    assert list(logged) == [grant["id"]]


async def test_deleting_a_job_whose_run_was_just_given_up_leaves_that_run_failed(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """执行的进程没了、看护正在收尾时本人删任务：这一轮已经失败，不再记成被人取消。"""
    bot, user, chat = await feishu_setup(db_session, app)
    job = await saved_job(db_session, bot, user)
    headers = await auth(app, chat, user)
    task = await start(db_session, db_engine, job)
    now = datetime.now(UTC)
    task.claimed_at = task.heartbeat_at = now - timedelta(minutes=5)
    await db_session.commit()

    async with uncommitted(db_engine) as watchdog:
        assert await reaper.reap_lost_tasks(watchdog, now) == 1
        deleted, waited = await alongside(
            db_engine,
            watchdog,
            lambda _: client.delete(f"{SCHEDULES}/{job.id}", headers=headers),
        )

    assert waited, "删除没有等看护收完尾"
    assert deleted.status_code == 200, deleted.text
    ended = await db_session.get(Task, task.id, populate_existing=True)
    assert ended is not None
    assert (ended.status, ended.error_code) == ("failed", "worker_lost")
    assert ended.cancel_requested_at is None
    assert (await db_session.scalars(select(CronJob.id))).all() == []
