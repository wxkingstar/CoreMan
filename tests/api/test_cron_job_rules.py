"""后台定时任务的边界：保存时的校验、谁能删除、执行中能做什么、可选的接收群。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.db.models import (
    Bot,
    BotMember,
    CronJob,
    CronRun,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.conftest import login_as, login_existing
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_cron_handler import claim
from tests.integration.worker_helpers import build_ctx, seed_bot

PATH = "/api/admin/cron-jobs"
GOOD_SCRIPT = 'def should_trigger(ctx):\n    return {"trigger": True, "reason": "ok"}\n'
BAD_SCRIPT = 'import os\ndef should_trigger(ctx):\n    return {"trigger": True}\n'


async def owner_login(client, session):
    """一个机器人和它的创建者：身份已绑定、私聊过机器人，默认接收人可达。"""
    bot, _, _ = await seed_bot(session)
    creator = await session.get(User, bot.created_by)
    session.add(UserIdentity(user_id=creator.id, platform="wecom", platform_user_id="creator"))
    session.add(UserReached(bot_id=bot.id, user_id=creator.id, platform_chat_id="private"))
    await session.commit()
    await login_existing(client, session, creator)
    return bot, creator


def job_body(bot, **kw):
    return {
        "bot_id": str(bot.id),
        "name": "日报",
        "cron_expression": "0 9 * * *",
        "prompt": "汇总昨天的数据",
        **kw,
    }


def once_body(bot, run_at, **kw):
    return job_body(bot, cron_expression="", schedule_kind="once", run_at=run_at.isoformat(), **kw)


async def create(client, session, body):
    response = await client.post(PATH, json=body)
    assert response.status_code == 201, response.text
    return await session.get(CronJob, UUID(response.json()["data"]["id"]))


async def send(client, session, method, job, suffix="", **kw):
    """带上任务当前版本号发一次请求，之后重新读出库里的行。"""
    await session.refresh(job)
    response = await client.request(
        method, f"{PATH}/{job.id}{suffix}", headers={"If-Match": f'"{job.version}"'}, **kw
    )
    if method != "DELETE" or response.status_code != 200:
        await session.refresh(job)
    return response


async def start_now(client, session, engine, job):
    """点「立即运行」并由调度器派出去、被 worker 认领：任务处于执行中。"""
    response = await send(client, session, "POST", job, "/run")
    assert response.status_code == 200, response.text
    # 认领按库里的事务时间比较，先结束这边已经开着的读事务。
    await session.commit()
    await run_tick(make_session_factory(engine), datetime.now(UTC) + timedelta(seconds=1))
    task = await claim(session)
    await session.refresh(job)
    assert job.running_task_id == task.id
    return task


class HeldRelay(FakeRelay):
    """收到模型请求后一直不给第一个字节：这一轮停在执行中，直到调用方断开。"""

    def __init__(self):
        super().__init__("normal", first_byte_delay=60)
        self.opened = asyncio.Event()

    async def _handle(self, request):
        self.opened.set()
        return await super()._handle(request)


async def test_precheck_script_is_checked_when_saving(client, db_session):
    bot, _ = await owner_login(client, db_session)
    # 先存成停用的也一样查，否则之后一点启用就带着坏脚本跑。
    for enabled in (True, False):
        refused = await client.post(
            PATH, json=job_body(bot, precheck_script=BAD_SCRIPT, enabled=enabled)
        )
        assert refused.status_code == 422, refused.text
    assert await db_session.scalar(select(CronJob)) is None

    job = await create(client, db_session, job_body(bot, precheck_script=GOOD_SCRIPT))
    assert job.precheck_script == GOOD_SCRIPT
    refused = await send(
        client, db_session, "PUT", job, json=job_body(bot, precheck_script=BAD_SCRIPT)
    )
    assert refused.status_code == 422, refused.text
    assert job.precheck_script == GOOD_SCRIPT


@pytest.mark.parametrize(
    "case,message",
    [
        ("once_without_time", "请选择包含时区的一次性执行时间"),
        ("expires_before_run", "到期时间必须晚于一次性执行时间"),
        ("expires_at_run", "到期时间必须晚于一次性执行时间"),
        ("recurring_with_run_at", "周期任务不能设置一次性执行时间"),
        ("already_expired", "已过期的任务不能启用"),
    ],
    ids=[
        "once_without_time",
        "expires_before_run",
        "expires_at_run",
        "recurring_with_run_at",
        "already_expired",
    ],
)
async def test_contradictory_times_are_refused(client, db_session, case, message):
    bot, _ = await owner_login(client, db_session)
    now = datetime.now(UTC)
    run_at = now + timedelta(hours=2)
    body = {
        "once_without_time": job_body(bot, schedule_kind="once"),
        "expires_before_run": once_body(
            bot, run_at, expires_at=(run_at - timedelta(minutes=1)).isoformat()
        ),
        "expires_at_run": once_body(bot, run_at, expires_at=run_at.isoformat()),
        "recurring_with_run_at": job_body(bot, run_at=run_at.isoformat()),
        "already_expired": job_body(bot, expires_at=(now - timedelta(minutes=1)).isoformat()),
    }[case]
    response = await client.post(PATH, json=body)
    assert response.status_code == 422, response.text
    assert response.json()["message"] == message
    assert await db_session.scalar(select(CronJob)) is None


async def test_consistent_times_are_saved(client, db_session):
    bot, _ = await owner_login(client, db_session)
    now = datetime.now(UTC)
    run_at = now + timedelta(hours=2)
    once = await create(
        client,
        db_session,
        once_body(bot, run_at, expires_at=(run_at + timedelta(minutes=1)).isoformat()),
    )
    assert once.next_run_at == run_at and once.expires_at > run_at
    # 过期只拦启用：留着一条已过期、停用的任务可以照常改。
    past = (now - timedelta(minutes=1)).isoformat()
    kept = await create(client, db_session, job_body(bot, expires_at=past, enabled=False))
    assert not kept.enabled


async def test_once_job_run_early_cannot_simply_be_switched_back_on(client, db_session, db_engine):
    bot, _ = await owner_login(client, db_session)
    body = once_body(bot, datetime.now(UTC) + timedelta(hours=2))
    job = await create(client, db_session, body)
    # 还没跑过的，停用之后可以原样打开，时间不变。
    assert (await send(client, db_session, "POST", job, "/disable")).status_code == 200
    reopened = await send(client, db_session, "PUT", job, json=body)
    assert reopened.status_code == 200, reopened.text
    assert job.enabled and job.next_run_at == job.run_at

    task = await start_now(client, db_session, db_engine, job)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    await db_session.refresh(job)
    assert job.last_status == "success" and not job.enabled
    # 原定时间还没到，但这一次已经提前跑掉了：原样打开只会显示启用、永远不再执行。
    refused = await send(client, db_session, "PUT", job, json=body)
    assert refused.status_code == 422, refused.text
    assert "重新安排需明确选择新的未来时间" in refused.json()["message"]
    assert not job.enabled
    # 只拦启用：保持停用时仍能改内容，已执行的标记不丢。
    edited = await send(
        client, db_session, "PUT", job, json={**body, "enabled": False, "name": "改名"}
    )
    assert edited.status_code == 200, edited.text
    assert job.name == "改名" and not job.enabled and job.consumed_at is not None


async def test_editing_cannot_move_a_job_to_another_bot(client, db_session):
    bot, creator = await owner_login(client, db_session)
    other = Bot(
        bot_key="support_bot",
        platform="wecom",
        name="客服",
        created_by=creator.id,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/support_bot",
        credentials_enc="unused",
    )
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserReached(bot_id=other.id, user_id=creator.id, platform_chat_id="private-2"))
    await db_session.commit()
    job = await create(client, db_session, job_body(bot))
    response = await send(client, db_session, "PUT", job, json=job_body(other, name="改名"))
    assert response.status_code == 422, response.text
    assert response.json()["message"] == "不能更换任务机器人"
    assert (job.bot_id, job.name) == (bot.id, "日报")


@pytest.mark.parametrize("kind", ["recurring", "timezone", "once"])
async def test_running_job_keeps_its_time_but_accepts_a_new_prompt(
    client, db_session, db_engine, kind
):
    bot, _ = await owner_login(client, db_session)
    run_at = datetime.now(UTC) + timedelta(hours=2)
    body = once_body(bot, run_at) if kind == "once" else job_body(bot)
    job = await create(client, db_session, body)
    await start_now(client, db_session, db_engine, job)

    def schedule():
        return (job.cron_expression, job.timezone, job.run_at, job.next_run_at, job.consumed_at)

    before = schedule()
    moved = {
        "recurring": {"cron_expression": "0 10 * * *"},
        "timezone": {"timezone": "America/New_York"},
        "once": {"run_at": (run_at + timedelta(hours=1)).isoformat()},
    }[kind]
    refused = await send(client, db_session, "PUT", job, json={**body, **moved})
    assert refused.status_code == 409, refused.text
    assert refused.json()["message"] == "执行中不能重新安排时间，请等待本次结束"
    assert schedule() == before

    accepted = await send(client, db_session, "PUT", job, json={**body, "prompt": "只看昨天"})
    assert accepted.status_code == 200, accepted.text
    assert job.prompt == "只看昨天"
    assert schedule() == before


async def test_only_the_creator_deletes_or_sends_test_notifications(client, db_session):
    bot, creator = await owner_login(client, db_session)
    job = await create(client, db_session, job_body(bot, target_users=[str(creator.id)]))
    manager = await login_as(client, db_session)
    db_session.add_all(
        [
            BotMember(bot_id=bot.id, user_id=manager.id),
            UserIdentity(user_id=manager.id, platform="wecom", platform_user_id="manager"),
        ]
    )
    await db_session.commit()
    # 同一机器人的另一位管理员看得到、能停用，但不能替创建者删任务或往他的接收人发消息。
    assert (await client.get(f"{PATH}/{job.id}/runs")).status_code == 200
    refused = await send(client, db_session, "POST", job, "/test-notification")
    assert refused.status_code == 403, refused.text
    assert refused.json()["message"] == "只有任务创建者可以发送测试通知"
    assert await db_session.scalar(select(OutboxItem)) is None
    refused = await send(client, db_session, "DELETE", job)
    assert refused.status_code == 403, refused.text
    assert refused.json()["message"] == "仅创建者可删除任务"

    await login_existing(client, db_session, creator)
    tested = await send(client, db_session, "POST", job, "/test-notification")
    assert tested.status_code == 200, tested.text
    [item] = (await db_session.scalars(select(OutboxItem))).all()
    assert item.target["chat_id"] == "private" and "通知测试" in item.payload["markdown"]
    assert (await send(client, db_session, "DELETE", job)).status_code == 200
    assert await db_session.scalar(select(CronJob.id)) is None


async def test_owning_the_bot_does_not_allow_deleting_someone_elses_job(client, db_session):
    bot, owner = await owner_login(client, db_session)
    manager = await login_as(client, db_session)
    db_session.add_all(
        [
            BotMember(bot_id=bot.id, user_id=manager.id),
            UserIdentity(user_id=manager.id, platform="wecom", platform_user_id="manager"),
            UserReached(bot_id=bot.id, user_id=manager.id, platform_chat_id="private-manager"),
        ]
    )
    await db_session.commit()
    job = await create(client, db_session, job_body(bot))
    await login_existing(client, db_session, owner)
    for method, suffix in (("POST", "/test-notification"), ("DELETE", "")):
        refused = await send(client, db_session, method, job, suffix)
        assert refused.status_code == 403, refused.text
    assert await db_session.scalar(select(CronJob.id)) == job.id
    assert await db_session.scalar(select(OutboxItem)) is None


async def test_cancelling_the_running_round_stops_the_model_and_unlocks_deletion(
    client, db_session, db_engine
):
    bot, creator = await owner_login(client, db_session)
    job = await create(client, db_session, job_body(bot, target_users=[str(creator.id)]))
    task = await start_now(client, db_session, db_engine, job)
    fake = HeldRelay()
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    running = asyncio.create_task(CronRunHandler().run(ctx))
    try:
        async with asyncio.timeout(5):
            await fake.opened.wait()
        # 执行中删除会让这一轮的记录和结果没有归处，要先取消。
        refused = await send(client, db_session, "DELETE", job)
        assert refused.status_code == 409, refused.text
        assert refused.json()["message"] == "执行中的任务不能删除，请先取消运行"

        response = await send(client, db_session, "POST", job, "/cancel-run")
        assert response.status_code == 200, response.text
        requested = await db_session.get(Task, task.id, populate_existing=True)
        assert requested.cancel_requested_at is not None
        assert requested.cancel_reason == "cron_cancelled"
        # worker 下一次心跳读到取消就断开模型流。
        await ctx.heartbeat()
        async with asyncio.timeout(5):
            await running
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert fake.aborted == 1
    run = await db_session.scalar(select(CronRun))
    assert (run.status, run.error_message, run.reply) == ("failed", "cancelled", None)
    await db_session.refresh(requested)
    assert requested.status == "cancelled"
    assert await db_session.scalar(select(OutboxItem)) is None
    await db_session.refresh(job)
    assert job.running_task_id is None and job.enabled
    assert (await send(client, db_session, "DELETE", job)).status_code == 200


async def heard(session, bot, chat_id, chat_type="group"):
    session.add(
        InboundEvent(
            bot_id=bot.id,
            platform=bot.platform,
            platform_msg_id=str(uuid4()),
            kind="message",
            chat_type=chat_type,
            chat_id=chat_id,
            sender_platform_user_id="someone",
            payload={},
            reply_context={},
        )
    )
    await session.commit()


async def test_notification_chats_are_the_groups_this_bot_has_heard_from(
    client, app, db_session, respx_mock
):
    bot, creator = await owner_login(client, db_session)
    bot.platform = "feishu"
    bot.credentials_enc = app.state.cipher.encrypt(
        json.dumps({"app_id": "cli_groups", "app_secret": "synthetic"}), CREDENTIALS_AAD
    )
    db_session.add(
        UserIdentity(user_id=creator.id, platform="feishu", platform_user_id="fs-creator")
    )
    other = Bot(
        bot_key="support_bot",
        platform="feishu",
        name="客服",
        created_by=creator.id,
        model=bot.model,
        working_dir="/data/skills/support_bot",
        credentials_enc="unused",
    )
    db_session.add(other)
    await db_session.commit()
    for chat_id in ("oc_b", "oc_a", "oc_b"):
        await heard(db_session, bot, chat_id)
    await heard(db_session, bot, "oc_direct", chat_type="single")
    await heard(db_session, other, "oc_elsewhere")

    url = f"{PATH}/notification-chats"
    plain = await client.get(url, params={"bot_id": str(bot.id)})
    assert plain.status_code == 200, plain.text
    assert plain.json()["data"] == ["oc_a", "oc_b"]

    # 页面要显示群名：用这个机器人自己的凭证去取，取不到名字的仍按群 ID 列出。
    respx_mock.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
        return_value=httpx.Response(
            200, json={"code": 0, "tenant_access_token": "test", "expire": 3600}
        )
    )
    respx_mock.get("https://open.feishu.cn/open-apis/im/v1/chats/oc_a").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"name": "销售群"}})
    )
    respx_mock.get("https://open.feishu.cn/open-apis/im/v1/chats/oc_b").mock(
        return_value=httpx.Response(403, json={"code": 99991672})
    )
    named = await client.get(url, params={"bot_id": str(bot.id), "details": "true"})
    assert named.json()["data"] == [
        {"id": "oc_a", "name": "销售群"},
        {"id": "oc_b", "name": "oc_b"},
    ]

    await login_as(client, db_session)
    assert (await client.get(url, params={"bot_id": str(bot.id)})).status_code == 403


@pytest.mark.parametrize(
    "field,value",
    [
        ("notify_emails", "ops.example.com"),
        ("notify_emails", "ops@example.com,dev@example.com"),
        ("notify_emails", "ops@example.com;dev@example.com"),
        ("notify_emails", "ops @example.com"),
        ("notify_emails", "<ops@example.com>"),
        ("notify_emails", "ops@example.com\nBcc:dev@example.com"),
        ("notify_emails", "a" * 250 + "@example.com"),
        ("target_chats", "   "),
        ("target_chats", "group\r1"),
    ],
    ids=[
        "no_at",
        "two_in_one",
        "semicolon",
        "space",
        "angle_brackets",
        "line_break",
        "too_long",
        "blank_chat",
        "chat_control",
    ],
)
async def test_malformed_destinations_are_refused(client, db_session, field, value):
    bot, _ = await owner_login(client, db_session)
    # 合法的收件人排在前面：有一个写错就整条不收。
    good = {"notify_emails": "team@example.com", "target_chats": "group-0"}[field]
    response = await client.post(PATH, json=job_body(bot, **{field: [good, value]}))
    assert response.status_code == 422, response.text
    assert await db_session.scalar(select(CronJob)) is None


async def test_repeated_destinations_are_stored_once(client, db_session):
    bot, _ = await owner_login(client, db_session)
    job = await create(
        client,
        db_session,
        job_body(
            bot,
            target_chats=["group-b", "group-a", "group-b"],
            notify_emails=["ops@example.com", "dev@example.com", "ops@example.com"],
        ),
    )
    assert job.target_chats == ["group-b", "group-a"]
    assert job.notify_emails == ["ops@example.com", "dev@example.com"]
