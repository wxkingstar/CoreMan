"""定时任务跟着「现在还管不管这位员工」走：不再是协作者、没绑平台身份的人都动不了。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import (
    BotMember,
    CronJob,
    CronRun,
    InboundEvent,
    OutboxItem,
    UserIdentity,
    UserReached,
)
from coreman.core.i18n.messages import msg
from coreman.core.personal_schedules import MODE as PERSONAL_MODE
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.integration.assistant_helpers import seed_standard
from tests.integration.worker_helpers import seed_bot

PATH = "/api/admin/cron-jobs"


@pytest.mark.parametrize(
    ("method", "suffix"), [("DELETE", ""), ("POST", "/test-notification")], ids=["delete", "test"]
)
async def test_former_collaborator_no_longer_controls_the_job_they_created(
    client: httpx.AsyncClient, db_session: AsyncSession, method: str, suffix: str
) -> None:
    bot, _, _ = await seed_bot(db_session)
    other = await seed_standard(db_session)
    helper = await login_as(client, db_session)
    member = BotMember(bot_id=bot.id, user_id=helper.id)
    job = CronJob(
        bot_id=bot.id,
        name="日报",
        cron_expression="0 9 * * *",
        prompt="写日报",
        created_by=helper.id,
        target_users=[str(helper.id)],
    )
    db_session.add_all(
        [
            member,
            # 还管着别的员工也不算数。
            BotMember(bot_id=other.id, user_id=helper.id),
            job,
            UserIdentity(user_id=helper.id, platform="wecom", platform_user_id="helper"),
            UserReached(bot_id=bot.id, user_id=helper.id, platform_chat_id="private"),
        ]
    )
    await db_session.commit()
    job_id, bot_id, helper_id = job.id, bot.id, helper.id
    request = (method, f"{PATH}/{job_id}{suffix}")
    match = {"If-Match": f'"{job.version}"'}

    await db_session.execute(delete(BotMember).where(BotMember.bot_id == bot_id))
    await db_session.commit()
    refused = await client.request(*request, headers=match)
    assert refused.status_code == 403, refused.text
    assert await db_session.scalar(select(CronJob.id)) == job_id
    assert await db_session.scalar(select(OutboxItem.id)) is None

    # 加回协作者后同样的请求做得成：刚才被拒只因为不再管这位员工。
    db_session.add(BotMember(bot_id=bot_id, user_id=helper_id))
    await db_session.commit()
    done = await client.request(*request, headers=match)
    assert done.status_code == 200, done.text


async def test_personal_job_can_only_be_stopped_from_the_console(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """以本人身份跑的任务不归后台管：创建者本人在后台也只能停用，删除和测试通知都当它不存在。"""
    bot, _, _ = await seed_bot(db_session)
    helper = await login_as(client, db_session)
    job = CronJob(
        bot_id=bot.id,
        name="日报",
        cron_expression="0 9 * * *",
        prompt="写日报",
        created_by=helper.id,
        target_users=[str(helper.id)],
        execution_mode=PERSONAL_MODE,
    )
    db_session.add_all(
        [
            job,
            BotMember(bot_id=bot.id, user_id=helper.id),
            UserIdentity(user_id=helper.id, platform="wecom", platform_user_id="helper"),
            UserReached(bot_id=bot.id, user_id=helper.id, platform_chat_id="private"),
        ]
    )
    await db_session.commit()
    url, match = f"{PATH}/{job.id}", {"If-Match": f'"{job.version}"'}
    for method, suffix in (("DELETE", ""), ("POST", "/test-notification")):
        refused = await client.request(method, url + suffix, headers=match)
        assert refused.status_code == 404, refused.text
    assert await db_session.scalar(select(OutboxItem.id)) is None
    stopped = await client.post(f"{url}/disable", headers=match)
    assert stopped.status_code == 200, stopped.text
    await db_session.refresh(job)
    assert job.enabled is False


async def test_group_choices_need_the_platform_identity(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    helper = await login_as(client, db_session)
    # 绑了别的平台不算。
    db_session.add_all(
        [
            BotMember(bot_id=bot.id, user_id=helper.id),
            UserIdentity(user_id=helper.id, platform="feishu", platform_user_id="helper"),
            InboundEvent(
                bot_id=bot.id,
                platform="wecom",
                platform_msg_id="m1",
                kind="message",
                chat_type="group",
                chat_id="group-1",
                payload={},
                reply_context={},
            ),
        ]
    )
    await db_session.commit()
    params = {"bot_id": str(bot.id)}
    refused = await client.get(f"{PATH}/notification-chats", params=params)
    assert refused.status_code == 403 and "group-1" not in refused.text
    assert "绑定" in refused.json()["message"]
    db_session.add(UserIdentity(user_id=helper.id, platform="wecom", platform_user_id="helper"))
    await db_session.commit()
    listed = await client.get(f"{PATH}/notification-chats", params=params)
    assert listed.json()["data"] == ["group-1"]


async def test_disabling_a_failing_job_tells_the_others(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """接连失败时停用：群里收过失败提醒，告诉他们没有下文了；没在失败的不说。列表写明没推送的原因。"""
    bot, _, _ = await seed_bot(db_session)
    helper = await login_as(client, db_session)
    db_session.add_all(
        [
            BotMember(bot_id=bot.id, user_id=helper.id),
            UserIdentity(user_id=helper.id, platform="wecom", platform_user_id="helper"),
        ]
    )
    failing, healthy = (
        CronJob(
            bot_id=bot.id,
            name=name,
            cron_expression="0 9 * * *",
            prompt="写日报",
            created_by=helper.id,
            target_chats=["group-1"],
        )
        for name in ("日报", "周报")
    )
    db_session.add_all([failing, healthy])
    await db_session.flush()
    db_session.add(
        CronRun(
            cron_job_id=failing.id,
            bot_id=bot.id,
            job_name="日报",
            status="failed",
            prompt="写日报",
            started_at=utcnow(),
            delivery={"quiet": "repeated_failure"},
        )
    )
    await db_session.commit()
    listed = (await client.get(PATH)).json()["data"]["items"]
    assert {i["name"]: i["delivery_status"] for i in listed} == {
        "日报": "repeated_failure",
        "周报": "no_run",
    }
    for job in (failing, healthy):
        headers = {"If-Match": f'"{job.version}"'}
        done = await client.post(f"{PATH}/{job.id}/disable", headers=headers)
        assert done.status_code == 200, done.text
    [item] = list(await db_session.scalars(select(OutboxItem)))
    assert item.target == {"chat_id": "group-1"}
    assert item.payload["markdown"] == msg("cron_stopped", name="日报", bot=bot.name, count=1)
