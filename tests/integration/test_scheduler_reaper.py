import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from structlog.testing import capture_logs

from coreman.core.bus import instances, leases, outbox, streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import interactions, liveness
from coreman.core.db.models import (
    Bot,
    BotLease,
    ChatLog,
    ChatSession,
    FeishuSentMessage,
    InboundEvent,
    OutboxItem,
    ProcessInstance,
    Task,
    TaskStream,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.settings_store import SettingsStore
from coreman.runtime.scheduler import reaper
from coreman.runtime.scheduler.service import SchedulerService


async def _bot(session: AsyncSession) -> Bot:
    u = User(login_name="c", display_name="c")
    session.add(u)
    await session.flush()
    # bot_key 有 ck_bots_bot_key 约束（至少两个字符），单个 "b" 进不去。
    b = Bot(
        bot_key="b1",
        platform="wecom",
        name="b",
        created_by=u.id,
        model="m",
        working_dir="/d",
        credentials_enc="enc:v1:x",
    )
    session.add(b)
    await session.commit()
    return b


async def test_reap_lost_task_completes_stream_and_logs(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={
                "message": {"chat_id": "zs", "chat_type": "single"},
                "bot_key": "b",
                "platform_user_id": "zs",
            },
            session_key="zs",
        ),
    )
    assert t
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    await tasks.start(db_session, t.id)
    await streams.create(
        db_session,
        task_id=t.id,
        bot_id=bot.id,
        platform="wecom",
        stream_id="s",
        reply_context={"req_id": "r"},
        lease_generation=1,
        running_since=datetime.now(UTC),
    )
    await streams.update(db_session, t.id, pending_text="做到一半")
    await db_session.commit()
    now = datetime.now(UTC)
    assert await reaper.reap_lost_tasks(db_session, now) == 0  # 心跳还新鲜
    row = await tasks.get(db_session, t.id)
    assert row
    row.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert (
        await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
        == 1
    )
    await db_session.commit()
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "failed" and row.error_code == "worker_lost"
    s = await streams.get(db_session, t.id)
    # 流上有半截正文：运行时这一轮开始过，会话里记着做到了哪，下一步是回复「继续」。
    lost = msg("interrupt_worker_lost") + msg("interrupt_kept_above") + msg("interrupt_continue")
    assert s and s.is_complete and s.final_text == "做到一半\n\n" + lost
    assert s.activity["interrupted"] == liveness.REASON_WORKER_LOST
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert log.status == "timeout" and log.error_code == "worker_lost" and log.task_id == t.id


async def test_lost_automatic_switch_job_releases_the_fence_without_telling_anyone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    # 平台自己排的切换作业：没有会话，也没有人在等它的回执。
    t = await tasks.enqueue(
        db_session,
        NewTask(bot_id=bot.id, kind="relay_switch", payload={"origin": "auto", "auto": {}}),
    )
    assert t
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    bot.workspace_state = "migrating"
    row = await tasks.get(db_session, t.id)
    assert row
    now = datetime.now(UTC)
    row.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert (
        await reaper.reap_lost_tasks(
            db_session, now, chat_logs_factory=make_session_factory(db_engine)
        )
        == 1
    )
    await db_session.commit()
    row = await tasks.get(db_session, t.id)
    assert row and row.status == "failed" and row.error_code == "worker_lost"
    # 绑定没变，解除迁移隔离；不补对话记录，也不往任何会话里发「进程没了」。
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready"
    assert (await db_session.execute(select(ChatLog))).scalars().all() == []
    assert (await db_session.execute(select(OutboxItem))).scalars().all() == []


