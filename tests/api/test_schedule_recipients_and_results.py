"""定时任务的结果给谁、谁能让它跑：接收人失效、没绑定平台身份、没私聊过，以及本人看到的结果。"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import delete, select

from coreman.core.cron.delivery import NOTIFY_PART_BYTES, enqueue_result
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    CronJob,
    CronRun,
    OutboxItem,
    PlatformApp,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.wecom import BASE_URL, clear_token_cache
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.scheduler.notifications import deliver_one
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.conftest import login_existing
from tests.api.test_feishu_personal import setup
from tests.api.test_personal_schedules import personal_job
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx, seed_bot

JOBS = "/api/admin/cron-jobs"
HINT = "\n\n请先给机器人「销售」发一句话建立私聊。"


async def run_due(session: Any, engine: Any, now: datetime) -> CronRun:
    """到点、领取、执行，返回执行记录。"""
    assert await run_tick(make_session_factory(engine), now) == 1
    task = await claim(session)
    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(engine, task, relay_client_factory=lambda _: fake.client())
    )
    run = await session.scalar(select(CronRun).where(CronRun.task_id == task.id))
    assert run.status == "success"
    return run


def body(bot: Bot, **extra: Any) -> dict[str, Any]:
    return {
        "bot_id": str(bot.id),
        "name": "日报",
        "cron_expression": "0 9 * * *",
        "prompt": "请生成日报",
        **extra,
    }


# ---- 接收人停用、没绑定 -------------------------------------------------------------------


@pytest.mark.parametrize(
    "case,reason",
    [
        ("disabled", "接收人不存在或已停用"),
        ("missing", "接收人不存在或已停用"),
        ("bootstrap", "接收人不存在或已停用"),
        ("unbound", "接收人尚未绑定该 AI 员工所属平台的身份"),
        ("other_platform", "接收人尚未绑定该 AI 员工所属平台的身份"),
    ],
)
async def test_recipient_who_cannot_receive_is_refused_on_save(
    client, db_session, case, reason
) -> None:
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    reader = User(login_name="reader", display_name="读者")
    db_session.add(reader)
    await db_session.flush()
    platform = "feishu" if case == "other_platform" else "wecom"
    db_session.add_all(
        [
            UserIdentity(user_id=creator.id, platform="wecom", platform_user_id="creator"),
            UserReached(bot_id=bot.id, user_id=reader.id, platform_chat_id="reader-chat"),
        ]
    )
    if case != "unbound":
        db_session.add(
            UserIdentity(user_id=reader.id, platform=platform, platform_user_id="reader")
        )
    if case == "disabled":
        reader.status = "disabled"
    if case == "bootstrap":
        reader.source = "bootstrap"
    await db_session.commit()
    await login_existing(client, db_session, creator)
    target = str(uuid.uuid4()) if case == "missing" else str(reader.id)
    response = await client.post(JOBS, json=body(bot, target_users=[target]))
    assert response.status_code == 422 and reason in response.text
    assert await db_session.scalar(select(CronJob)) is None
    # 先存成停用的草稿不受影响，换好接收人再启用。
    draft = body(bot, target_users=[target], enabled=False)
    assert (await client.post(JOBS, json=draft)).status_code == 201


async def test_recipient_lost_after_saving_is_named_in_the_run(
    client, db_session, db_engine
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now)
    left, unbound, reader = (
        User(login_name=name, display_name=name) for name in ("left", "unbound", "reader")
    )
    db_session.add_all([left, unbound, reader])
    await db_session.flush()
    for user in (left, unbound, reader):
        db_session.add(
            UserReached(bot_id=row.bot_id, user_id=user.id, platform_chat_id=user.login_name)
        )
        if user is not unbound:
            db_session.add(
                UserIdentity(user_id=user.id, platform="wecom", platform_user_id=user.login_name)
            )
    row.target_users = [left.id, unbound.id, reader.id]
    left.status = "disabled"
    await db_session.commit()
    run = await run_due(db_session, db_engine, now)
    # 一个人收不到不连累别人；收不到的人和原因都留在执行记录里。
    items = (await db_session.scalars(select(OutboxItem))).all()
    assert [item.target["chat_id"] for item in items] == ["reader"]
    assert run.delivery == {
        "outbox_ids": [item.id for item in items],
        "errors": {
            f"user:{left.id}": "recipient_disabled",
            f"user:{unbound.id}": "recipient_unbound",
        },
    }
    creator = await db_session.get(User, row.created_by)
    await login_existing(client, db_session, creator)
    listed = (await client.get(JOBS)).json()["data"]["items"][0]
    assert listed["last_status"] == "success" and listed["delivery_status"] == "mixed"


# ---- 没私聊过机器人的人，改走通知应用 -----------------------------------------------------


async def notify_app(session: Any) -> PlatformApp:
    app = PlatformApp(
        platform="wecom",
        name="Notify",
        capabilities=["notify"],
        corp_id="ww1",
        app_id="1000001",
        secret_enc=Cipher(MASTER).encrypt("synthetic-secret", "platform_apps.secret_enc"),
    )
    session.add(app)
    await session.commit()
    return app


async def test_unreached_recipient_gets_the_result_through_the_notify_app(
    db_session, db_engine
) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now)
    app = await notify_app(db_session)
    run = await run_due(db_session, db_engine, now)
    [item] = (await db_session.scalars(select(OutboxItem))).all()
    assert run.delivery["errors"] == {} and run.delivery["outbox_ids"] == [item.id]
    assert item.kind == "notify" and item.target == {
        "platform_app_id": str(app.id),
        "user_id": str(row.created_by),
        "platform_user_id": "creator",
    }
    sent = []

    def accept(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"errcode": 0})

    clear_token_cache()
    with respx.mock(base_url=BASE_URL) as router:
        router.get("/cgi-bin/gettoken").respond(json={"access_token": "t", "expires_in": 7200})
        router.post("/cgi-bin/message/send").mock(side_effect=accept)
        factory = make_session_factory(db_engine)
        while await deliver_one(factory, Cipher(MASTER)):
            pass
    clear_token_cache()
    [request] = sent
    message = json.loads(request.content)
    assert message["touser"] == "creator" and message["agentid"] == 1000001
    # 结果后面跟一句引导：以后就能直接在机器人的私聊里收到。
    text = message["text"]["content"]
    assert message["msgtype"] == "text" and run.reply in text and text.endswith(HINT)
    await db_session.refresh(item)
    assert item.status == "sent"


async def test_long_result_keeps_the_hint_within_the_app_limit(db_session) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now)
    await notify_app(db_session)
    bot = await db_session.get(Bot, row.bot_id)
    content = "报表数据" * 400
    delivery = await enqueue_result(
        db_session,
        bot=bot,
        config={"target_users": [str(row.created_by)]},
        run_id=1,
        content=content,
        cipher=Cipher(MASTER),
    )
    items = (await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))).all()
    texts = [item.payload["content"] for item in items]
    assert len(texts) > 1 and delivery["outbox_ids"] == [item.id for item in items]
    # 平台按 2048 字节截断：引导语要算在里面，否则每条的结尾都会被切掉。
    assert all(len(text.encode()) <= NOTIFY_PART_BYTES and text.endswith(HINT) for text in texts)
    assert "".join(text.removesuffix(HINT) for text in texts) == content


# ---- 没有平台身份的人不能让任务跑起来 -----------------------------------------------------


async def test_admin_without_platform_identity_is_asked_to_bind_first(client, db_session) -> None:
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    # 手工建的账号没有平台身份；绑了别的平台、别人绑了都不算。
    other = User(login_name="other", display_name="别人")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=other.id, platform="wecom", platform_user_id="other"))
    db_session.add(UserIdentity(user_id=creator.id, platform="feishu", platform_user_id="creator"))
    await db_session.commit()
    await login_existing(client, db_session, creator)
    response = await client.post(JOBS, json=body(bot, target_chats=["test-group"]))
    assert response.status_code == 403 and "请先绑定机器人的平台身份" in response.text
    assert await db_session.scalar(select(CronJob)) is None
    db_session.add(UserIdentity(user_id=creator.id, platform="wecom", platform_user_id="creator"))
    await db_session.commit()
    response = await client.post(JOBS, json=body(bot, target_chats=["test-group"]))
    assert response.status_code == 201, response.text


async def test_due_job_without_creator_identity_is_stopped(db_session, db_engine) -> None:
    now = datetime.now(UTC)
    row = await job(db_session, now, target_chats=["test-group"])
    await db_session.execute(delete(UserIdentity))
    await db_session.commit()
    assert await run_tick(make_session_factory(db_engine), now) == 1
    await db_session.refresh(row)
    assert not row.enabled and row.last_status == "skipped" and row.running_task_id is None
    assert await db_session.scalar(select(Task)) is None


async def test_personal_schedule_stops_with_the_owner_identity(
    client, app, db_session, db_engine
) -> None:
    bot, user, _ = await setup(db_session, app)
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    row = personal_job(bot, user)
    db_session.add(row)
    await db_session.execute(delete(UserIdentity).where(UserIdentity.user_id == user.id))
    # 本人在别的平台的身份、别人在这个平台的身份，都不能顶替。
    db_session.add_all(
        [
            UserIdentity(user_id=user.id, platform="wecom", platform_user_id="reader"),
            UserIdentity(user_id=bot.created_by, platform="feishu", platform_user_id="creator"),
        ]
    )
    await db_session.commit()
    assert await run_tick(make_session_factory(db_engine), row.next_run_at) == 1
    await db_session.refresh(row)
    assert not row.enabled and row.last_status == "skipped"
    assert await db_session.scalar(select(Task).where(Task.kind == "cron_run")) is None
    # 页面上也不能再把它打开。
    await login_existing(client, db_session, user)
    response = await client.post(f"/api/self-reminders/{row.id}/resume")
    assert response.status_code == 403, response.text
    await db_session.refresh(row)
    assert not row.enabled


# ---- 「我的提醒」页：最近一次执行 ----------------------------------------------------------


async def test_owner_sees_the_latest_result_and_its_delivery(client, app, db_session) -> None:
    bot, user, _ = await setup(db_session, app)
    row = personal_job(bot, user)
    others = personal_job(bot, await db_session.get(User, bot.created_by))
    db_session.add_all([row, others])
    await db_session.flush()
    await login_existing(client, db_session, user)

    async def finished(
        minutes: int, status: str, delivered: list[str], job: CronJob = row, **values: Any
    ) -> CronRun:
        started = datetime(2026, 9, 18, 1, minutes, tzinfo=UTC)
        items = [
            OutboxItem(
                bot_id=bot.id,
                platform="feishu",
                kind="send",
                target={"chat_id": "oc_private"},
                payload={},
                status=state,
                dedupe_key=f"test:{minutes}:{index}",
            )
            for index, state in enumerate(delivered)
        ]
        db_session.add_all(items)
        await db_session.flush()
        run = CronRun(
            cron_job_id=job.id,
            bot_id=bot.id,
            job_name=job.name,
            prompt=job.prompt,
            status=status,
            started_at=started,
            finished_at=started + timedelta(seconds=30),
            delivery={"outbox_ids": [item.id for item in items]},
            **values,
        )
        db_session.add(run)
        await db_session.commit()
        return run

    async def last_run() -> dict[str, Any]:
        [item] = (await client.get("/api/self-reminders")).json()["data"]
        shown = item["last_run"]
        for key in ("started_at", "finished_at"):
            shown[key] = datetime.fromisoformat(shown[key])
        return shown

    short = await finished(1, "success", ["sent"], reply="结" * 4000)
    assert await last_run() == {
        "status": "success",
        "started_at": short.started_at,
        "finished_at": short.finished_at,
        "reply": "结" * 4000,
        "truncated": False,
        "error": None,
        "deliveries": ["sent"],
    }
    # 同一个机器人上别人的任务随后也跑完了：各看各的。
    await finished(9, "success", ["failed"], others, reply="别人的结果")
    assert (await last_run())["reply"] == short.reply
    long = await finished(2, "success", ["sent", "pending"], reply="果" * 4000 + "看不到的部分")
    shown = await last_run()
    assert shown["reply"] == "果" * 4000 and shown["truncated"] is True
    assert sorted(shown["deliveries"]) == ["pending", "sent"]
    assert shown["started_at"] == long.started_at
    # 失败的那次没有正文：要看得到原因，也不能还显示上一次的结果。
    failed = await finished(3, "failed", [], error_message="empty_stream")
    assert await last_run() == {
        "status": "failed",
        "started_at": failed.started_at,
        "finished_at": failed.finished_at,
        "reply": None,
        "truncated": False,
        "error": "empty_stream",
        "deliveries": [],
    }
