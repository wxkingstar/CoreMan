"""看护整轮：高频一轮、低频清理里的每一项都真的跑到；会话保留多久跟着后台设置走。

各项自己的规则由各自的用例核对。这里只管「有没有被这一轮调用」：每一项放一条该处理的数据，
从整轮的入口跑，再看库里变没变——漏掉任何一项都没有别处兜底。
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, outbox, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import interactions
from coreman.core.db.models import (
    ApiClient,
    ApiTaskUpload,
    Bot,
    BotLease,
    BotSkill,
    ChatLog,
    ChatSession,
    FeishuDocConsent,
    InteractionState,
    OutboxItem,
    ProcessInstance,
    Skill,
    SkillSource,
    Task,
    TaskStream,
)
from coreman.core.db.session import make_session_factory
from coreman.core.settings_store import SettingsStore
from coreman.core.systems_catalog import confirm
from coreman.runtime.scheduler import reaper
from tests.integration.worker_helpers import seed_bot


async def _chat(session: AsyncSession, bot: Bot, key: str) -> Task:
    task = await tasks.enqueue(session, NewTask(bot_id=bot.id, kind="chat", session_key=key))
    assert task is not None
    return task


async def _stream(session: AsyncSession, bot: Bot, task: Task) -> TaskStream:
    return await streams.create(
        session,
        task_id=task.id,
        bot_id=bot.id,
        platform=bot.platform,
        stream_id=f"s{task.id}",
        reply_context={"chat_id": task.session_key},
        lease_generation=1,
        running_since=datetime.now(UTC),
    )


async def _confirm_card(
    session: AsyncSession, bot: Bot, origin: Task, *, sent_at: datetime
) -> tuple[InteractionState, OutboxItem]:
    """一张在 `sent_at` 发出、等提问人点的业务系统写操作确认卡。"""
    state = await interactions.open_state(
        session,
        bot_id=bot.id,
        kind=confirm.KIND,
        scope_key=str(origin.id),
        state={"origin_task_id": origin.id, "chat_id": "oc_private", "count": 2},
    )
    await confirm.send_card(session, state, {"schema": "2.0"}, now=sent_at)
    item = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == state.state["card_key"])
    )
    assert item is not None
    return state, item


async def _reload(session: AsyncSession, *rows: object) -> None:
    for row in rows:
        await session.refresh(row)


async def test_every_high_frequency_job_runs_in_one_round(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    bot, _, _ = await seed_bot(db_session)

    # 网关等回执时没了，丢下一条「发送中」。
    attempt = await outbox.add(
        db_session,
        bot_id=bot.id,
        platform=bot.platform,
        kind="send",
        dedupe_key="reply",
        target={"chat_id": "zs"},
        payload={"markdown": "结果"},
    )
    assert attempt is not None
    claimed = await outbox.claim_next(db_session, bot_id=bot.id)
    assert claimed is not None and claimed.id == attempt.id
    await outbox.begin_attempt(db_session, claimed, "lost-attempt")
    attempt.not_before = now - timedelta(minutes=1)
    # 网关实例没了心跳，机器人还挂在它名下。
    gateway = await instances.register(
        db_session, instance_id="gw-lost", service="gateway-wecom", version="dev", capacity=None
    )
    await leases.ensure_rows(db_session, bot.platform)
    assert await leases.acquire(
        db_session, bot_id=bot.id, platform=bot.platform, instance_id=gateway.id
    )
    lease = await db_session.get(BotLease, bot.id)
    assert lease is not None
    lease.heartbeat_at = gateway.heartbeat_at = now - timedelta(minutes=5)
    # 任务结束了，回复却没有收尾。
    ended = await _chat(db_session, bot, "zs")
    stream = await _stream(db_session, bot, ended)
    await streams.update(db_session, ended.id, pending_text="已保存的结果")
    await tasks.finish(db_session, ended.id, status="succeeded")
    await db_session.refresh(ended)
    ended.finished_at = now - timedelta(minutes=2)
    # 安装任务没了，技能停在「安装中」。
    source = SkillSource(key="catalog", label="目录")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="demo-skill", source_id=source.id)
    db_session.add(skill)
    await db_session.flush()
    installing = BotSkill(bot_id=bot.id, skill_id=skill.id, status="installing")
    db_session.add(installing)
    # 写操作确认卡被平台拒收。
    refused, card = await _confirm_card(db_session, bot, ended, sent_at=now)
    await outbox.fail(db_session, card.id, "message too large")
    # 确认过的批量写操作做到一半，执行任务没了。
    halfway = await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="systems_batch",
        scope_key="batch",
        state={"origin_task_id": ended.id, "chunk": 3},
    )
    halfway.status = "submitted"
    await db_session.commit()

    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    expected = {
        "terminal_streams_recovered": 1,
        "skill_installations_recovered": 1,
        "stale_leases": 1,
        "dead_instances": 1,
        "outbox_attempts_recovered": 1,
        "confirm_cards_undelivered": 1,
        "systems_batches_revived": 1,
    }
    assert {key: counts[key] for key in expected} == expected

    await db_session.commit()
    await _reload(db_session, attempt, lease, gateway, stream, installing, refused, halfway)
    assert (attempt.status, attempt.attempts) == ("pending", 1)
    assert lease.holder_instance is None and lease.connection_state == "disconnected"
    assert gateway.stopped_at == now
    assert stream.is_complete and stream.final_text == "已保存的结果"
    assert installing.status == "failed" and installing.error_message
    assert refused.status == "cancelled"
    notice = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{card.dedupe_key}:undelivered")
    )
    assert notice is not None and notice.target == {"chat_id": "oc_private"}
    assert "2 个写操作没有执行" in str(notice.payload["card"])
    # 从下一段接着做。
    assert halfway.state["chunk"] == 4
    resumed = await db_session.scalar(
        select(Task).where(Task.dedupe_key == f"systems-batch:{halfway.id}:run:4")
    )
    assert resumed is not None and resumed.status == "queued"
    assert resumed.payload == {"batch_id": str(halfway.id), "chunk": 4}

    # 都处理过了：再来一轮没有剩下的。
    counts = await reaper.run_tick(make_session_factory(db_engine), now)
    assert {key: counts[key] for key in expected} == dict.fromkeys(expected, 0)


async def _sessions_idle_for(session: AsyncSession, bot: Bot, now: datetime, *hours: int) -> None:
    """各放一个会话，名字就是多久没说话。"""
    for idle in hours:
        session.add(
            ChatSession(
                bot_id=bot.id,
                session_key=f"{idle}h",
                relay_session_id=uuid.uuid4(),
                backend="claude",
                last_active_at=now - timedelta(hours=idle),
            )
        )
    await session.commit()


async def _sessions_left(session: AsyncSession) -> set[str]:
    return set((await session.scalars(select(ChatSession.session_key))).all())


async def test_chat_sessions_are_kept_as_long_as_the_console_setting_says(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    bot, _, _ = await seed_bot(db_session)
    await _sessions_idle_for(db_session, bot, now, 1, 71, 73, 99, 101)
    factory = make_session_factory(db_engine)
    # 后台改成 100 小时：比它更久没说话的才算过期。
    store = SettingsStore(factory)
    await store.set("session_ttl_hours", 100)
    assert (await reaper.run_cleanup(factory, store, now))["old_sessions"] == 1
    assert await _sessions_left(db_session) == {"1h", "71h", "73h", "99h"}
    await db_session.commit()
    # 改短了立即按新的来。
    await store.set("session_ttl_hours", 24)
    assert (await reaper.run_cleanup(factory, store, now))["old_sessions"] == 3
    assert await _sessions_left(db_session) == {"1h"}


async def test_chat_sessions_are_kept_three_days_when_nothing_is_set(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    bot, _, _ = await seed_bot(db_session)
    await _sessions_idle_for(db_session, bot, now, 71, 73)
    factory = make_session_factory(db_engine)
    assert (await reaper.run_cleanup(factory, SettingsStore(factory), now))["old_sessions"] == 1
    assert await _sessions_left(db_session) == {"71h"}


async def test_every_cleanup_job_runs_in_one_round(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    now = datetime.now(UTC)
    bot, _, cipher = await seed_bot(db_session)
    owner = bot.created_by

    # 早就推完的回复与刚推完的。
    for key, age in (("old", timedelta(hours=2)), ("fresh", timedelta(minutes=5))):
        done = await _chat(db_session, bot, key)
        stream = await _stream(db_session, bot, done)
        await streams.complete(db_session, done.id, final_text="x")
        await db_session.refresh(stream)
        stream.completed_at = now - age
    # 停了很久的实例与上周还在的。
    for name, days in (("gw-old", 8), ("gw-recent", 6)):
        row = await instances.register(
            db_session, instance_id=name, service="gateway-wecom", version="dev", capacity=None
        )
        row.stopped_at = now - timedelta(days=days)
    # 确认卡：一张刚过期（还能重新发起）、一张暂存内容已过保留期。
    ended = await _chat(db_session, bot, "zs")
    lapsed, _ = await _confirm_card(db_session, bot, ended, sent_at=now - timedelta(hours=2))
    other = await _chat(db_session, bot, "ls")
    stale, _ = await _confirm_card(db_session, bot, other, sent_at=now - timedelta(hours=25))
    stale_id = stale.id
    # 群里读文档的放行卡：没人点，过了有效期；另一张还在有效期内。
    consents = [
        FeishuDocConsent(
            bot_id=bot.id,
            user_id=owner,
            chat_id="oc_group",
            tokens=["doc"],
            urls=["https://docs.example.com/doc"],
            expires_at=now + timedelta(minutes=minutes),
        )
        for minutes in (-1, 10)
    ]
    db_session.add_all(consents)
    # 任务早就结束了，对话记录还停在「进行中」。
    turn = ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform=bot.platform,
        chat_type="single",
        message_type="text",
        status="running",
        request_at=now - timedelta(minutes=10),
        task_id=ended.id,
    )
    db_session.add(turn)
    await tasks.finish(db_session, ended.id, status="succeeded")
    await db_session.refresh(ended)
    ended.finished_at = now - timedelta(minutes=5)
    # 业务系统上传后没用上的图片。
    db_session.add(
        ApiClient(
            app_key="intake",
            name="资料录入",
            secret_enc=cipher.encrypt("client-secret", "api_clients.secret_enc"),
        )
    )
    await db_session.flush()
    for name, minutes in (("old", -1), ("fresh", 10)):
        db_session.add(
            ApiTaskUpload(
                client_key="intake",
                user_id=owner,
                sha256=name,
                size=1,
                content_type="image/png",
                data=b"x",
                expires_at=now + timedelta(minutes=minutes),
            )
        )
    await db_session.commit()

    factory = make_session_factory(db_engine)
    counts = await reaper.run_cleanup(factory, SettingsStore(factory), now)
    expected = {
        "old_streams": 1,
        "purged_instances": 1,
        "confirm_cards_swept": 2,
        "doc_consents_expired": 1,
        "abandoned_turns": 1,
        "api_task_uploads_swept": 1,
    }
    assert {key: counts[key] for key in expected} == expected

    async with factory() as session:
        kept = await session.scalars(
            select(Task.session_key).join(TaskStream, TaskStream.task_id == Task.id)
        )
        assert kept.all() == ["fresh"]
        assert (await session.scalars(select(ProcessInstance.id))).all() == ["gw-recent"]
        assert (await session.scalars(select(ApiTaskUpload.sha256))).all() == ["fresh"]
        assert await session.get(InteractionState, stale_id) is None
    await _reload(db_session, lapsed, turn, *consents)
    assert lapsed.status == "expired" and confirm.resendable(lapsed, now)
    assert turn.status == "success"
    assert [row.status for row in consents] == ["expired", "pending"]