async def test_reaper_cleans_only_the_submitted_state_of_the_lost_task(db_session):
    from coreman.core.chat import interactions
    from coreman.core.db.models import InteractionState

    bot = await _bot(db_session)
    state = await interactions.open_state(
        db_session, bot_id=bot.id, kind="choice", scope_key="scope", state={}
    )
    await interactions.set_status(db_session, state.id, "submitted")
    task = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="choice_submit",
            session_key="zs",
            payload={"state_id": str(state.id)},
        ),
    )
    assert task
    task.status = "running"
    task.claimed_at = task.heartbeat_at = datetime.now(UTC) - timedelta(seconds=100)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []


async def test_reap_lost_task_falls_back_to_outbox_when_stream_unpushable(
    db_session: AsyncSession,
) -> None:
    """proactive 的流网关不会再推：收尸得改走出站箱，否则用户永远收不到「进程没了」。"""
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"message": {"chat_id": "群1", "chat_type": "group"}},
            session_key="群1",
        ),
    )
    assert t
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    await tasks.start(db_session, t.id)
    await streams.create(
        db_session,
        task_id=t.id,
        bot_id=bot.id,
        platform="wecom",
        stream_id="s",
        reply_context={},
        lease_generation=1,
        running_since=datetime.now(UTC),
        delivery_mode="proactive",
    )
    await streams.update(db_session, t.id, pending_text="做到一半")
    now = datetime.now(UTC)
    row = await tasks.get(db_session, t.id)
    assert row
    row.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    s = await streams.get(db_session, t.id)
    # 推不出去的流不带半截正文：用户只会从出站箱那条消息里看到结果，所以不说「保留在上面」。
    lost = msg("interrupt_worker_lost") + msg("interrupt_continue")
    assert s and s.is_complete and s.final_text == lost
    item = (await db_session.execute(select(OutboxItem))).scalar_one()
    assert item.kind == "send" and item.platform == "wecom"
    assert item.dedupe_key == f"{t.id}:send:lost"
    assert item.target == {"chat_id": "群1"} and item.payload["markdown"] == lost
    # 幂等：任务已经不是 running 了，再收一次不会多发一条。
    assert await reaper.reap_lost_tasks(db_session, now) == 0


async def test_reap_also_collects_claimed_tasks(db_session: AsyncSession) -> None:
    """认领了却没来得及 start 的行同样要收：没人再动它，只看 running 就漏了。"""
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"message": {"chat_id": "zs", "chat_type": "single"}},
            session_key="zs",
        ),
    )
    assert t
    await db_session.commit()
    claimed = await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    assert claimed and claimed.status == "claimed"
    now = datetime.now(UTC)
    row = await tasks.get(db_session, t.id)
    assert row and row.heartbeat_at is not None
    # 认领时刻就很久以前了：heartbeat_at 缺失时用 claimed_at，这里两者都做旧。
    row.heartbeat_at, row.claimed_at = None, now - timedelta(seconds=61)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    done = await tasks.get(db_session, t.id)
    assert done and done.status == "failed" and done.error_code == reaper.LOST_ERROR_CODE
    item = (await db_session.execute(select(OutboxItem))).scalar_one()
    assert item.dedupe_key == f"{t.id}:send:lost" and item.target == {"chat_id": "zs"}
    # 还没开始就没了：没有产出，会话里也没有这条消息，不能说回复「继续」。
    assert item.payload["markdown"] == msg("interrupt_worker_lost") + msg("interrupt_resend")


async def test_lost_task_that_is_not_a_chat_turn_is_not_told_to_reply_continue(
    db_session: AsyncSession,
) -> None:
    """命令、点卡片这些不是对话轮次，没有「继续」可言：照旧说重试。"""
    bot = await _bot(db_session)
    inst = await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="command",
            payload={"message": {"chat_id": "zs", "chat_type": "single"}},
            session_key="zs",
        ),
    )
    assert t
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id=inst.id)
    now = datetime.now(UTC)
    row = await tasks.get(db_session, t.id)
    assert row
    row.heartbeat_at, row.claimed_at = None, now - timedelta(seconds=61)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    item = (await db_session.execute(select(OutboxItem))).scalar_one()
    assert item.payload["markdown"] == msg("worker_lost")


