import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatSession, User


async def _bot(session: AsyncSession) -> Bot:
    u = User(login_name="c", display_name="c")
    session.add(u)
    await session.flush()
    b = Bot(
        bot_key="bb",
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


async def test_ttl_backend_and_speaker_change(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    u1, u2 = uuid.uuid4(), uuid.uuid4()
    first = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=u1,
    )
    await db_session.commit()
    assert first.is_new and not first.speaker_changed
    row = (await db_session.execute(select(ChatSession))).scalar_one()
    assert row.relay_session_id == first.relay_session_id and row.last_speaker_user_id == u1
    again = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=u2,
    )
    await db_session.commit()
    assert (
        not again.is_new
        and again.relay_session_id == first.relay_session_id
        and again.speaker_changed
    )
    same = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=u2,
    )
    assert not same.speaker_changed
    codex = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=u2,
    )
    await db_session.commit()
    assert codex.is_new and codex.relay_session_id != first.relay_session_id
    row = (await db_session.execute(select(ChatSession))).scalar_one()
    row.last_active_at = datetime.now(UTC) - timedelta(hours=73)
    await db_session.commit()
    expired = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    assert expired.is_new and expired.relay_session_id != codex.relay_session_id
    assert (
        await sessions.clear(db_session, bot.id, "g1") is True
        and await sessions.clear(db_session, bot.id, "nope") is False
    )
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="b",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    assert await sessions.clear_bot(db_session, bot.id) == 2
    await db_session.commit()
    assert await sessions.list_for_bot(db_session, bot.id) == []


async def test_carry_over_keeps_moved_sessions_and_hands_others_their_history(
    db_session: AsyncSession,
) -> None:
    from coreman.core.chat.session_carry import carried_context
    from coreman.core.db.models import ChatLog

    bot = await _bot(db_session)
    moved = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    stuck = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="b",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    now = datetime.now(UTC)
    for i, (text, reply) in enumerate([("第一个问题", "第一个回答"), ("第二个问题", "第二个回答")]):
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform="wecom",
                chat_type="single",
                session_key="b",
                relay_session_id=stuck.relay_session_id,
                user_name="张三",
                message_type="text",
                status="success",
                request_at=now + timedelta(seconds=i),
                message_content=text,
                response_content=reply,
            )
        )
    await sessions.carry_over(db_session, bot.id, backend="claude", keep={moved.relay_session_id})
    # 连换两次还没聊过：仍记最初那条会话。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep={moved.relay_session_id})
    await db_session.commit()
    again = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    # 带过去的原样续用，也记下自己：首轮续接文本交给驱动备用。
    assert again.relay_session_id == moved.relay_session_id
    assert again.inherited_from == moved.relay_session_id
    first = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="b",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    assert first.relay_session_id != stuck.relay_session_id and not first.is_new
    assert first.inherited_from == stuck.relay_session_id
    note = await carried_context(
        db_session, bot_id=bot.id, session_key="b", relay_session_ids=[first.inherited_from]
    )
    assert note is not None
    assert note.index("张三：第一个问题") < note.index("你：第二个回答")
    await db_session.commit()
    # 首轮没成功收尾：下一轮仍带上。
    retry = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="b",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    assert retry.relay_session_id == first.relay_session_id
    assert retry.inherited_from == stuck.relay_session_id
    # 成功收尾后不再带。
    await sessions.settle_carry(
        db_session, bot_id=bot.id, session_key="b", relay_session_id=first.relay_session_id
    )
    await db_session.commit()
    second = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="b",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    assert second.relay_session_id == first.relay_session_id and second.inherited_from is None


