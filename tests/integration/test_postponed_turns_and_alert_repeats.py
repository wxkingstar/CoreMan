"""排在以后重来的一轮提前时不等正被人动的那条；同一条告警处理两次只排查一次。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import alert_sources
from coreman.core.db.models import Bot, InboundEvent, Task
from coreman.core.wecom.messages import InboundMessage
from tests.integration.test_alert_sources import alert, chat_tasks, setup
from tests.integration.test_background_phase_repeats import beside
from tests.integration.worker_helpers import seed_bot


async def postponed(
    session: AsyncSession, bot: Bot, until: datetime, session_key: str = "work:T-1"
) -> Task:
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={tasks.REDO_KEY: True},
            session_key=session_key,
            run_after=until,
        ),
    )
    await session.commit()
    assert task is not None
    return task


async def test_bringing_turns_forward_skips_the_one_being_paused(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """刚做成的一轮不能卡在别人还没点完的「暂停」上；没被动的照样提前，别的会话、别的员工的不动。"""
    bot, _, _ = await seed_bot(db_session)
    until = datetime.now(UTC) + timedelta(hours=1)
    pausing = await postponed(db_session, bot, until)
    free = await postponed(db_session, bot, until)
    colleague = Bot(
        bot_key="backup_bot",
        platform=bot.platform,
        name="备用",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/backup",
        credentials_enc="x",
    )
    db_session.add(colleague)
    await db_session.flush()
    unrelated = [
        await postponed(db_session, bot, until, "work:T-2"),
        await postponed(db_session, colleague, until),
    ]
    await beside(
        db_engine,
        lambda session: tasks.request_cancel(session, pausing.id, "paused"),
        lambda session: tasks.release_redo(session, bot.id, "work:T-1"),
    )
    await db_session.refresh(pausing)
    await db_session.refresh(free)
    assert pausing.run_after == until and pausing.cancel_requested_at is not None
    assert not tasks.postponed(free)
    for task in unrelated:
        await db_session.refresh(task)
    assert [task.run_after for task in unrelated] == [until, until]


async def test_bringing_turns_forward_is_not_held_up_by_records_about_them(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """有人正给这一轮记附属数据（只引用它、不改它）：不算被动过，照样提前。"""
    bot, _, _ = await seed_bot(db_session)
    turn = await postponed(db_session, bot, datetime.now(UTC) + timedelta(hours=1))
    await beside(
        db_engine,
        lambda session: streams.create(
            session,
            task_id=turn.id,
            bot_id=bot.id,
            platform="feishu",
            stream_id="s-1",
            reply_context={},
            lease_generation=1,
            running_since=datetime.now(UTC),
        ),
        lambda session: tasks.release_redo(session, bot.id, "work:T-1"),
    )
    await db_session.refresh(turn)
    assert not tasks.postponed(turn)


async def test_one_alert_message_is_investigated_once(db_session: AsyncSession) -> None:
    bot, _, source = await setup(db_session)
    source.dedupe_seconds = 0
    await db_session.commit()
    first = await alert(db_session, bot, "m1", "告警名称: 网关异常")
    assert first is not None
    await tasks.finish(db_session, first.id, status="succeeded")
    await db_session.commit()
    event = await db_session.scalar(
        select(InboundEvent).where(InboundEvent.platform_msg_id == "m1")
    )
    assert event is not None
    # 同一条消息再走一遍：窗口已过、上一轮也做完了，仍不重新排查。
    again = await alert_sources.trigger(
        db_session,
        bot.bot_key,
        source,
        InboundMessage.model_validate(event.payload),
        event.payload,
        event.id,
    )
    await db_session.commit()
    assert again is None and [t.id for t in await chat_tasks(db_session, bot)] == [first.id]
    # 新的一条同名告警才再查。
    second = await alert(db_session, bot, "m2", "告警名称: 网关异常")
    assert second is not None and len(await chat_tasks(db_session, bot)) == 2