async def test_cleanups(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    old, fresh = now - timedelta(hours=2), now
    t1 = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="a")
    )
    t2 = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="b")
    )
    assert t1 and t2
    for t, when in ((t1, old), (t2, fresh)):
        await streams.create(
            db_session,
            task_id=t.id,
            bot_id=bot.id,
            platform="wecom",
            stream_id=f"s{t.id}",
            reply_context={},
            lease_generation=1,
            running_since=when,
        )
        await streams.complete(db_session, t.id, final_text="x")
    await db_session.commit()
    s1 = await streams.get(db_session, t1.id)
    assert s1
    s1.completed_at = old
    a = await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="wecom",
        kind="send",
        dedupe_key="a",
        target={},
        payload={},
    )
    assert a
    assert await outbox.claim_next(db_session, bot_id=bot.id)
    await outbox.mark_sent(db_session, a.id)
    db_session.add(
        ChatSession(
            bot_id=bot.id,
            session_key="k",
            relay_session_id=__import__("uuid").uuid4(),
            backend="claude",
            last_active_at=now - timedelta(hours=80),
        )
    )
    inst = await instances.register(
        db_session, instance_id="gw-x", service="gateway-wecom", version="dev", capacity=None
    )
    await leases.ensure_rows(db_session, "wecom")
    assert await leases.acquire(db_session, bot_id=bot.id, platform="wecom", instance_id=inst.id)
    await db_session.commit()
    ob = (await db_session.execute(select(OutboxItem))).scalar_one()
    ob.sent_at = now - timedelta(days=8)
    lease = await db_session.get(BotLease, bot.id)
    assert lease
    lease.heartbeat_at = now - timedelta(seconds=31)
    inst_row = await db_session.get(ProcessInstance, inst.id)
    assert inst_row
    inst_row.heartbeat_at = now - timedelta(seconds=61)
    await db_session.commit()
    assert await reaper.cleanup_streams(db_session, now) == 1
    assert await reaper.cleanup_outbox(db_session, now) == 1
    assert await reaper.cleanup_sessions(db_session, now, ttl_hours=72) == 1
    assert await reaper.release_stale_leases(db_session, now) == 1
    assert await reaper.mark_dead_instances(db_session, now) == 1
    await db_session.commit()
    assert [s.task_id for s in (await db_session.execute(select(TaskStream))).scalars()] == [t2.id]
    lease = await db_session.get(BotLease, bot.id, populate_existing=True)
    assert lease and lease.holder_instance is None
    inst_row = await db_session.get(ProcessInstance, inst.id, populate_existing=True)
    assert inst_row and inst_row.stopped_at is not None
    inst_row.stopped_at = now - timedelta(days=8)
    await db_session.commit()
    assert await reaper.purge_instances(db_session, now) == 1


async def test_cleanup_expires_interaction_states(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="relay_switch",
        scope_key="s",
        state={},
        expires_at=now - timedelta(minutes=1),
    )
    await interactions.open_state(db_session, bot_id=bot.id, kind="choice", scope_key="c", state={})
    await db_session.commit()
    counts = await reaper.run_cleanup(
        make_session_factory(db_engine), SettingsStore(make_session_factory(db_engine)), now
    )
    assert counts.get("interactions_expired") == 1


async def test_leader_lock_single_leader(
    db_engine: AsyncEngine, db_session: AsyncSession, runtime_settings
) -> None:  # type: ignore[no-untyped-def]
    a = SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=0.5, leader_retry_seconds=0.2)
    b = SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=0.5, leader_retry_seconds=0.2)
    ta, tb = asyncio.create_task(a.run()), asyncio.create_task(b.run())
    try:
        for _ in range(60):
            if a.ready and b.ready:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.6)
        assert a.is_leader != b.is_leader
        leader, follower = (a, b) if a.is_leader else (b, a)
        leader.request_stop("test")
        await asyncio.wait_for(ta if leader is a else tb, 10)
        for _ in range(60):
            if follower.is_leader:
                break
            await asyncio.sleep(0.05)
        assert follower.is_leader
    finally:
        for svc, t in ((a, ta), (b, tb)):
            if not t.done():
                svc.request_stop("test")
                await asyncio.wait_for(t, 10)
    async with make_session_factory(db_engine)() as s:
        rows = (await s.execute(select(ProcessInstance))).scalars().all()
        assert {r.service for r in rows} == {"scheduler"} and all(r.stopped_at for r in rows)
        assert (await s.execute(select(Task))).scalars().all() == []