async def test_round_trip_switch_still_carries_what_was_said_before_the_first_switch(
    db_session: AsyncSession,
) -> None:
    from coreman.core.chat.session_carry import carried_context
    from coreman.core.db.models import ChatLog, ChatSession

    bot = await _bot(db_session)

    async def turn(backend: str):  # type: ignore[no-untyped-def]
        return await sessions.get_or_create(
            db_session,
            bot_id=bot.id,
            session_key="a",
            backend=backend,
            ttl_hours=72,
            speaker_user_id=None,
        )

    def log(sid: uuid.UUID, text: str, reply: str, at: datetime) -> None:
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform="wecom",
                chat_type="single",
                session_key="a",
                relay_session_id=sid,
                user_name="张三",
                message_type="text",
                status="success",
                request_at=at,
                message_content=text,
                response_content=reply,
            )
        )

    now = datetime.now(UTC)
    first = await turn("claude")
    log(first.relay_session_id, "最早的问题", "最早的回答", now)
    # 第一次切换：换到另一种底座，原生会话带不过去。
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    second = await turn("codex")
    assert second.relay_session_id != first.relay_session_id
    assert second.lineage == (first.relay_session_id,)
    log(second.relay_session_id, "中间的问题", "中间的回答", now + timedelta(seconds=1))
    await sessions.settle_carry(
        db_session, bot_id=bot.id, session_key="a", relay_session_id=second.relay_session_id
    )
    # 第二次切换：换回来。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    third = await turn("claude")
    assert third.lineage == (first.relay_session_id, second.relay_session_id)
    note = await carried_context(
        db_session,
        bot_id=bot.id,
        session_key="a",
        relay_session_ids=[*third.lineage, third.inherited_from],
    )
    assert note is not None
    assert note.index("最早的问题") < note.index("中间的问题")
    # 会话过期换新之后，沿革清空：之前的内容不再跟过来。
    row = await db_session.get(ChatSession, (bot.id, "a"), populate_existing=True)
    assert row is not None
    row.last_active_at = now - timedelta(hours=100)
    await db_session.flush()
    fresh = await turn("claude")
    assert fresh.is_new and fresh.lineage == () and fresh.inherited_from is None


async def test_switch_notice_is_taken_once_and_dropped_with_the_session(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)

    async def turn(key: str, backend: str = "codex") -> sessions.SessionInfo:
        info = await sessions.get_or_create(
            db_session,
            bot_id=bot.id,
            session_key=key,
            backend=backend,
            ttl_hours=72,
            speaker_user_id=None,
        )
        await db_session.commit()
        return info

    assert (await turn("zs")).switch_notice is None
    await turn("group-1")
    await turn("stale")
    # 自动切换换了这位员工的模型：它的每个会话都记下换成了哪个模型。
    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
    await db_session.commit()
    assert (await turn("zs")).switch_notice == "codex/demo"
    # 每个会话各取一次，取走即清空。
    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") == (
        "codex/demo"
    )
    await db_session.commit()
    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") is None
    assert (await turn("zs")).switch_notice is None
    assert (await turn("group-1")).switch_notice == "codex/demo"
    # 会话换新了（过期、又换了底座）就没有「接着处理」可言：不再提醒。
    row = await db_session.get(ChatSession, (bot.id, "stale"))
    assert row is not None
    row.last_active_at = datetime.now(UTC) - timedelta(hours=73)
    await db_session.commit()
    assert (await turn("stale")).switch_notice is None
    assert (await turn("group-1", backend="claude")).switch_notice is None
    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="stale") is None


async def test_switching_to_another_session_drops_the_switch_notice(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await sessions.mark_switch_notice(db_session, bot.id, "codex/demo")
    await db_session.commit()
    # 指向历史会话或换新（renew）之后，「接着处理」说的已经不是这个会话了。
    await sessions.switch_to(
        db_session,
        bot_id=bot.id,
        session_key="zs",
        relay_session_id=uuid.uuid4(),
        backend="codex",
        speaker_user_id=None,
    )
    await db_session.commit()
    assert await sessions.take_switch_notice(db_session, bot_id=bot.id, session_key="zs") is None
