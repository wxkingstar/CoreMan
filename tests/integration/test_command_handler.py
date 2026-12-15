import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import sessions
from coreman.core.db.models import Bot, CredentialRequest, InboundEvent, TaskStream
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.commands import CommandHandler
from coreman.runtime.worker.credential_resume import CredentialResumeHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _command_task(  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    bot: Bot,
    command: str,
    session_key: str = "zs",
    *,
    sender: str | None = None,
):
    """快车道的命令任务。给了 `sender` 就是群里的：会话键是群，发话人另算。"""
    ev = InboundEvent(
        bot_id=bot.id,
        platform=bot.platform,
        platform_msg_id=f"m-{uuid.uuid4()}",
        kind="message",
        chat_type="group" if sender else "single",
        chat_id=session_key,
        sender_platform_user_id=sender or session_key,
        payload={"text": command},
        reply_context={"gateway_instance": "gw", "req_id": f"r-{command}"},
    )
    db_session.add(ev)
    await db_session.flush()
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="command",
            lane="fast",
            payload={
                "command": command,
                "bot_key": bot.bot_key,
                "platform_user_id": sender or session_key,
            },
            session_key=session_key,
            inbound_event_id=ev.id,
        ),
    )
    await db_session.commit()
    assert t
    return t


async def _running(db_session: AsyncSession, bot: Bot, session_key: str, asker: str | None):  # type: ignore[no-untyped-def]
    """会话里一条正在执行的对话任务。`asker` 是网关记在载荷里的提问人；平台自己排的没有。"""
    t = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"platform_user_id": asker} if asker else {},
            session_key=session_key,
        ),
    )
    assert t
    await instances.register(
        db_session, instance_id="w", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(db_session, lane="normal", instance_id="w")
    assert claimed is not None and claimed.id == t.id
    await tasks.start(db_session, t.id)
    await db_session.commit()
    return t


async def _receipt(db_session: AsyncSession, task_id: int) -> str | None:
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == task_id))
    ).scalar_one()
    return stream.final_text


async def test_reset_and_stop(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    bot, _relay, _cipher = await seed_bot(db_session)
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    running = await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", payload={}, session_key="zs")
    )
    assert running
    await db_session.commit()
    # tasks.claimed_by 有外键，认领之前实例必须先登记（与 tests/integration/test_bus_tasks.py 同）。
    await instances.register(
        db_session, instance_id="w", service="worker", version="dev", capacity=1
    )
    assert await tasks.claim(db_session, lane="normal", instance_id="w") is not None
    await tasks.start(db_session, running.id)
    await db_session.commit()
    reset = await _command_task(db_session, bot, "reset")
    await CommandHandler().run(build_ctx(db_engine, reset))
    assert await sessions.list_for_bot(db_session, bot.id) == []
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == reset.id))
    ).scalar_one()
    assert (
        stream.is_complete
        and stream.final_text == msg("session_reset_ok")
        and stream.reply_context["req_id"] == "r-reset"
    )
    stop = await _command_task(db_session, bot, "stop")
    await CommandHandler().run(build_ctx(db_engine, stop))
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == stop.id))
    ).scalar_one()
    assert stream.final_text == msg("stopped")
    row = await tasks.get(db_session, running.id)
    assert row and row.cancel_reason == "user_stop"
    stop2 = await _command_task(db_session, bot, "stop", session_key="other")
    await CommandHandler().run(build_ctx(db_engine, stop2))
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == stop2.id))
    ).scalar_one()
    assert stream.final_text == msg("nothing_running")
    done = await tasks.get(db_session, stop2.id)
    assert done and done.status == "succeeded"