async def test_terminal_task_incomplete_stream_is_recovered_once(db_session):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    task = await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="chat", session_key="zs"))
    stream = await streams.create(
        db_session,
        task_id=task.id,
        bot_id=bot.id,
        platform="wecom",
        stream_id="recover",
        reply_context={"chat_id": "zs"},
        lease_generation=1,
        running_since=now,
    )
    await streams.update(db_session, task.id, pending_text="已保存的结果")
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    assert await reaper.recover_terminal_streams(db_session, now) == 0
    assert await reaper.recover_terminal_streams(db_session, now + timedelta(seconds=90)) == 1
    await db_session.commit()
    await db_session.refresh(stream)
    assert stream.is_complete and "已保存的结果" in stream.final_text
    assert "interrupted" not in stream.activity  # 成功收尾的不算中断
    assert await reaper.recover_terminal_streams(db_session, now + timedelta(seconds=120)) == 0
    await db_session.refresh(task)
    assert task.status == "succeeded"


async def test_failed_task_recovered_stream_is_marked_interrupted(db_session):
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    task = await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="chat", session_key="zs"))
    await streams.create(
        db_session,
        task_id=task.id,
        bot_id=bot.id,
        platform="feishu",
        stream_id="recover-failed",
        reply_context={"chat_id": "zs"},
        lease_generation=1,
        running_since=now,
    )
    await streams.update(
        db_session, task.id, pending_text="半截", activity={"at": now.isoformat(), "stuck": True}
    )
    await tasks.finish(db_session, task.id, status="failed", error_code="x")
    await db_session.commit()
    assert await reaper.recover_terminal_streams(db_session, now + timedelta(seconds=90)) == 1
    await db_session.commit()
    stream = await streams.get(db_session, task.id)
    assert stream and stream.activity == {
        "at": now.isoformat(),
        "interrupted": liveness.REASON_RECOVERED,
    }


async def test_retention_deletes_old_rows_in_batches_and_keeps_referenced_ones(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """保留期：终态任务 / 入站事件 90 天、失败与跳过的出站条目 30 天；活动与近期的行不动。"""
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    old = now - timedelta(days=91)
    events = [
        InboundEvent(
            bot_id=bot.id,
            platform="wecom",
            platform_msg_id=f"m{i}",
            kind="message",
            chat_type="single",
            chat_id="zs",
            payload={},
            reply_context={},
            received_at=old,
        )
        for i in range(3)
    ]
    db_session.add_all(events)
    await db_session.flush()
    event_ids = [e.id for e in events]
    done = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", inbound_event_id=event_ids[0])
    )
    queued = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", inbound_event_id=event_ids[1])
    )
    recent = await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="chat"))
    assert done and queued and recent
    done_id, queued_id, recent_id = done.id, queued.id, recent.id
    await tasks.finish(db_session, done_id, status="succeeded")
    await tasks.finish(db_session, recent_id, status="failed")
    await db_session.execute(update(Task).where(Task.id == done_id).values(finished_at=old))
    for key, status, age in (
        ("failed-old", "failed", 31),
        ("skipped-old", "skipped", 31),
        ("failed-new", "failed", 5),
        ("pending-old", "pending", 31),
    ):
        item = await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="wecom",
            kind="send",
            dedupe_key=key,
            target={},
            payload={},
        )
        assert item
        await db_session.execute(
            update(OutboxItem)
            .where(OutboxItem.id == item.id)
            .values(status=status, created_at=now - timedelta(days=age))
        )
    await db_session.commit()
    # batch=1：逼出分批循环，每批一个短事务
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts == {
        "old_tasks": 1,
        "old_inbound_events": 2,
        "old_outbox": 2,
        "old_feishu_sent": 0,
        "old_observe_decisions": 0,
        "old_work_task_signals": 0,
        "old_auto_switch_events": 0,
        "old_account_readings": 0,
        "old_credential_requests": 0,
        "old_doc_consents": 0,
        "old_knowledge_queries": 0,
        "old_assistant_access_log": 0,
    }
    async with make_session_factory(db_engine)() as s:
        assert set((await s.execute(select(Task.id))).scalars()) == {queued_id, recent_id}
        # 还被排队任务引用的入站事件留着；任务先删掉的那条、没有任务的那条都删了
        assert set((await s.execute(select(InboundEvent.id))).scalars()) == {event_ids[1]}
        keys = set((await s.execute(select(OutboxItem.dedupe_key))).scalars())
        assert keys == {"failed-new", "pending-old"}


