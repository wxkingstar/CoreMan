"""本人的定时任务：执行中删除或修改、重复立即运行、恢复的限制、执行记录里看得到什么。"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from coreman.core import personal_schedules as schedules
from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import (
    BotHumanPartner,
    CronJob,
    CronRun,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.conftest import login_existing
from tests.api.test_cron_job_rules import HeldRelay
from tests.api.test_feishu_personal import setup as feishu_setup
from tests.api.test_personal_schedule_api import (
    URL,
    auth,
    body,
    colleague,
    confirm,
    spoke_in_group,
)
from tests.api.test_personal_schedules import claim, personal_job
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import build_ctx

MY_PAGE = "/api/self-reminders"


async def saved_job(session, bot, user, **kw):
    if await session.get(UserReached, (bot.id, user.id)) is None:
        session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    job = personal_job(bot, user, **kw)
    session.add(job)
    await session.commit()
    return job


async def start(session, engine, job):
    """到点由调度器派出去、被 worker 认领：任务处于执行中。"""
    await session.commit()
    await run_tick(make_session_factory(engine), job.next_run_at)
    task = await claim(session)
    await session.refresh(job)
    assert job.running_task_id == task.id
    return task


@pytest.mark.parametrize("entry", ["assistant", "my_page"])
async def test_deleting_a_running_job_stops_the_round_and_sends_nothing(
    client, app, db_session, db_engine, entry
):
    bot, user, chat = await feishu_setup(db_session, app)
    await spoke_in_group(db_session, bot, "human")
    job = await saved_job(db_session, bot, user, target_chats=["oc_team"])
    headers = await auth(app, chat, user)
    task = await start(db_session, db_engine, job)
    fake = HeldRelay()
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    running = asyncio.create_task(CronRunHandler().run(ctx))
    try:
        async with asyncio.timeout(5):
            await fake.opened.wait()
        if entry == "assistant":
            response = await client.delete(f"{URL}/{job.id}", headers=headers)
        else:
            await login_existing(client, db_session, user)
            response = await client.delete(f"{MY_PAGE}/{job.id}")
        assert response.status_code == 200, response.text
        stopped = await db_session.get(Task, task.id, populate_existing=True)
        assert stopped.cancel_requested_at is not None
        # worker 下一次心跳读到取消就断开模型流。
        await ctx.heartbeat()
        async with asyncio.timeout(5):
            await running
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert fake.aborted == 1
    assert await db_session.scalar(select(CronJob.id)) is None
    # 执行记录留着，只是不再挂在任务上；结果没有发给任何人。
    run = await db_session.scalar(select(CronRun).execution_options(populate_existing=True))
    assert (run.cron_job_id, run.job_name, run.status) == (None, "未读汇总", "failed")
    assert (run.error_message, run.reply) == ("cancelled", None)
    assert await db_session.scalar(select(OutboxItem)) is None


@pytest.mark.parametrize("entry", ["assistant", "admin"])
async def test_deleting_a_job_withdraws_its_question_to_a_colleague(
    client, app, db_session, db_engine, entry
):
    bot, user, chat = await feishu_setup(db_session, app)
    helper = await colleague(db_session, bot, name="库存专家")
    db_session.add(BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="库存"))
    if entry == "assistant":
        owner = user
        job = await saved_job(db_session, bot, owner)
    else:
        owner = await db_session.get(User, bot.created_by)
        db_session.add(
            UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="fs-creator")
        )
        job = await saved_job(db_session, bot, owner, execution_mode="ai", reminder_chat_id=None)
    task = await start(db_session, db_engine, job)
    ask = await human.request_help(
        db_session,
        task=task,
        source=None,
        actor=owner.id,
        target_key=f"human:{helper.id}",
        question="昨天的盘点差异是什么原因？",
        cipher=None,
    )
    await human.send_ask(db_session, ask)
    ask.request_message_id = "om_ask"
    # 发出求助的那一轮已经结束，任务在等同事答复。
    job.running_task_id = None
    await db_session.commit()

    if entry == "assistant":
        response = await client.delete(f"{URL}/{job.id}", headers=await auth(app, chat, user))
    else:
        await login_existing(client, db_session, owner)
        response = await client.delete(
            f"/api/admin/cron-jobs/{job.id}", headers={"If-Match": f'"{job.version}"'}
        )
    assert response.status_code == 200, response.text
    await db_session.refresh(ask)
    assert (ask.status, ask.error) == ("cancelled", "定时任务已删除")
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"human-collaboration:{ask.id}:closed")
    )
    assert "无需再回复" in notice.payload["markdown"]
    assert notice.target["message_id"] == "om_ask"


async def test_a_waiting_or_running_job_cannot_be_run_again(client, app, db_session, db_engine):
    bot, user, chat = await feishu_setup(db_session, app)
    headers = await auth(app, chat, user)
    job = await saved_job(db_session, bot, user, next_run_at=datetime.now(UTC) + timedelta(hours=1))
    first = await client.post(f"{URL}/{job.id}/run", headers=headers)
    assert first.status_code == 200, first.text
    await db_session.refresh(job)
    requested = job.force_run_at
    again = await client.post(f"{URL}/{job.id}/run", headers=headers)
    assert again.status_code == 409, again.text
    assert again.json()["message"] == "任务正在执行或已等待触发"
    await db_session.refresh(job)
    assert job.force_run_at == requested

    await db_session.commit()
    assert await run_tick(make_session_factory(db_engine), requested) == 1
    await db_session.refresh(job)
    assert job.running_task_id is not None and job.force_run_at is None
    # 执行中再点会在这一轮之后又跑一遍、多发一份结果。
    again = await client.post(f"{URL}/{job.id}/run", headers=headers)
    assert again.status_code == 409, again.text
    await db_session.refresh(job)
    assert job.force_run_at is None


async def test_a_once_job_that_already_ran_says_so(client, app, db_session, db_engine):
    bot, user, chat = await feishu_setup(db_session, app)
    headers = await auth(app, chat, user)
    now = datetime.now(UTC)
    job = await saved_job(
        db_session, bot, user, schedule_kind="once", cron_expression="", run_at=now, next_run_at=now
    )
    task = await start(db_session, db_engine, job)
    during = await client.post(f"{URL}/{job.id}/run", headers=headers)
    assert during.status_code == 409, during.text
    assert during.json()["message"] == "一次性任务已执行过"

    fake = FakeRelay("normal")
    await CronRunHandler().run(
        build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    )
    after = await client.post(f"{URL}/{job.id}/run", headers=headers)
    assert after.status_code == 409, after.text
    await db_session.refresh(job)
    assert not job.enabled and job.force_run_at is None


async def test_run_history_shows_results_and_delivery_but_not_other_peoples_private_ones(
    client, app, db_session
):
    bot, user, chat = await feishu_setup(db_session, app)
    manager = await colleague(db_session, bot, name="管理员")
    job = await saved_job(db_session, bot, user)
    another = await saved_job(db_session, bot, user, name="另一个任务")
    items = [
        OutboxItem(
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            target={"chat_id": "oc_private"},
            payload={},
            status=status,
            dedupe_key=f"history:{status}",
        )
        for status in ("sent", "failed")
    ]
    db_session.add_all(items)
    await db_session.flush()
    sent, failed = (item.id for item in items)
    gone = failed + 1000

    async def record(name, **kw):
        row = CronRun(
            **{
                "cron_job_id": job.id,
                "bot_id": bot.id,
                "job_name": name,
                "prompt": "p",
                "status": "success",
                "started_at": datetime.now(UTC),
                "private": True,
                "executed_by": user.id,
                **kw,
            }
        )
        db_session.add(row)
        await db_session.flush()
        return row.id

    limit = 4000
    longer = await record("超长", reply="字" * limit + "尾", delivery={"outbox_ids": [sent]})
    fits = await record("刚好", reply="字" * limit)
    broken = await record(
        "没发到",
        status="failed",
        reply="半截",
        error_message="timeout",
        delivery={"outbox_ids": [failed, gone], "errors": {"group:g": "recipient_unbound"}},
    )
    theirs = await record("别人的私密", reply="只给执行人看", executed_by=manager.id)
    # 没记下执行人的旧记录不算别人的，本人照样能看。
    unknown = await record("没有执行人", reply="早先的结果", executed_by=None)
    await record("另一个任务", reply="不属于这个任务", cron_job_id=another.id)
    shared = await record("别人的公开", reply="谁都能看", executed_by=manager.id, private=False)
    await db_session.commit()

    headers = await auth(app, chat, user)
    response = await client.get(f"{URL}/{job.id}/runs", headers=headers, params={"limit": 20})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["items"]
    assert [row["id"] for row in rows] == [shared, unknown, theirs, broken, fits, longer]
    shown = {row["id"]: row for row in rows}
    assert (shown[longer]["reply"], shown[longer]["truncated"]) == ("字" * limit, True)
    assert shown[longer]["deliveries"] == ["sent"] and shown[longer]["delivery_errors"] == {}
    assert (shown[fits]["reply"], shown[fits]["truncated"]) == ("字" * limit, False)
    assert (shown[broken]["status"], shown[broken]["error"]) == ("failed", "timeout")
    assert shown[broken]["deliveries"] == ["failed", "unknown"]
    assert shown[broken]["delivery_errors"] == {"group:g": "recipient_unbound"}
    assert shown[theirs]["reply"] is None and "只给执行人看" not in response.text
    assert shown[unknown]["reply"] == "早先的结果"
    assert shown[shared]["reply"] == "谁都能看"

    latest = await client.get(f"{URL}/{job.id}/runs", headers=headers, params={"limit": 2})
    assert [row["id"] for row in latest.json()["data"]["items"]] == [shared, unknown]


@pytest.mark.parametrize("busy", ["running", "requested"])
async def test_a_busy_job_cannot_be_edited(client, app, db_session, db_engine, busy):
    bot, user, chat = await feishu_setup(db_session, app)
    headers = await auth(app, chat, user)
    job = await saved_job(db_session, bot, user)
    if busy == "running":
        await start(db_session, db_engine, job)
    else:
        assert (await client.post(f"{URL}/{job.id}/run", headers=headers)).status_code == 200
    change = body(job_id=str(job.id), name="周报汇总")
    refused = await client.post(f"{URL}/drafts", headers=headers, json=change)
    assert refused.status_code == 409, refused.text
    assert refused.json()["message"] == "任务正在执行或等待立即运行，请结束后再改"
    # 没有确认卡片发出来，也就不会有人点它。
    assert await db_session.scalar(select(InteractionState)) is None
    assert await db_session.scalar(select(OutboxItem)) is None


@pytest.mark.parametrize("meanwhile", ["running", "requested", "deleted"])
async def test_confirming_a_change_explains_why_it_no_longer_applies(
    client, app, db_session, db_engine, meanwhile
):
    bot, user, chat = await feishu_setup(db_session, app)
    headers = await auth(app, chat, user)
    job = await saved_job(db_session, bot, user)
    change = body(job_id=str(job.id), name="周报汇总")
    drafted = await client.post(f"{URL}/drafts", headers=headers, json=change)
    assert drafted.status_code == 200, drafted.text
    if meanwhile != "deleted":
        # 只标上执行中或等待执行、不动版本号：单独验证这一道，不让版本检查先拦下来。
        busy = (
            {"running_task_id": chat.id}
            if meanwhile == "running"
            else {"force_run_at": datetime.now(UTC)}
        )
        await db_session.execute(update(CronJob).where(CronJob.id == job.id).values(**busy))
        await db_session.commit()
        reason = "任务正在执行或等待立即运行，请结束后再改"
    else:
        assert (await client.delete(f"{URL}/{job.id}", headers=headers)).status_code == 200
        reason = "这个定时任务已不存在"
    state = await confirm(db_session, db_engine, bot, chat)
    assert state.status == "cancelled"
    card = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert reason in str(card.payload["card"])
    names = (await db_session.scalars(select(CronJob.name))).all()
    assert names == ([] if meanwhile == "deleted" else ["未读汇总"])


async def test_resuming_respects_the_limit_on_active_jobs(client, app, db_session):
    bot, user, _ = await feishu_setup(db_session, app)
    active = [
        await saved_job(db_session, bot, user, name=f"t{index}")
        for index in range(schedules.MAX_ACTIVE)
    ]
    paused = await saved_job(
        db_session, bot, user, name="多出来的", enabled=False, next_run_at=None
    )
    await login_existing(client, db_session, user)
    refused = await client.post(f"{MY_PAGE}/{paused.id}/resume")
    assert refused.status_code == 409, refused.text
    assert f"每人最多保留 {schedules.MAX_ACTIVE} 个" in refused.json()["message"]
    await db_session.refresh(paused)
    assert not paused.enabled and paused.next_run_at is None

    # 腾出一个名额就能恢复，正好用满。
    assert (await client.post(f"{MY_PAGE}/{active[0].id}/pause")).status_code == 200
    resumed = await client.post(f"{MY_PAGE}/{paused.id}/resume")
    assert resumed.status_code == 200, resumed.text
    await db_session.refresh(paused)
    assert paused.enabled and paused.next_run_at > datetime.now(UTC)


@pytest.mark.parametrize("case", ["still_ahead", "time_passed", "already_ran_early"])
async def test_resuming_a_once_job_needs_its_time_to_be_ahead(client, app, db_session, case):
    bot, user, _ = await feishu_setup(db_session, app)
    now = datetime.now(UTC)
    run_at = now + (timedelta(minutes=-1) if case == "time_passed" else timedelta(hours=2))
    job = await saved_job(
        db_session,
        bot,
        user,
        schedule_kind="once",
        cron_expression="",
        run_at=run_at,
        next_run_at=None,
        consumed_at=now if case == "already_ran_early" else None,
        enabled=False,
    )
    await login_existing(client, db_session, user)
    response = await client.post(f"{MY_PAGE}/{job.id}/resume")
    await db_session.refresh(job)
    if case == "still_ahead":
        assert response.status_code == 200, response.text
        assert job.enabled and job.next_run_at == run_at
        return
    assert response.status_code == 409, response.text
    assert response.json()["message"] == "一次性任务的时间已过，请在私聊里重新创建"
    assert not job.enabled and job.next_run_at is None
