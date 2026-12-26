"""管理命令：改一项定时任务时其余配置原样保留，以及恢复自己暂停的定时任务。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from coreman.core.crypto import Cipher
from coreman.core.db.models import CronJob, UserIdentity, UserReached
from coreman.core.personal_schedules import MODE as PERSONAL_MODE
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import MASTER, seed_bot

CIPHER = Cipher(MASTER)
WEBHOOK_AAD = "notifications.webhook_url"
WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=demo"
PRECHECK = 'def should_trigger(ctx):\n    return {"trigger": True, "reason": "demo"}\n'
# 命令没给到的配置项，一项都不能变。
COLUMNS = (
    "bot_id",
    "name",
    "cron_expression",
    "schedule_kind",
    "run_at",
    "timezone",
    "prompt",
    "system_prompt",
    "precheck_script",
    "precheck_timeout_seconds",
    "enabled",
    "expires_at",
    "target_users",
    "target_chats",
    "notify_emails",
    "notify_webhook",
)


async def full_job(session, **kw: Any) -> CronJob:
    """每一项都不等于接口默认值的定时任务：漏传任何一项都会被默认值盖掉。"""
    bot, _, _ = await seed_bot(session)
    alice = await add_user(session, "alice")
    session.add_all(
        [
            # 建任务的人和接收人都要有平台身份，接收人还要和这个员工说过话。
            UserIdentity(user_id=bot.created_by, platform="wecom", platform_user_id="c1"),
            UserIdentity(user_id=alice.id, platform="wecom", platform_user_id="a1"),
            UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="a1"),
        ]
    )
    values = {
        "name": "日报",
        "cron_expression": "0 9 * * 1",
        "timezone": "America/New_York",
        "prompt": "汇总昨天的数据",
        "system_prompt": "只用表格回答",
        "precheck_script": PRECHECK,
        "precheck_timeout_seconds": 45,
        "expires_at": datetime(2099, 1, 1, tzinfo=UTC),
        "target_users": [alice.id],
        "target_chats": ["group-1", "group-2"],
        "notify_emails": ["report@example.test"],
        "notify_webhook": True,
    }
    row = CronJob(
        bot_id=bot.id,
        created_by=bot.created_by,
        notify_webhook_url_enc=CIPHER.encrypt(WEBHOOK, WEBHOOK_AAD),
        **{**values, **kw},
    )
    session.add(row)
    await session.commit()
    return row


async def columns(session, row: CronJob) -> dict[str, Any]:
    await session.refresh(row)
    assert row.notify_webhook_url_enc is not None
    return {
        **{key: getattr(row, key) for key in COLUMNS},
        "webhook": CIPHER.decrypt(row.notify_webhook_url_enc, WEBHOOK_AAD),
    }


async def test_renaming_or_toggling_a_job_keeps_everything_else(cli, db_session):  # noqa: F811
    job = await full_job(db_session)
    before = await columns(db_session, job)
    assert before["enabled"] is True and before["webhook"] == WEBHOOK

    code, _, err = await cli("cron", "set", "日报", "--name", "周报", "--as", "creator")
    assert code == 0, err
    renamed = {**before, "name": "周报"}
    assert await columns(db_session, job) == renamed

    assert (await cli("cron", "disable", "周报", "--as", "creator"))[0] == 0
    assert await columns(db_session, job) == {**renamed, "enabled": False}
    # 改停用中的任务不会顺带把它启用。
    code, _, err = await cli("cron", "set", "周报", "--prompt", "只看退货", "--as", "creator")
    assert code == 0, err
    edited = {**renamed, "prompt": "只看退货"}
    assert await columns(db_session, job) == {**edited, "enabled": False}

    code, _, err = await cli("cron", "enable", "周报", "--as", "creator")
    assert code == 0, err
    assert await columns(db_session, job) == edited


async def test_editing_a_one_off_job_keeps_its_run_time(cli, db_session):  # noqa: F811
    run_at = datetime(2098, 5, 1, 1, 30, tzinfo=UTC)
    job = await full_job(
        db_session, schedule_kind="once", run_at=run_at, cron_expression="", next_run_at=run_at
    )
    before = await columns(db_session, job)
    code, _, err = await cli("cron", "set", "日报", "--prompt", "只看退货", "--as", "creator")
    assert code == 0, err
    assert await columns(db_session, job) == {**before, "prompt": "只看退货"}
    assert job.next_run_at == run_at


async def test_a_paused_personal_schedule_can_be_resumed_by_its_owner(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    alice = await add_user(db_session, "alice")
    await add_user(db_session, "bob")
    db_session.add_all(
        [
            UserIdentity(user_id=alice.id, platform="wecom", platform_user_id="a1"),
            UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="a1"),
        ]
    )
    rows = [
        CronJob(
            bot_id=bot.id,
            created_by=alice.id,
            name=name,
            execution_mode=PERSONAL_MODE,
            reminder_chat_id="a1",
            cron_expression="0 9 * * 1",
            prompt="整理周报",
            target_users=[alice.id],
            enabled=False,
        )
        for name in ("周报", "月报")
    ]
    db_session.add_all(rows)
    await db_session.commit()
    job, other = rows

    code, _, err = await cli("reminders", "resume", "周报", "--as", "bob")
    assert code == 1 and "找不到提醒" in err
    started = datetime.now(UTC)
    code, out, err = await cli("reminders", "resume", "周报", "--as", "alice")
    assert code == 0 and f"已恢复 {str(job.id)[:8]}（scheduled）" in out, err
    await db_session.refresh(job)
    await db_session.refresh(other)
    # 暂停时下次执行时间已清空，恢复要重新算出来，否则一直不会触发。
    assert job.enabled is True and job.next_run_at is not None
    assert started < job.next_run_at <= started + timedelta(days=8)
    assert other.enabled is False and other.next_run_at is None