async def test_commands_clear_pending_states_and_respect_announcements(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat import interactions
    from coreman.core.db.models import Announcement, InteractionState

    bot, _relay, _cipher = await seed_bot(db_session)
    await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="choice",
        scope_key=interactions.choice_scope(bot.id, "zs"),
        state={},
    )
    await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="session_switch",
        scope_key=interactions.session_scope(bot.id, "zs"),
        state={},
    )
    await db_session.commit()
    reset = await _command_task(db_session, bot, "reset")  # payload 里带 platform_user_id="zs"
    await CommandHandler().run(build_ctx(db_engine, reset))
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    db_session.add(Announcement(scope="global", content="全站维护"))
    await db_session.commit()
    stop = await _command_task(db_session, bot, "stop")
    await CommandHandler().run(build_ctx(db_engine, stop))
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == stop.id))
    ).scalar_one()
    assert stream.final_text == "全站维护"


async def test_reset_resolves_open_userid_before_clearing_states(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """快车道 reset：待答状态按解析后的明文 userid 建，用密文 id 发命令也要清得掉。"""
    from coreman.core.chat import interactions
    from coreman.core.db.models import InteractionState, User, UserIdentity

    wo = "wo" + "A" * 40
    bot, _relay, _cipher = await seed_bot(db_session)
    zhangsan = User(login_name="zhangsan", display_name="张三")
    db_session.add(zhangsan)
    await db_session.flush()
    db_session.add(
        UserIdentity(user_id=zhangsan.id, platform="wecom", platform_user_id="zs", open_id=wo)
    )
    for kind in ("choice", "relay_switch"):
        await interactions.open_state(
            db_session,
            bot_id=bot.id,
            kind=kind,
            scope_key=interactions.choice_scope(bot.id, "zs"),
            state={},
        )
    await db_session.commit()
    # 网关给单聊命令写的 session_key/platform_user_id 都是这串密文 id。
    reset = await _command_task(db_session, bot, "reset", session_key=wo)
    await CommandHandler().run(build_ctx(db_engine, reset))
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == reset.id))
    ).scalar_one()
    assert stream.final_text == msg("session_reset_ok")
    # 库里没有这个人：发言者 id 保持密文原样，按原样建的状态同样清得掉。
    stranger = "wo" + "B" * 40
    await interactions.open_state(
        db_session,
        bot_id=bot.id,
        kind="choice",
        scope_key=interactions.choice_scope(bot.id, stranger),
        state={},
    )
    await db_session.commit()
    reset2 = await _command_task(db_session, bot, "reset", session_key=stranger)
    await CommandHandler().run(build_ctx(db_engine, reset2))
    assert (await db_session.execute(select(InteractionState))).scalars().all() == []


async def _queued_resume(db_session: AsyncSession, *, origin_running: bool):  # type: ignore[no-untyped-def]
    """提交表单时来源那一轮还在跑：续接任务排在它后面。"""
    from coreman.core.personal_credentials import service
    from tests.integration.credential_helpers import (
        BODY,
        VALUES,
        cap_for,
        login_app,
        owner,
        seed_chat_session,
    )

    bot, user, origin, cipher = await owner(db_session, platform="wecom")
    await login_app(db_session, "wecom")
    await seed_chat_session(db_session, bot, origin)
    opened = await service.open_request(
        db_session, cipher, cap_for(bot, user, origin), BODY, base_url="http://localhost"
    )
    await db_session.commit()
    await service.submit(db_session, cipher, opened.request_id, actor_id=user.id, values=VALUES)
    if not origin_running:
        await tasks.finish(db_session, origin.id, status="succeeded")
    await db_session.commit()
    row = await db_session.get(CredentialRequest, opened.request_id)
    assert row is not None and row.resume_task_id is not None
    resume = await tasks.get(db_session, row.resume_task_id)
    assert resume is not None and resume.status == "queued"
    return bot, origin, resume