async def test_retention_drops_old_feishu_sent_messages(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session)
    now = datetime.now(UTC)
    for mid, age in (("om_old", 91), ("om_new", 89)):
        db_session.add(
            FeishuSentMessage(
                bot_id=bot.id,
                message_id=mid,
                chat_id="oc1",
                text=mid,
                created_at=now - timedelta(days=age),
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_feishu_sent"] == 1
    async with make_session_factory(db_engine)() as s:
        assert set((await s.execute(select(FeishuSentMessage.message_id))).scalars()) == {"om_new"}


async def test_retention_drops_month_old_observe_decisions(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import GroupObserveDecision

    bot = await _bot(db_session)
    now = datetime.now(UTC)
    for age in (31, 29):
        db_session.add(
            GroupObserveDecision(
                bot_id=bot.id,
                chat_id="oc1",
                mode="shadow",
                outcome="below_threshold",
                created_at=now - timedelta(days=age),
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_observe_decisions"] == 1


async def test_retention_drops_month_old_work_task_signals(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import WorkTaskSignal

    now = datetime.now(UTC)
    for age in (31, 32, 29):
        at = now - timedelta(days=age)
        db_session.add(
            WorkTaskSignal(
                work_task_id=1, kind="wake", source="github", occurred_at=at, handled_at=at
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_work_task_signals"] == 2
    async with make_session_factory(db_engine)() as s:
        [left] = (await s.execute(select(WorkTaskSignal.handled_at))).scalars()
    assert left > now - timedelta(days=30)


async def test_retention_drops_auto_switch_events_after_90_days(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import AutoSwitchEvent

    bot = await _bot(db_session)
    now = datetime.now(UTC)
    for age in (91, 89):
        db_session.add(
            AutoSwitchEvent(
                bot_id=bot.id,
                trigger="limit_hit",
                mode="observe",
                outcome="observed",
                created_at=now - timedelta(days=age),
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_auto_switch_events"] == 1
    async with make_session_factory(db_engine)() as s:
        left = list((await s.execute(select(AutoSwitchEvent.created_at))).scalars())
    assert len(left) == 1 and left[0] > now - timedelta(days=90)


async def test_retention_drops_account_quota_readings_after_35_days(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import RuntimeAccountReading

    now = datetime.now(UTC)
    for age in (36, 34):
        db_session.add(
            RuntimeAccountReading(
                provider="claude",
                account="a@example.com",
                observed_at=now - timedelta(days=age),
                seven_day_used_pct=10,
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_account_readings"] == 1
    async with make_session_factory(db_engine)() as s:
        left = list((await s.execute(select(RuntimeAccountReading.observed_at))).scalars())
    assert len(left) == 1 and left[0] > now - timedelta(days=35)


async def test_retention_drops_access_log_rows_after_180_days(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import AssistantAccessLog

    bot = await _bot(db_session)
    now = datetime.now(UTC)
    for age in (181, 179):
        db_session.add(
            AssistantAccessLog(
                bot_id=bot.id,
                actor_kind="system",
                action="cli.rewrap",
                at=now - timedelta(days=age),
            )
        )
    await db_session.commit()
    counts = await reaper.run_retention(make_session_factory(db_engine), now, batch=1)
    assert counts["old_assistant_access_log"] == 1


async def test_failing_assistant_approval_tick_does_not_skip_the_cleanup(
    db_engine: AsyncEngine,
    runtime_settings,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    from coreman.core.assistants.approvals import service as approvals

    async def broken(*args: object, **kwargs: object) -> dict[str, int]:
        raise RuntimeError("boom")

    ran = asyncio.Event()

    async def cleanup(*args: object, **kwargs: object) -> dict[str, int]:
        ran.set()
        return {}

    monkeypatch.setattr(approvals, "tick", broken)
    monkeypatch.setattr(reaper, "run_cleanup", cleanup)
    svc = SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=0.5, leader_retry_seconds=0.2)
    task = asyncio.create_task(svc.run())
    try:
        await asyncio.wait_for(ran.wait(), 10)
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(task, 10)


# 主循环里紧跟收尸的五项轮询，按执行顺序：所在模块、计数的键、出错时记的日志事件。
POLLS = (
    ("coreman.core.chat.bot_collaboration", "bot_collaborations", "bot_collaboration_tick_failed"),
    (
        "coreman.core.chat.human_collaboration",
        "human_collaborations",
        "human_collaboration_tick_failed",
    ),
    ("coreman.core.feishu_docs.resume", "feishu_doc_resumes", "feishu_docs_resume_tick_failed"),
    (
        "coreman.core.work_tasks.feishu_access",
        "work_feishu_grants",
        "work_feishu_access_tick_failed",
    ),
    ("coreman.core.cloud_proxy.resume", "approval_resumes", "cloud_proxy_resume_tick_failed"),
)


async def _polled(*args: object, **kwargs: object) -> int:
    return 1


async def _one_round(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """持锁跑恰好一轮看护主循环，返回这一轮记下的日志。"""
    svc = SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=0.5, leader_retry_seconds=0.2)

    async def stop_after_this_round(seconds: float) -> None:
        svc.request_stop("test")

    monkeypatch.setattr(svc, "_sleep", stop_after_this_round)
    try:
        assert await svc._try_lock()
        with capture_logs() as logs:
            await svc._tick_loop()
    finally:
        await svc._close_lock()
        await svc._engine.dispose()
    return logs


def _poll_counts(logs: list[dict[str, object]]) -> dict[str, object]:
    """这一轮汇总日志里五项轮询各自的计数；0 条的项不进那条日志，按 0 读。"""
    reaped = [entry for entry in logs if entry["event"] == "scheduler_reaped"]
    assert len(reaped) == 1, "这一轮没有跑完：出错的那一项把后面的都跳过了"
    return {key: reaped[0].get(key, 0) for _, key, _ in POLLS}


@pytest.mark.parametrize("failing", range(len(POLLS)))
async def test_one_failing_poll_does_not_skip_the_polls_after_it(
    db_engine: AsyncEngine,
    runtime_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    failing: int,
) -> None:
    """五项轮询互相隔离：出错的那项记一条带它名字的日志、按 0 条算，排在它后面的照常跑。"""

    async def broken(*args: object, **kwargs: object) -> int:
        raise RuntimeError("boom")

    for index, (module, _, _) in enumerate(POLLS):
        monkeypatch.setattr(f"{module}.tick", broken if index == failing else _polled)
    logs = await _one_round(monkeypatch)
    assert _poll_counts(logs) == {
        key: 0 if index == failing else 1 for index, (_, key, _) in enumerate(POLLS)
    }
    assert POLLS[failing][2] in [entry["event"] for entry in logs]


async def test_poll_whose_commit_fails_counts_as_zero(
    db_engine: AsyncEngine,
    runtime_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """轮询报了处理条数、提交却失败：这一项已经回滚，不能还按它报的数记。"""

    async def uncommittable(session: AsyncSession, *args: object, **kwargs: object) -> int:
        async def refuse() -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr(session, "commit", refuse)
        return 7

    for index, (module, _, _) in enumerate(POLLS):
        monkeypatch.setattr(f"{module}.tick", uncommittable if index == 0 else _polled)
    counts = _poll_counts(await _one_round(monkeypatch))
    assert counts["bot_collaborations"] == 0 and counts["approval_resumes"] == 1


@pytest.mark.parametrize("held_for", [None, 0])
async def test_lost_tasks_wait_a_full_timeout_after_taking_over(
    db_engine: AsyncEngine,
    runtime_settings: None,
    monkeypatch: pytest.MonkeyPatch,
    held_for: int | None,
) -> None:
    """刚拿到看护权（库重启后锁连接断过）先不判失联：worker 的心跳那段时间同样写不进库，
    等满一个判定周期、给它们补上心跳的机会再收。"""
    reaped: list[datetime] = []

    async def reap(session: AsyncSession, now: datetime, **kwargs: object) -> int:
        reaped.append(now)
        return 0

    monkeypatch.setattr(reaper, "reap_lost_tasks", reap)
    if held_for is not None:
        monkeypatch.setattr(reaper, "TASK_TIMEOUT_SECONDS", held_for)
    await _one_round(monkeypatch)
    assert bool(reaped) == (held_for is not None)


async def test_one_failing_job_does_not_skip_the_rest_of_the_tick(
    db_engine: AsyncEngine,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """看护的一项出错只算它自己的：同一轮里后面的项照常跑，出错的那项下一轮再试。"""

    async def broken(*args: object, **kwargs: object) -> int:
        raise RuntimeError("boom")

    async def later(*args: object, **kwargs: object) -> int:
        return 3

    monkeypatch.setattr(reaper, "reap_lost_tasks", broken)
    monkeypatch.setattr(reaper, "mark_dead_instances", later)
    counts = await reaper.run_tick(make_session_factory(db_engine), datetime.now(UTC))
    assert counts["lost_tasks"] == 0 and counts["dead_instances"] == 3


async def test_one_failing_retention_job_does_not_skip_the_others(
    db_engine: AsyncEngine,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    async def broken(*args: object, **kwargs: object) -> int:
        raise RuntimeError("boom")

    async def later(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr(reaper, "cleanup_tasks", broken)
    monkeypatch.setattr(reaper, "cleanup_outbox", later)
    counts = await reaper.run_retention(make_session_factory(db_engine), datetime.now(UTC))
    assert counts["old_tasks"] == 0 and "old_outbox" in counts


async def test_each_round_settles_member_writes_whose_worker_died(
    db_engine: AsyncEngine,
    runtime_settings,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    from coreman.core.systems_catalog import member_tower

    monkeypatch.setattr(member_tower, "recover_stuck", _polled)
    [reaped] = [e for e in await _one_round(monkeypatch) if e["event"] == "scheduler_reaped"]
    assert reaped["member_writes_recovered"] == 1


@pytest.mark.parametrize("mark", ["solo_group", "private_log", None])
def test_a_lost_turn_keeps_the_privacy_it_had(mark: str | None) -> None:
    now = datetime.now(UTC)
    payload: dict[str, object] = {"message": {"chat_id": "oc_group", "chat_type": "group"}}
    if mark:
        payload[mark] = True
    task = Task(kind="chat", payload=payload, session_key="oc_group", run_after=now)
    assert reaper._lost_entry(task, None, None, now, "oc_group").private is (mark is not None)
