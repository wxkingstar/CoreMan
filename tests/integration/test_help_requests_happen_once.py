"""求助（问同事、问别的 AI 员工）的每一步撞上另一个进程、或拿着旧状态又走一遍：只做一次。"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import bot_collaboration as peers
from coreman.core.chat import collaboration_setup
from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import (
    BotCollaboration,
    CronJob,
    CronRun,
    HumanCollaboration,
    InboundEvent,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.test_bot_collaboration import _help_from, receipt
from tests.integration.test_bot_collaboration import setup as setup_peers
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_collaboration_setup import prepared
from tests.integration.test_human_collaboration import register, setup

Step = Callable[[AsyncSession], Awaitable[Any]]


async def overlapping(
    db_engine: AsyncEngine, first: Step, second: Step, *, waits: bool = True
) -> tuple[Any, Any]:
    """`first` 做完还没提交时 `second` 开始；`waits`：它应当停在锁上，等前一个提交了再往下走。"""
    factory = make_session_factory(db_engine)

    async def run() -> Any:
        async with factory() as session:
            result = await second(session)
            await session.commit()
            return result

    running: asyncio.Task[Any] | None = None
    try:
        async with asyncio.timeout(TIMEOUT), factory() as session:
            done = await first(session)
            running = asyncio.create_task(run())
            if waits:
                await waiting_on_locks(db_engine, [running])
            else:
                await asyncio.wait({running}, timeout=TIMEOUT / 3)
            await session.commit()
            return done, await running
    finally:
        if running is not None:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def again_with_an_old_copy(
    db_engine: AsyncEngine,
    row_id: Any,
    act: Callable[[AsyncSession, HumanCollaboration], Awaitable[Any]],
    *,
    between: Step | None = None,
) -> None:
    """两个进程都读到了旧状态：前一个做完提交，后一个照着手里的旧状态又做一遍。"""
    factory = make_session_factory(db_engine)
    async with factory() as first, factory() as second:
        old = await second.get(HumanCollaboration, row_id)
        fresh = await first.get(HumanCollaboration, row_id)
        assert old is not None and fresh is not None
        await act(first, fresh)
        if between is not None:
            await between(first)
        await first.commit()
        await act(second, old)
        await second.commit()


async def two_asks(session: AsyncSession) -> tuple[Any, list[HumanCollaboration]]:
    """同一个人在同一个群里先后托同一位员工问同一位同事两件事。"""
    bot, origin, helper, _, task = await setup(session)
    rows = [await register(session, task, origin, helper)]
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    other = await chat_task(
        session, bot, "再问一件", sender="asker-id", chat_type="group", chat_id="group"
    )
    rows.append(await register(session, other, origin, helper))
    await tasks.finish(session, other.id, status="succeeded")
    await session.commit()
    return bot, rows


async def sent_per_ask(session: AsyncSession, phase: str) -> Counter[str]:
    items = await session.scalars(
        select(OutboxItem).where(OutboxItem.payload["_human_phase"].astext == phase)
    )
    return Counter(i.payload["_human_collaboration_id"] for i in items)


async def delivered(session: AsyncSession, item: OutboxItem | None, mid: str) -> None:
    assert item is not None
    item.status, item.payload = "sent", {**item.payload, "_feishu_message_id": mid}
    await session.commit()


# ---- 问同事 -----------------------------------------------------------------------------


async def test_each_question_reaches_the_colleague_once(db_session, db_engine):
    _, rows = await two_asks(db_session)
    for row in rows:
        await again_with_an_old_copy(db_engine, row.id, human.send_ask)
    assert await sent_per_ask(db_session, "ask") == {str(r.id): 1 for r in rows}


async def test_a_reply_quoting_the_reminder_finds_its_own_question(db_session, db_engine):
    """提醒发出去后网关没来得及记编号：下一轮核对补上，同事引用提醒答复才认得出是哪一件。"""
    bot, rows = await two_asks(db_session)
    for n, row in enumerate(rows):
        await human.send_ask(db_session, row)
        await delivered(
            db_session, await db_session.get(OutboxItem, row.request_outbox_id), f"om_ask_{n}"
        )
    later = datetime.now(UTC) + timedelta(hours=3)
    await human.tick(db_session, later)
    await db_session.commit()
    assert await sent_per_ask(db_session, "remind") == {str(r.id): 1 for r in rows}
    for n, row in enumerate(rows):
        item = await db_session.scalar(
            select(OutboxItem).where(
                OutboxItem.payload["_human_phase"].astext == "remind",
                OutboxItem.payload["_human_collaboration_id"].astext == str(row.id),
            )
        )
        await delivered(db_session, item, f"om_remind_{n}")
    await human.tick(db_session, later)
    await db_session.commit()
    # 提醒只有一次，再核对也不多发。
    assert await sent_per_ask(db_session, "remind") == {str(r.id): 1 for r in rows}
    for n, row in enumerate(rows):
        found = await human.reply_target(db_session, bot.id, {"parent_id": f"om_remind_{n}"})
        assert found is not None and found.id == row.id


async def test_an_expired_question_is_announced_once_to_both_sides(db_session, db_engine):
    _, rows = await two_asks(db_session)
    origins = []
    for n, row in enumerate(rows):
        await human.send_ask(db_session, row)
        await delivered(
            db_session, await db_session.get(OutboxItem, row.request_outbox_id), f"om_ask_{n}"
        )
        origin = await db_session.get(InboundEvent, row.origin_event_id)
        origins.append(origin.platform_msg_id)
    await human.tick(db_session, datetime.now(UTC) + timedelta(hours=3))
    await db_session.commit()

    async def expire(session: AsyncSession, row: HumanCollaboration) -> None:
        await human.close(session, row, "timed_out", "24 小时内未收到答复")

    for n, row in enumerate(rows):
        await again_with_an_old_copy(db_engine, row.id, expire)
        # 网关这时才来记那条求助的编号，它也会想着告诉同事一声。
        await human.record_delivery(db_session, row.id, "ask", f"om_ask_{n}")
        await db_session.commit()
    once = {str(r.id): 1 for r in rows}
    # 催过一次的照样要告诉同事不用再回。
    assert await sent_per_ask(db_session, "remind") == once
    assert await sent_per_ask(db_session, "closed") == once
    told = [
        i.target["message_id"]
        for i in await db_session.scalars(select(OutboxItem))
        if "未获得同事答复" in str(i.payload.get("text"))
    ]
    assert sorted(told) == sorted(origins)


async def test_a_question_withdrawn_while_being_sent_still_tells_the_colleague(
    db_session, db_engine
):
    """求助正在发，提问人叫停了：叫停那边还不知道消息编号，由记编号的一侧告诉同事不用回了。"""
    bot, rows = await two_asks(db_session)
    row = rows[0]
    await human.send_ask(db_session, row)
    (await db_session.get(OutboxItem, row.request_outbox_id)).status = "sending"
    await db_session.commit()
    stopped, _ = await overlapping(
        db_engine,
        lambda s: human.stop_for(s, bot.id, "group", "asker-id"),
        lambda s: human.record_delivery(s, row.id, "ask", "om_late"),
    )
    assert stopped == 2
    await db_session.refresh(row)
    assert (row.status, row.request_message_id) == ("cancelled", "om_late")
    assert await sent_per_ask(db_session, "closed") == {str(row.id): 1}


async def answered(session: AsyncSession, bot: Any, row: HumanCollaboration, mid: str) -> None:
    reply = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=mid,
        kind="message",
        chat_type="single",
        chat_id="p2p-expert",
        sender_platform_user_id="expert-id",
        payload={"parts": []},
        reply_context={},
    )
    session.add(reply)
    await session.flush()
    row.status, row.response, row.reply_event_id = "answered", "盘点漏扫 3 箱", reply.id
    row.answered_at = datetime.now(UTC)
    await session.commit()


async def resumed(session: AsyncSession, row: HumanCollaboration) -> list[Task]:
    return list(
        await session.scalars(
            select(Task).where(Task.payload["human_collaboration_id"].astext == str(row.id))
        )
    )


async def test_an_answer_continues_the_conversation_once(db_session, db_engine):
    bot, rows = await two_asks(db_session)
    for n, row in enumerate(rows):
        await answered(db_session, bot, row, f"m-reply-{n}")
        await again_with_an_old_copy(db_engine, row.id, human.start_resume)
    for row in rows:
        [turn] = await resumed(db_session, row)
        await db_session.refresh(row)
        assert (row.status, row.resume_task_id) == ("resuming", turn.id)
        assert turn.inbound_event_id == row.reply_event_id


async def scheduled_ask(
    session: AsyncSession,
    bot: Any,
    origin: Any,
    helper: Any,
    name: str,
    job: CronJob | None = None,
) -> tuple[CronJob, HumanCollaboration]:
    """定时任务（不给 `job` 时新建一个）跑到一半去问了同事，同事已经答复。"""
    if job is None:
        job = CronJob(
            bot_id=bot.id,
            name=name,
            cron_expression="0 9 * * *",
            prompt="汇总库存异常",
            created_by=origin.id,
        )
        session.add(job)
        await session.flush()
    source = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="cron_run",
            user_id=origin.id,
            payload={"cron_job_id": str(job.id), "config": {"name": name}},
        ),
    )
    row = await human.request_help(
        session,
        task=source,
        source=None,
        actor=origin.id,
        target_key=f"human:{helper.id}",
        question="昨天的盘点差异原因？",
        cipher=None,
    )
    await answered(session, bot, row, f"m-reply-{name}")
    return job, row


async def test_an_answer_continues_each_schedule_once(db_session, db_engine):
    bot, origin, helper, _, _ = await setup(db_session)
    pairs = [
        await scheduled_ask(db_session, bot, origin, helper, name) for name in ("日报", "周报")
    ]
    for job, row in pairs:
        job_id = job.id

        async def finished(session: AsyncSession, job_id: Any = job_id) -> None:
            # 接着做的那一次已经跑完，任务又空出来了。
            (await session.get(CronJob, job_id)).running_task_id = None

        await again_with_an_old_copy(db_engine, row.id, human.start_resume, between=finished)
    for job, row in pairs:
        [turn] = await resumed(db_session, row)
        await db_session.refresh(row)
        assert (row.status, row.resume_task_id) == ("resuming", turn.id)
        runs = list(await db_session.scalars(select(CronRun).where(CronRun.cron_job_id == job.id)))
        assert [(r.task_id, r.trigger_kind) for r in runs] == [(turn.id, "collaboration")]
    # 同一个定时任务下一次跑又问了一回：那个答复照样接着做，不算重复。
    job, before = pairs[0]
    before.status = "completed"
    await db_session.commit()
    _, later = await scheduled_ask(db_session, bot, origin, helper, "日报第二次", job)
    await human.start_resume(db_session, later)
    await db_session.commit()
    assert later.status == "resuming" and len(await resumed(db_session, later)) == 1


async def test_an_answer_waits_for_the_schedule_that_is_just_starting(db_session, db_engine):
    """答复到的那一刻，这个定时任务到点又开跑了：等它跑完再接着做，不能两次同时跑。"""
    bot, origin, helper, _, _ = await setup(db_session)
    job, row = await scheduled_ask(db_session, bot, origin, helper, "日报")

    async def start(session: AsyncSession) -> int:
        due = await session.get(CronJob, job.id, with_for_update=True)
        run = await tasks.enqueue(
            session,
            NewTask(bot_id=bot.id, kind="cron_run", payload={"cron_job_id": str(job.id)}),
        )
        due.running_task_id = run.id
        await session.flush()
        return run.id

    async def carry_on(session: AsyncSession) -> None:
        await human.start_resume(session, await session.get(HumanCollaboration, row.id))

    running, _ = await overlapping(db_engine, start, carry_on)
    await db_session.refresh(row)
    await db_session.refresh(job)
    assert (row.status, job.running_task_id) == ("answered", running)
    assert await resumed(db_session, row) == []
    # 那一次跑完，答复照样接着用上。
    job.running_task_id = None
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    assert row.status == "resuming" and len(await resumed(db_session, row)) == 1


# ---- 问别的 AI 员工 ---------------------------------------------------------------------


async def two_requests(session: AsyncSession) -> tuple[Any, Any, Any, list[BotCollaboration]]:
    """同一个群里先后两次请同一位员工帮忙，两条求助都已送达对方。"""
    a, b, actor, route, task, row = await setup_peers(session)
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    other = await chat_task(
        session, a, "再要一份数据", sender="human-id", chat_type="group", chat_id="group"
    )
    await tasks.finish(session, other.id, status="succeeded")
    second = BotCollaboration(
        route_id=route.id,
        source_task_id=other.id,
        origin_user_id=actor.id,
        origin_platform_user_id="human-id",
        source_session_key="group",
        source_relay_session_id=row.source_relay_session_id,
        source_relay_id=row.source_relay_id,
        question="预留多少?",
        status="requested",
        expires_at=row.expires_at,
    )
    session.add(second)
    await session.flush()
    for n, each in enumerate((row, second)):
        await peers.send_message(session, each, route)
        await delivered(
            session, await session.get(OutboxItem, each.request_outbox_id), f"request-{n}"
        )
        await receipt(session, b, mid=f"request-{n}", union="ua")
    await session.commit()
    return a, b, route, [row, second]


async def helper_turns(session: AsyncSession) -> Counter[str]:
    turns = await session.scalars(
        select(Task).where(Task.payload["collaboration_phase"].astext == "helper")
    )
    return Counter(t.payload["collaboration_id"] for t in turns)


async def test_two_schedulers_start_each_request_once(db_session, db_engine):
    _, _, _, rows = await two_requests(db_session)

    async def check(session: AsyncSession) -> int:
        return await peers.tick(session, datetime.now(UTC))

    assert await overlapping(db_engine, check, check, waits=False) == (2, 0)
    assert await helper_turns(db_session) == {str(r.id): 1 for r in rows}


def spoken(bot: Any, mid: str, text: str) -> Any:
    return InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type="group",
        chat_id="group",
        sender={"platform_user_id": "human-id"},
        message_id=mid,
        mentions_bot=True,
        parts=[{"type": "text", "text": text}],
        reply_context={"chat_id": "group", "message_id": mid},
    )


def speak(bot: Any, text: str) -> Step:
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    return lambda s: enqueue_inbound(s, snapshot, spoken(bot, "newer", text), lease_generation=1)


async def test_speaking_up_stops_the_helper_that_is_just_starting(db_session, db_engine):
    """平台正要叫对方开工，人又说话了：这次互助作废，对方那一轮也要停下。"""
    a, _, _, rows = await two_requests(db_session)
    started, turn = await overlapping(
        db_engine, lambda s: peers.tick(s, datetime.now(UTC)), speak(a, "不用查了，改看退货")
    )
    assert started == 2 and turn is not None
    for row in rows:
        await db_session.refresh(row)
        assert row.status == "cancelled" and row.helper_task_id is not None
        helper = await db_session.get(Task, row.helper_task_id)
        assert helper.cancel_requested_at is not None


async def test_speaking_up_also_stops_a_request_being_registered(db_session, db_engine):
    """前一次互助还没完，员工正在登记下一次，人说话了：两次一起停掉，都说明是因为新要求。"""
    a, _, actor, _, first, row = await setup_peers(db_session)
    await tasks.finish(db_session, first.id, status="succeeded")
    await db_session.commit()
    working = await chat_task(
        db_session, a, "再要一份数据", sender="human-id", chat_type="group", chat_id="group"
    )
    made, _ = await overlapping(
        db_engine, lambda s: _help_from(s, working, actor), speak(a, "不用查了，改看退货")
    )
    for each in (row, await db_session.get(BotCollaboration, made.id)):
        await db_session.refresh(each)
        assert (each.status, each.error) == (
            "cancelled",
            "已收到群内新要求，旧一轮停止，将按新要求继续",
        )
    await db_session.refresh(working)
    assert working.cancel_requested_at is not None


async def test_verifying_the_connection_again_sends_a_fresh_pair(db_session, monkeypatch):
    """上一次没核验成，再来一次要重新发两条；上一次的那两条不能顶替。"""
    a, b, route, owner, cipher = await prepared(db_session, monkeypatch)
    before = dict(route.setup)
    await collaboration_setup.begin(db_session, route, a, b, owner, cipher)
    await db_session.commit()
    items = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.payload.has_key("_setup_probe_id"))
        )
    )
    assert Counter((i.payload["_setup_probe_id"], i.payload["_setup_side"]) for i in items) == {
        (probe, side): 1
        for probe in (before["probe_id"], route.setup["probe_id"])
        for side in ("source", "target")
    }
    current = {route.setup["source_outbox_id"], route.setup["target_outbox_id"]}
    assert {
        i.id for i in items if i.payload["_setup_probe_id"] == route.setup["probe_id"]
    } == current
