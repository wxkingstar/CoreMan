"""本人定时任务的边界：到期自动停、一次性只跑一次、凭据过期、名单收回、列表只含本人、数量上限。"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from coreman.core import personal_schedules as schedules
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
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
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_personal import URL as TOOLS_URL
from tests.api.test_feishu_personal import headers as tool_headers
from tests.api.test_feishu_personal import rpc, setup, value
from tests.api.test_personal_schedule_api import (
    URL,
    auth,
    body,
    colleague,
    confirm,
    feishu_group_turn,
    spoke_in_group,
)
from tests.api.test_personal_schedules import click, personal_job, run_due
from tests.integration.worker_helpers import build_ctx

BEIJING = ZoneInfo("Asia/Shanghai")


def later(**delta):
    return datetime.now(UTC).replace(microsecond=0) + timedelta(**delta)


def beijing(at):
    return at.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M")


async def count(session, model, *where):
    return await session.scalar(select(func.count()).select_from(model).where(*where))


async def another_bot(session, bot):
    row = Bot(
        bot_key="other_bot",
        platform="feishu",
        name="另一个机器人",
        created_by=bot.created_by,
        model=bot.model,
        working_dir="/data/skills/other_bot",
        credentials_enc=bot.credentials_enc,
    )
    session.add(row)
    await session.flush()
    return row


async def drafted(client, app, db_session, **kw):
    """本人在私聊里提一条草稿，返回 (机器人, 本人, 来源任务, 接口数据, 确认卡正文)。"""
    bot, user, task = await setup(db_session, app)
    response = await client.post(
        URL + "/drafts", headers=await auth(app, task, user), json=body(**kw)
    )
    assert response.status_code == 200, response.text
    card = await db_session.scalar(select(OutboxItem))
    summary = card.payload["card"]["body"]["elements"][0]["content"]
    return bot, user, task, response.json()["data"], summary


# ---- 到期时间 ----------------------------------------------------------------------------


async def test_recurring_schedule_stops_at_the_end_time_on_the_card(
    client, app, db_session, db_engine
):
    ends = later(hours=3)
    bot, _, task, _, summary = await drafted(
        client, app, db_session, cron_expression="0 * * * *", expires_at=ends.isoformat()
    )
    assert f"到期：{beijing(ends)}" in summary.splitlines()
    await confirm(db_session, db_engine, bot, task)
    job = await db_session.scalar(select(CronJob))
    assert job.enabled and job.expires_at == ends
    await db_session.commit()

    # 到期前照常执行，之后还开着；到期那一刻停掉，不再排新的执行。
    await run_due(db_session, db_engine, job)
    assert (await db_session.scalar(select(CronRun))).status == "success"
    await db_session.refresh(job)
    assert job.enabled
    await run_tick(make_session_factory(db_engine), ends)
    await db_session.refresh(job)
    assert not job.enabled
    assert await count(db_session, Task, Task.kind == "cron_run") == 1


async def test_card_mentions_no_end_time_unless_asked(client, app, db_session, db_engine):
    bot, _, task, _, summary = await drafted(client, app, db_session)
    assert "到期" not in summary
    await confirm(db_session, db_engine, bot, task)
    job = await db_session.scalar(select(CronJob))
    assert job.enabled and job.expires_at is None


async def test_paused_schedule_keeps_its_end_time_when_resumed(client, app, db_session, db_engine):
    ends = later(days=30)
    bot, user, task, _, _ = await drafted(client, app, db_session, expires_at=ends.isoformat())
    await confirm(db_session, db_engine, bot, task)
    job = await db_session.scalar(select(CronJob))
    headers = await auth(app, task, user)
    assert (await client.post(f"{URL}/{job.id}/pause", headers=headers)).status_code == 200
    await db_session.execute(OutboxItem.__table__.delete())
    await db_session.commit()
    assert (await client.post(f"{URL}/{job.id}/resume", headers=headers)).status_code == 200
    card = await db_session.scalar(select(OutboxItem))
    summary = card.payload["card"]["body"]["elements"][0]["content"]
    assert f"到期：{beijing(ends)}" in summary.splitlines()
    await confirm(db_session, db_engine, bot, task)
    await db_session.refresh(job)
    assert job.enabled and job.expires_at == ends


@pytest.mark.parametrize("case", ["past", "no_zone", "before_the_run", "at_the_run"])
async def test_unusable_end_time_is_refused(client, app, db_session, case):
    bot, user, task = await setup(db_session, app)
    run_at = later(hours=2)
    once = {"cron_expression": None, "run_at": run_at.isoformat()}
    arguments, error = {
        "past": ({"expires_at": later(minutes=-1).isoformat()}, "invalid_expiry"),
        "no_zone": (
            {"expires_at": later(days=3).replace(tzinfo=None).isoformat()},
            "invalid_schedule",
        ),
        "before_the_run": (
            {**once, "expires_at": (run_at - timedelta(hours=1)).isoformat()},
            "invalid_expiry",
        ),
        "at_the_run": ({**once, "expires_at": run_at.isoformat()}, "invalid_expiry"),
    }[case]
    response = await client.post(
        URL + "/drafts", headers=await auth(app, task, user), json=body(**arguments)
    )
    assert response.status_code == 422
    assert response.json()["errors"] == [{"type": error}]
    assert await count(db_session, InteractionState) == 0
    assert await count(db_session, OutboxItem) == 0


async def test_end_time_that_passed_before_the_click_creates_nothing(
    client, app, db_session, db_engine
):
    bot, _, task, _, _ = await drafted(
        client, app, db_session, expires_at=later(minutes=10).isoformat()
    )
    # 等于草稿放了一阵才点：卡片还没过期，任务的到期时间已经过了。
    state = await db_session.scalar(select(InteractionState))
    state.state = {**state.state, "expires_at": later(minutes=-1).isoformat()}
    await db_session.commit()
    state = await confirm(db_session, db_engine, bot, task)
    assert state.status == "cancelled"
    assert await count(db_session, CronJob) == 0
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert "到期时间需要晚于现在" in update.payload["card"]["body"]["elements"][0]["content"]


# ---- 一次性任务 --------------------------------------------------------------------------


async def test_one_off_schedule_runs_once_from_draft_to_result(client, app, db_session, db_engine):
    run_at, ends = later(hours=2), later(hours=3)
    shown = f"一次性，{beijing(run_at)}（北京时间）"
    bot, user, task, data, summary = await drafted(
        client,
        app,
        db_session,
        name="查一下",
        cron_expression=None,
        run_at=run_at.astimezone(BEIJING).isoformat(),
        expires_at=ends.isoformat(),
    )
    assert data["schedule"] == shown and data["next_runs"] == [beijing(run_at)]
    assert f"执行时间：{shown}" in summary.splitlines()
    assert f"接下来：{beijing(run_at)}" in summary.splitlines()

    state = await confirm(db_session, db_engine, bot, task)
    assert state.status == "submitted"
    update = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert shown in update.payload["card"]["body"]["elements"][0]["content"]
    job = await db_session.scalar(select(CronJob))
    assert (job.created_by, job.schedule_kind, job.enabled) == (user.id, "once", True)
    assert job.run_at == job.next_run_at == run_at and job.expires_at == ends

    # 没到点不跑；到点跑一次，结果发回本人私聊。
    factory = make_session_factory(db_engine)
    assert await run_tick(factory, run_at - timedelta(minutes=1)) == 0
    await db_session.execute(OutboxItem.__table__.delete())
    await db_session.commit()
    _, relay = await run_due(db_session, db_engine, job)
    assert len(relay.requests) == 1
    run = await db_session.scalar(select(CronRun))
    assert run.status == "success", run.error_message
    [sent] = (await db_session.scalars(select(OutboxItem))).all()
    assert sent.target["chat_id"] == "oc_private" and run.reply in sent.payload["markdown"]

    # 跑完就停用，之后再到点也不重复。
    await db_session.refresh(job)
    assert not job.enabled and job.consumed_at is not None and job.next_run_at is None
    for after in (timedelta(0), timedelta(minutes=1), timedelta(days=1)):
        assert await run_tick(factory, run_at + after) == 0
    assert await count(db_session, Task, Task.kind == "cron_run") == 1


async def test_one_off_card_speaks_in_the_time_zone_asked_for(client, app, db_session):
    run_at, ends = later(hours=2), later(hours=3)
    pacific = ZoneInfo("America/Los_Angeles")
    at, until = (moment.astimezone(pacific).strftime("%Y-%m-%d %H:%M") for moment in (run_at, ends))
    *_, summary = await drafted(
        client,
        app,
        db_session,
        cron_expression=None,
        run_at=run_at.isoformat(),
        expires_at=ends.isoformat(),
        timezone="America/Los_Angeles",
    )
    lines = summary.splitlines()
    assert f"执行时间：一次性，{at}（美西时间）" in lines
    assert f"接下来：{at}" in lines and f"到期：{until}" in lines


# ---- 凭据 --------------------------------------------------------------------------------


async def test_capability_expires_half_an_hour_after_it_was_issued(
    client, app, db_session, monkeypatch
):
    _, user, task = await setup(db_session, app)
    headers = await auth(app, task, user)
    issued = schedules.time.time()
    clock = SimpleNamespace(now=issued)
    monkeypatch.setattr(schedules, "time", SimpleNamespace(time=lambda: clock.now))
    clock.now = issued + 29 * 60
    assert (await client.get(URL, headers=headers)).status_code == 200
    # 那一轮任务还在进行、会话也没换：到了时间照样失效。
    clock.now = issued + 31 * 60
    assert (await client.get(URL, headers=headers)).status_code == 401


async def test_requests_sent_by_a_browser_page_are_refused(client, app, db_session):
    _, user, task = await setup(db_session, app)
    headers = await auth(app, task, user)
    assert (await client.get(URL, headers=headers)).status_code == 200
    page = {**headers, "Origin": "https://page.example.com"}
    assert (await client.get(URL, headers=page)).status_code == 403
    assert (await client.post(URL + "/drafts", headers=page, json=body())).status_code == 403
    assert await count(db_session, InteractionState) == 0


# ---- 群里的发言人 ------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["removed", "bot_disabled"])
async def test_group_speaker_loses_schedules_once_access_is_revoked(
    client, app, db_session, db_engine, change
):
    bot, user, _ = await setup(db_session, app)
    other = await colleague(db_session, bot)
    db_session.add_all([BotAllowedUser(bot_id=bot.id, user_id=u.id) for u in (user, other)])
    # 别的机器人的名单不管这个机器人。
    elsewhere = await another_bot(db_session, bot)
    db_session.add(BotAllowedUser(bot_id=elsewhere.id, user_id=user.id))
    await db_session.commit()
    task = await feishu_group_turn(db_session, bot)
    headers = await auth(app, task, user)
    # 在名单里：能提草稿，卡片发到群里。
    assert (await client.post(URL + "/drafts", headers=headers, json=body())).status_code == 200
    state = await db_session.scalar(select(InteractionState))

    if change == "removed":
        await db_session.execute(
            BotAllowedUser.__table__.delete().where(
                BotAllowedUser.bot_id == bot.id, BotAllowedUser.user_id == user.id
            )
        )
    else:
        (await db_session.get(Bot, bot.id)).enabled = False
    await db_session.commit()
    # 这一轮还没结束，但已经不能用这个机器人：查看、再提草稿、点之前那张卡都不行。
    assert (await client.get(URL, headers=headers)).status_code == 403
    assert (await client.post(URL + "/drafts", headers=headers, json=body())).status_code == 403
    assert await count(db_session, InteractionState) == 1
    pressed = await click(db_session, bot, task, "confirm", state.id, chat_id="oc_group")
    await CardActionHandler().run(build_ctx(db_engine, pressed))
    await db_session.refresh(state)
    assert state.status != "submitted"
    assert await count(db_session, CronJob) == 0


# ---- 模型工具列出任务 --------------------------------------------------------------------


async def test_list_tool_returns_only_the_speakers_own_schedules(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    other = await colleague(db_session, bot)
    elsewhere = await another_bot(db_session, bot)
    now = datetime.now(UTC)
    remind_at = datetime(2030, 1, 2, 1, 30, tzinfo=UTC)
    reminder = {
        "name": "本人提醒",
        "execution_mode": "self_reminder",
        "schedule_kind": "once",
        "cron_expression": "",
        "run_at": remind_at,
        "next_run_at": remind_at,
    }
    db_session.add_all(
        [
            personal_job(
                bot,
                user,
                name="每日汇总",
                next_run_at=datetime(2030, 1, 1, 1, tzinfo=UTC),
                last_status="success",
                created_at=now,
            ),
            personal_job(
                bot,
                user,
                name="停掉的周报",
                cron_expression="0 9 * * 1",
                timezone="America/Los_Angeles",
                enabled=False,
                created_at=now,
            ),
            personal_job(
                bot, user, **reminder, prompt="喝水", created_at=now - timedelta(minutes=1)
            ),
            # 下面这些都不该出现：提醒已经用掉、别人的任务与提醒、本人在别的机器人上的任务、
            # 本人在管理台建的任务。
            personal_job(bot, user, **reminder, prompt="已经提醒过", enabled=False),
            personal_job(bot, other, name="别人的任务", target_users=[other.id]),
            personal_job(bot, other, **reminder, prompt="别人的提醒", target_users=[other.id]),
            personal_job(elsewhere, user, name="别处的任务"),
            personal_job(bot, user, name="管理台的任务", execution_mode="ai"),
        ]
    )
    await db_session.commit()
    listed = value(
        await client.post(
            TOOLS_URL, headers=await tool_headers(app, task, user), json=rpc("schedule_list")
        )
    )
    assert listed["items"] == [
        {
            "type": "定时任务",
            "name": "每日汇总",
            "schedule": "周期，cron `0 9 * * *`（北京时间）",
            "enabled": True,
            "next_run": "2030-01-01 09:00",
            "last_status": "success",
        },
        {
            "type": "一次性提醒",
            "name": "喝水",
            "schedule": "一次性，2030-01-02 09:30（北京时间）",
            "enabled": True,
            "next_run": "2030-01-02 09:30",
            "last_status": None,
        },
        {
            "type": "定时任务",
            "name": "停掉的周报",
            "schedule": "周期，cron `0 9 * * 1`（美西时间）",
            "enabled": False,
            "next_run": None,
            "last_status": None,
        },
    ]


# ---- 数量上限与接收人 --------------------------------------------------------------------


async def test_a_sixth_unanswered_draft_sends_no_more_cards(client, app, db_session):
    bot, user, task = await setup(db_session, app)
    other = await colleague(db_session, bot)
    headers = await auth(app, task, user)

    async def propose():
        return await client.post(URL + "/drafts", headers=headers, json=body())

    for _ in range(5):
        assert (await propose()).status_code == 200
    refused = await propose()
    assert refused.status_code == 422
    assert refused.json()["errors"] == [{"type": "too_many_pending"}]
    assert await count(db_session, InteractionState) == 5
    assert await count(db_session, OutboxItem) == 5

    # 只数本人在这个机器人上还等着点的：取消的、过了有效期的、别处的、别人的都不占名额。
    first, second, third, *_ = (await db_session.scalars(select(InteractionState))).all()
    first.status = "cancelled"
    await db_session.commit()
    assert (await propose()).status_code == 200
    assert (await propose()).status_code == 422
    second.expires_at = later(minutes=-1)
    await db_session.commit()
    assert (await propose()).status_code == 200
    assert (await propose()).status_code == 422
    third.bot_id = (await another_bot(db_session, bot)).id
    await db_session.commit()
    assert (await propose()).status_code == 200
    assert (await propose()).status_code == 422
    for state in await db_session.scalars(select(InteractionState)):
        state.state = {**state.state, "user_id": str(other.id)}
    await db_session.commit()
    assert (await propose()).status_code == 200


async def test_malformed_recipient_is_named_in_the_refusal(client, app, db_session):
    _, user, task = await setup(db_session, app)
    response = await client.post(
        URL + "/drafts",
        headers=await auth(app, task, user),
        json=body(recipient_user_ids=[str(user.id), "not-an-id"]),
    )
    assert response.status_code == 422
    assert response.json()["errors"] == [{"type": "invalid_recipient"}]
    assert "not-an-id" in response.json()["message"]
    assert await count(db_session, OutboxItem) == 0


@pytest.mark.parametrize("kind", ["users", "chats"])
async def test_one_recipient_over_the_limit_is_refused(client, app, db_session, kind):
    bot, user, task = await setup(db_session, app)
    limit = {"users": 20, "chats": 10}[kind]
    if kind == "users":
        mates = [
            User(id=uuid.uuid4(), login_name=f"mate-{i}", display_name=f"同事{i}", source="sync")
            for i in range(limit + 1)
        ]
        db_session.add_all(mates)
        await db_session.flush()
        for mate in mates:
            db_session.add(
                UserIdentity(user_id=mate.id, platform="feishu", platform_user_id=mate.login_name)
            )
            db_session.add(
                UserReached(bot_id=bot.id, user_id=mate.id, platform_chat_id=f"dm-{mate.id}")
            )
        await db_session.commit()
        field, everyone = "recipient_user_ids", [str(mate.id) for mate in mates]
    else:
        everyone = [f"oc_team_{i}" for i in range(limit + 1)]
        for chat_id in everyone:
            await spoke_in_group(db_session, bot, "human", chat_id=chat_id)
        field = "recipient_chat_ids"
    headers = await auth(app, task, user)
    # 每一个单独看都能收，只是多了一个。
    over = await client.post(URL + "/drafts", headers=headers, json=body(**{field: everyone}))
    assert over.status_code == 422
    assert await count(db_session, InteractionState) == 0
    full = await client.post(URL + "/drafts", headers=headers, json=body(**{field: everyone[:-1]}))
    assert full.status_code == 200, full.text
    assert len(full.json()["data"]["recipients"]) == limit + 1
