"""没人 @ 它的回合（主动插话、告警排查）什么时候不跑、什么时候让路，以及群里让它安静。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    BotAllowedUser,
    GroupObserveState,
    OutboxItem,
    RelayServer,
    Task,
    TaskStream,
    User,
    UserIdentity,
)
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_alert_sources as alerts
from tests.integration.test_chat_handler import chat_task
from tests.integration.test_group_observe import (
    CHAT,
    FakeDecider,
    observing_bot,
    quiet_down,
    run_observe,
    say,
    tasks_of,
)
from tests.integration.worker_helpers import build_ctx, user_input


async def member(session: AsyncSession, pid: str) -> User:
    user = User(login_name=f"login-{pid}", display_name=pid, source="sync")
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
    await session.commit()
    return user


async def interjection(engine: AsyncEngine, session: AsyncSession, bot: Bot) -> Task:
    """u1 在群里说了一句没 @ 它的话，判断模型觉得该接：排好的插话回合（还没跑）。"""
    await say(session, bot, "om_topic", "上周退货率多少？有人知道吗")
    (observe,) = await tasks_of(session, bot, "group_observe")
    await quiet_down(session, bot)
    await run_observe(engine, session, observe, FakeDecider(0.9))
    (turn,) = await tasks_of(session, bot, "chat")
    assert turn.payload["origin"] == "observe"
    return turn


async def started(session: AsyncSession, task: Task) -> Task:
    await session.execute(update(Task).where(Task.id == task.id).values(status="running"))
    await session.commit()
    found = await session.get(Task, task.id, populate_existing=True)
    assert found is not None
    return found


async def run_turn(engine: AsyncEngine, session: AsyncSession, task: Task) -> tuple[Task, Any]:
    """跑这一轮，返回结束后的任务与模型替身。"""
    task = await started(session, task)
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done, relay


async def said_nothing(session: AsyncSession, bot: Bot, task: Task) -> bool:
    """这一轮在群里什么都没留下：没开流，也没有要发出去的消息。"""
    stream = await session.scalar(select(TaskStream.task_id).where(TaskStream.task_id == task.id))
    sent = await session.scalar(select(OutboxItem.id).where(OutboxItem.bot_id == bot.id).limit(1))
    return stream is None and sent is None


async def final_text(session: AsyncSession, task: Task) -> str | None:
    return await session.scalar(select(TaskStream.final_text).where(TaskStream.task_id == task.id))


@pytest.mark.parametrize("already_running", [False, True])
async def test_an_interjection_gives_way_to_someone_asking_directly(
    db_engine: AsyncEngine, db_session: AsyncSession, already_running: bool
) -> None:
    """正要插话时有人 @ 了它：插话不说了，@ 的那一轮不受影响，照常回答。"""
    bot = await observing_bot(db_session)
    turn = await interjection(db_engine, db_session, bot)
    asked = await say(db_session, bot, "om_ask", "@销售 昨天订单多少", mentions_bot=True)
    assert asked is not None and asked.id != turn.id
    if already_running:
        await started(db_session, asked)

    done, relay = await run_turn(db_engine, db_session, turn)
    assert (done.status, done.error_code) == ("cancelled", "observe_yielded")
    assert relay.requests == [] and await said_nothing(db_session, bot, turn)

    kept = await db_session.get(Task, asked.id, populate_existing=True)
    assert kept is not None and kept.cancel_requested_at is None
    answered, asked_relay = await run_turn(db_engine, db_session, asked)
    assert answered.status == "succeeded"
    assert user_input(asked_relay.requests[0]) == "昨天订单多少"


async def test_an_interjection_is_dropped_while_background_work_is_running(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """会话还有后台任务在跑：@ 它的消息会排队等，插话过后就没意义了，直接不说。"""
    bot = await observing_bot(db_session)
    turn = await interjection(db_engine, db_session, bot)
    # 后台阶段的主人就是说那句话的人：插话是它自己要说，照样不写进他的进程。
    db_session.add(
        BackgroundRun(
            bot_id=bot.id,
            session_key=CHAT,
            relay_session_id=bot.id,
            origin_task_id=turn.id,
            owner_platform_user_id="u1",
            platform="feishu",
            chat_id=CHAT,
            chat_type="group",
            tasks=[{"id": "a", "description": "导出订单", "status": "running"}],
            deadline=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.commit()

    done, relay = await run_turn(db_engine, db_session, turn)
    assert (done.status, done.error_code) == ("cancelled", "observe_yielded")
    assert relay.requests == [] and await said_nothing(db_session, bot, turn)
    run = await db_session.scalar(select(BackgroundRun))
    assert run is not None and run.state == "running"


@pytest.mark.parametrize("speaker", ["listed", "unlisted", "unknown"])
async def test_interjections_respect_the_allowed_list_silently(
    db_engine: AsyncEngine, db_session: AsyncSession, speaker: str
) -> None:
    """名单外的人、认不出的人说的话引出的插话：不跑，也不在群里回「没有权限」。"""
    bot = await observing_bot(db_session)
    listed = await member(db_session, "u1" if speaker == "listed" else "u_other")
    if speaker == "unlisted":
        await member(db_session, "u1")
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=listed.id))
    await db_session.commit()
    turn = await interjection(db_engine, db_session, bot)

    done, relay = await run_turn(db_engine, db_session, turn)
    if speaker == "listed":
        assert done.status == "succeeded" and len(relay.requests) == 1
        return
    assert (done.status, done.error_code) == ("cancelled", "observe_not_allowed")
    assert relay.requests == [] and await said_nothing(db_session, bot, turn)


async def unplug(session: AsyncSession, bot: Bot, how: str) -> None:
    """员工的运行时不可用：实例停用了，或者根本没绑。"""
    if how == "disabled":
        relay = await session.get(RelayServer, bot.relay_server_id)
        assert relay is not None
        relay.is_active = False
    else:
        bot.relay_server_id = None
    await session.commit()


@pytest.mark.parametrize("how", ["disabled", "unbound"])
async def test_an_interjection_without_a_runtime_ends_silently(
    db_engine: AsyncEngine, db_session: AsyncSession, how: str
) -> None:
    bot = await observing_bot(db_session)
    turn = await interjection(db_engine, db_session, bot)
    await unplug(db_session, bot, how)
    done, relay = await run_turn(db_engine, db_session, turn)
    assert (done.status, done.error_code) == ("cancelled", "relay_unavailable")
    assert relay.requests == [] and await said_nothing(db_session, bot, turn)


@pytest.mark.parametrize("how", ["disabled", "unbound"])
async def test_an_alert_turn_without_a_runtime_ends_silently(
    db_engine: AsyncEngine, db_session: AsyncSession, how: str
) -> None:
    """告警群里没人问它：运行时不可用时不能每来一条告警就报一次错。"""
    bot, _, _ = await alerts.setup(db_session)
    turn = await alerts.alert(db_session, bot, "om_alert", "告警名称: 网关异常")
    await unplug(db_session, bot, how)
    done, relay = await run_turn(db_engine, db_session, turn)
    assert (done.status, done.error_code) == ("cancelled", "relay_unavailable")
    assert relay.requests == [] and await said_nothing(db_session, bot, turn)


async def judged(engine: AsyncEngine, session: AsyncSession, bot: Bot, mid: str) -> bool:
    """群里又有人说了一句没 @ 它的话：它有没有去问判断模型要不要接。"""
    await say(session, bot, mid, "上周退货率多少？")
    await quiet_down(session, bot)
    decider = FakeDecider(0.05)
    await run_observe(engine, session, (await tasks_of(session, bot, "group_observe"))[-1], decider)
    return bool(decider.calls)


async def test_the_group_can_quiet_it_and_let_it_speak_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await observing_bot(db_session)

    async def command(mid: str, text: str) -> str | None:
        task = await say(db_session, bot, mid, text, mentions_bot=True)
        done, relay = await run_turn(db_engine, db_session, task)
        assert done.status == "succeeded" and relay.requests == []
        return await final_text(db_session, done)

    assert await judged(db_engine, db_session, bot, "om_1")
    before = datetime.now(UTC)
    assert await command("om_2", "@销售 安静") == msg("observe_muted")
    state = await db_session.get(GroupObserveState, (bot.id, CHAT), populate_existing=True)
    assert state is not None and state.muted_until is not None
    # 回的话里说的是接下来 2 小时。
    assert timedelta(minutes=119) < state.muted_until - before < timedelta(minutes=121)
    assert not await judged(db_engine, db_session, bot, "om_3")

    assert await command("om_4", "@销售 可以说话了") == msg("observe_unmuted")
    await db_session.refresh(state)
    assert state.muted_until is None
    assert await judged(db_engine, db_session, bot, "om_5")


@pytest.mark.parametrize("where", ["not_observing", "private_chat"])
async def test_quiet_is_an_ordinary_message_where_there_is_nothing_to_quiet(
    db_engine: AsyncEngine, db_session: AsyncSession, where: str
) -> None:
    """没开旁听的员工、私聊里：「安静」只是一句普通的话，照常交给模型。"""
    bot = await observing_bot(db_session, mode="off" if where == "not_observing" else "on")
    if where == "not_observing":
        task = await say(db_session, bot, "om_1", "@销售 安静", mentions_bot=True)
    else:
        task = await chat_task(db_session, bot, "安静", sender="u1", chat_id="oc_private")
    done, relay = await run_turn(db_engine, db_session, task)
    assert done.status == "succeeded"
    assert user_input(relay.requests[0]) == "安静"
    chat = CHAT if where == "not_observing" else "oc_private"
    state = await db_session.get(GroupObserveState, (bot.id, chat), populate_existing=True)
    assert state is None or state.muted_until is None