async def test_stop_also_cancels_a_credential_resume_queued_behind_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, origin, resume = await _queued_resume(db_session, origin_running=True)
    stop = await _command_task(db_session, bot, "stop", session_key=origin.session_key)
    await CommandHandler().run(build_ctx(db_engine, stop))
    resume = await tasks.get(db_session, resume.id)
    assert resume and resume.cancel_requested_at is not None
    assert resume.cancel_reason == "user_stop"
    # 来源那一轮收尾之后，续接任务被认领也只是按取消结掉，不会再去问模型。
    await tasks.finish(db_session, origin.id, status="cancelled")
    await db_session.commit()
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    assert claimed is not None and claimed.id == resume.id
    fake = FakeRelay("normal")
    await CredentialResumeHandler().run(
        build_ctx(db_engine, claimed, relay_client_factory=lambda _r: fake.client())
    )
    done = await tasks.get(db_session, resume.id)
    assert done and done.status == "cancelled"
    assert fake.requests == []


async def test_stop_counts_a_queued_credential_resume_as_something_to_stop(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, origin, resume = await _queued_resume(db_session, origin_running=False)
    stop = await _command_task(db_session, bot, "stop", session_key=origin.session_key)
    await CommandHandler().run(build_ctx(db_engine, stop))
    stream = (
        await db_session.execute(select(TaskStream).where(TaskStream.task_id == stop.id))
    ).scalar_one()
    assert stream.final_text == msg("stopped")
    resume = await tasks.get(db_session, resume.id)
    assert resume and resume.cancel_requested_at is not None


@pytest.mark.parametrize("platform", ["wecom", "feishu"])
async def test_group_stop_only_cancels_the_speakers_own_task(
    db_engine: AsyncEngine, db_session: AsyncSession, platform: str
) -> None:
    """群里甲、乙各有一条在跑：甲发「停止」只停甲的，乙交代的照样做完，回执也这么说。"""
    bot, _relay, _cipher = await seed_bot(db_session)
    bot.platform = platform
    mine = await _running(db_session, bot, "g1", "zs")
    theirs = await _running(db_session, bot, "g1", "ls")
    stop = await _command_task(db_session, bot, "stop", "g1", sender="zs")
    await CommandHandler().run(build_ctx(db_engine, stop))
    other = await tasks.get(db_session, theirs.id)
    assert other and other.cancel_requested_at is None
    own = await tasks.get(db_session, mine.id)
    assert own and own.cancel_reason == "user_stop"
    assert await _receipt(db_session, stop.id) == msg("stopped_own")
    # 乙自己发「停止」才停得掉；甲那条已经在停，不再算「别人的还在继续」。
    stop2 = await _command_task(db_session, bot, "stop", "g1", sender="ls")
    await CommandHandler().run(build_ctx(db_engine, stop2))
    other = await tasks.get(db_session, theirs.id)
    assert other and other.cancel_reason == "user_stop"
    assert await _receipt(db_session, stop2.id) == msg("stopped")


@pytest.mark.parametrize("asker", ["ls", None])
async def test_group_stop_with_nothing_of_ones_own_leaves_the_rest_running_and_says_so(
    db_engine: AsyncEngine, db_session: AsyncSession, asker: str | None
) -> None:
    """发话人自己没有在跑的：别人交代的、平台自己排的（没有提问人）都不动，回执不说「已停止」。"""
    bot, _relay, _cipher = await seed_bot(db_session)
    running = await _running(db_session, bot, "g1", asker)
    stop = await _command_task(db_session, bot, "stop", "g1", sender="zs")
    await CommandHandler().run(build_ctx(db_engine, stop))
    row = await tasks.get(db_session, running.id)
    assert row and row.cancel_requested_at is None
    assert await _receipt(db_session, stop.id) == msg("nothing_running_own")


async def test_group_stop_typed_as_a_chat_message_follows_the_same_rule(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """网关没按命令分流、由对话流水线就地处理的「停止」是同一口径。"""
    from tests.integration.test_chat_handler import chat_task, run

    bot, _relay, _cipher = await seed_bot(db_session)
    theirs = await _running(db_session, bot, "g1", "ls")
    fake = FakeRelay("normal")
    stop = await chat_task(db_session, bot, "停止", sender="zs", chat_type="group", chat_id="g1")
    await run(db_engine, stop, fake)
    other = await tasks.get(db_session, theirs.id)
    assert other and other.cancel_requested_at is None
    assert await _receipt(db_session, stop.id) == msg("nothing_running_own")
    assert fake.requests == []


async def test_group_stop_leaves_someone_elses_queued_resume(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """排在别人那一轮后面的续接任务也是别人的：甲发「停止」不取消，本人发才取消。"""
    from coreman.core.personal_credentials.service import RESUME_KIND

    bot, _relay, _cipher = await seed_bot(db_session)
    resume = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind=RESUME_KIND,
            payload={"platform_user_id": "ls", "serialize_session": True},
            session_key="g1",
        ),
    )
    assert resume
    stop = await _command_task(db_session, bot, "stop", "g1", sender="zs")
    await CommandHandler().run(build_ctx(db_engine, stop))
    row = await tasks.get(db_session, resume.id)
    assert row and row.cancel_requested_at is None
    assert await _receipt(db_session, stop.id) == msg("nothing_running")
    stop2 = await _command_task(db_session, bot, "stop", "g1", sender="ls")
    await CommandHandler().run(build_ctx(db_engine, stop2))
    row = await tasks.get(db_session, resume.id)
    assert row and row.cancel_reason == "user_stop"
    assert await _receipt(db_session, stop2.id) == msg("stopped")


async def test_private_stop_still_cancels_whatever_runs_in_the_session(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """私聊不分是谁问的：载荷里记着别的提问人、或根本没有提问人的任务，照旧一起停。"""
    bot, _relay, _cipher = await seed_bot(db_session)
    running = [await _running(db_session, bot, "zs", asker) for asker in ("ls", None)]
    stop = await _command_task(db_session, bot, "stop")
    await CommandHandler().run(build_ctx(db_engine, stop))
    for t in running:
        row = await tasks.get(db_session, t.id)
        assert row and row.cancel_reason == "user_stop"
    assert await _receipt(db_session, stop.id) == msg("stopped")


async def test_feishu_reset_reply_is_a_new_session_divider(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """飞书重置成功：回执交给网关发「新会话」分割线（私聊）或分隔卡片（群）；失败照旧回文字。"""
    from coreman.core.db.models import OutboxItem
    from coreman.runtime.worker.commands import new_session_reply

    bot, _relay, _cipher = await seed_bot(db_session)
    bot.platform = "feishu"
    task = await _command_task(db_session, bot, "reset")
    inbound = await db_session.get(InboundEvent, task.inbound_event_id)
    assert inbound
    inbound.reply_context = {**inbound.reply_context, "message_id": "om_cmd"}
    ctx = build_ctx(db_engine, task)
    assert not await new_session_reply(
        db_session,
        ctx,
        bot=bot,
        inbound=inbound,
        chat_type="single",
        text=msg("session_reset_failed"),
    )
    for chat_type in ("single", "group"):
        assert await new_session_reply(
            db_session,
            ctx,
            bot=bot,
            inbound=inbound,
            chat_type=chat_type,
            text=msg("session_reset_ok"),
        )
    await db_session.commit()
    (item,) = (await db_session.execute(select(OutboxItem))).scalars().all()  # 同一轮只排一次
    assert item.target == {"chat_id": inbound.chat_id, "message_id": "om_cmd"}
    assert item.payload == {
        "_new_session": {
            "single": True,
            "label": msg("new_session_divider"),
            "hint": msg("new_session_hint"),
        },
        "text": msg("session_reset_ok"),
    }
    bot.platform = "wecom"
    assert not await new_session_reply(
        db_session, ctx, bot=bot, inbound=inbound, chat_type="single", text=msg("session_reset_ok")
    )
