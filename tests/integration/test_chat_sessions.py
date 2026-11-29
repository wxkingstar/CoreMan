import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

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


# ---- 只改绑定之后：原生记录还在上一个实例上的记号 ----


async def _session(session: AsyncSession, bot: Bot, key: str = "g1") -> sessions.SessionInfo:
    return await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )


async def test_rebound_note_belongs_to_the_relay_session_it_was_written_for(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    first = await _session(db_session, bot)
    assert first.rebound_from is None
    previous = uuid.uuid4()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={first.relay_session_id},
        relay_id=previous,
        directory="/data/old",
    )
    await db_session.commit()

    found = await sessions.rebound_for(db_session, bot.id, "g1", first.relay_session_id)
    again = await _session(db_session, bot)
    assert again.rebound_from == sessions.Rebound(previous, "/data/old")
    assert found == again.rebound_from
    # 会话键现在指的不是这个 relay 会话、或根本没有这个会话键：不算。
    assert await sessions.rebound_for(db_session, bot.id, "g1", uuid.uuid4()) is None
    assert await sessions.rebound_for(db_session, bot.id, "nobody", first.relay_session_id) is None
    # 会话过期换新之后，旧记号自然作废（列里的值不用清）。
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    row.last_active_at = datetime.now(UTC) - timedelta(hours=100)
    await db_session.commit()
    renewed = await _session(db_session, bot)
    await db_session.commit()
    assert renewed.is_new and renewed.rebound_from is None
    await db_session.refresh(row)
    assert row.rebound_from is not None and sessions.rebound_of(row) is None


async def test_malformed_rebound_note_counts_as_none(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    sid = str(info.relay_session_id)
    notes: list[object] = [
        {"session": sid, "relay": "not-a-uuid", "dir": "/d"},
        {"session": sid, "dir": "/d"},
        {"session": sid, "relay": str(uuid.uuid4())},
        {"relay": str(uuid.uuid4()), "dir": "/d"},
        ["not", "an", "object"],
        "text",
    ]
    for note in notes:
        row.rebound_from = note  # type: ignore[assignment]
        await db_session.commit()
        assert sessions.rebound_of(row) is None, note
        assert (await _session(db_session, bot)).rebound_from is None, note
    assert sessions.rebound_of(None) is None


async def test_mark_rebound_keeps_an_earlier_note_and_touches_only_the_named_sessions(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    a, b, _ = [await _session(db_session, bot, key) for key in ("g1", "g2", "g3")]
    first, second = uuid.uuid4(), uuid.uuid4()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id},
        relay_id=first,
        directory="/data/one",
    )
    # 又改绑了一次：g1 中间没聊过，原生记录仍在最初那个实例上；g2 这次才记上；g3 没点名。
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id, b.relay_session_id},
        relay_id=second,
        directory="/data/two",
    )
    await db_session.commit()

    assert (await _session(db_session, bot, "g1")).rebound_from == sessions.Rebound(
        first, "/data/one"
    )
    assert (await _session(db_session, bot, "g2")).rebound_from == sessions.Rebound(
        second, "/data/two"
    )
    assert (await _session(db_session, bot, "g3")).rebound_from is None


async def test_settle_rebound_clears_only_the_relay_session_it_names(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    a, b = [await _session(db_session, bot, key) for key in ("g1", "g2")]
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id, b.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    # 点的不是会话键现在这个 relay 会话：不动。
    await sessions.settle_rebound(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=uuid.uuid4()
    )
    await db_session.commit()
    assert (await _session(db_session, bot, "g1")).rebound_from is not None

    await sessions.settle_rebound(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=a.relay_session_id
    )
    await db_session.commit()
    assert (await _session(db_session, bot, "g1")).rebound_from is None
    assert (await _session(db_session, bot, "g2")).rebound_from is not None


async def test_detach_gives_the_key_a_new_session_and_keeps_the_old_one_in_the_lineage(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    old = info.relay_session_id
    # 节点确认过这个会话做了状态镜像：换新之后的会话不再算做过。
    await sessions.note_state_mirror(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=old, mirrored=True
    )
    await sessions.mark_rebound(
        db_session, bot.id, relay_sessions={old}, relay_id=uuid.uuid4(), directory="/data/old"
    )
    await db_session.commit()
    info = await _session(db_session, bot)
    assert info.rebound_from is not None and info.state_mirrored

    detached = await sessions.detach(db_session, bot_id=bot.id, session_key="g1", info=info)
    await db_session.commit()

    # 换了新会话：原会话进沿革，首轮带上原对话；新会话没有「还在上一个实例上」的记号。
    assert detached.relay_session_id != old and detached.inherited_from == old
    assert detached.lineage == (old,) and detached.rebound_from is None
    assert not detached.state_mirrored
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None and row.relay_session_id == detached.relay_session_id
    assert row.lineage == [{"id": str(old), "backend": "claude"}]
    again = await _session(db_session, bot)
    assert again.relay_session_id == detached.relay_session_id
    assert again.inherited_from == old and again.rebound_from is None
    # 会话键已经不指向 info 里那个会话：什么都不做，原样返回。
    assert await sessions.detach(db_session, bot_id=bot.id, session_key="g1", info=info) is info
    await db_session.refresh(row)
    assert row.relay_session_id == detached.relay_session_id
    assert row.lineage == [{"id": str(old), "backend": "claude"}]


async def test_rebound_note_is_void_once_a_turn_opened_on_the_session(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    await db_session.commit()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={info.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None and row.rebound_from is not None
    # 记下了记号当时的活跃时间。
    assert datetime.fromisoformat(row.rebound_from["at"]) == row.last_active_at
    assert sessions.rebound_of(row) is not None

    # 不认识记号的旧版本照常开了一轮（刷新了活跃时间）：这一轮看到的仍是记号之前的状态，
    # 但之后记号作废，不会再从上一个实例搬来更旧的记录。
    opened = await _session(db_session, bot)
    await db_session.commit()
    assert opened.rebound_from is not None
    await db_session.refresh(row)
    assert sessions.rebound_of(row) is None
    assert (await _session(db_session, bot)).rebound_from is None
    assert await sessions.rebound_for(db_session, bot.id, "g1", info.relay_session_id) is None


async def test_rebound_note_without_a_timestamp_still_counts(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    relay = uuid.uuid4()
    row.rebound_from = {"session": str(info.relay_session_id), "relay": str(relay), "dir": "/d"}
    row.last_active_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()
    assert sessions.rebound_of(row) == sessions.Rebound(relay, "/d")
    row.rebound_from = {**row.rebound_from, "at": "not-a-time"}
    await db_session.commit()
    assert sessions.rebound_of(row) is None


async def test_settled_rebound_note_is_sql_null(db_session: AsyncSession) -> None:
    from sqlalchemy import text

    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={info.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    await sessions.settle_rebound(
        db_session, bot_id=bot.id, session_key="g1", relay_session_id=info.relay_session_id
    )
    await db_session.commit()
    # 运维按 `rebound_from IS NOT NULL` 数还没接过来的会话：接过来的不能算进去。
    settled = await db_session.scalar(
        text(
            "SELECT rebound_from IS NULL FROM chat_sessions"
            " WHERE bot_id = :b AND session_key = 'g1'"
        ),
        {"b": bot.id},
    )
    assert settled is True


async def test_settle_rebound_after_a_catch_up_keeps_a_text_fallback(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    a, b = [await _session(db_session, bot, key) for key in ("g1", "g2")]
    row = await db_session.get(ChatSession, (bot.id, "g2"), populate_existing=True)
    assert row is not None
    earlier = uuid.uuid4()
    row.inherited_from = earlier
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={a.relay_session_id, b.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    for key, info in (("g1", a), ("g2", b)):
        await sessions.settle_rebound(
            db_session,
            bot_id=bot.id,
            session_key=key,
            relay_session_id=info.relay_session_id,
            keep_fallback=True,
        )
    await db_session.commit()
    # 续接被清掉的指向自己；本来就有的不动。
    one = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    two = await db_session.get(ChatSession, (bot.id, "g2"), populate_existing=True)
    assert one is not None and one.inherited_from == a.relay_session_id
    assert two is not None and two.inherited_from == earlier


async def test_choosing_the_current_session_keeps_its_pending_note_and_fallback(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    row.inherited_from = info.relay_session_id
    previous = uuid.uuid4()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={info.relay_session_id},
        relay_id=previous,
        directory="/data/old",
    )
    await db_session.commit()

    # 会话列表里选的正是现在这个会话：记号仍有效、续接留着。
    await sessions.switch_to(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        relay_session_id=info.relay_session_id,
        backend="claude",
        speaker_user_id=None,
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None
    assert sessions.rebound_of(row) == sessions.Rebound(previous, "/data/old")
    assert row.inherited_from == info.relay_session_id
    again = await _session(db_session, bot)
    assert again.rebound_from == sessions.Rebound(previous, "/data/old")
    assert again.inherited_from == info.relay_session_id and not again.is_new

    # 选另一个历史会话：和以前一样，续接与记号都不跟过去。
    other = uuid.uuid4()
    await sessions.switch_to(
        db_session,
        bot_id=bot.id,
        session_key="g1",
        relay_session_id=other,
        backend="claude",
        speaker_user_id=None,
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    assert row is not None and row.inherited_from is None and sessions.rebound_of(row) is None


async def test_choosing_the_current_session_while_a_turn_settles_it_does_not_bring_the_note_back(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    import asyncio

    from sqlalchemy import text

    from coreman.core.db.session import make_session_factory

    bot = await _bot(db_session)
    info = await _session(db_session, bot)
    await db_session.commit()
    await sessions.mark_rebound(
        db_session,
        bot.id,
        relay_sessions={info.relay_session_id},
        relay_id=uuid.uuid4(),
        directory="/data/old",
    )
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def someone_waits_on_a_lock() -> None:
        async with factory() as probe:
            while not await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                await probe.rollback()
                await asyncio.sleep(0.01)

    async with factory() as turn, factory() as chooser:
        # 这一轮的（第二次）开流：取会话、去掉记号，还没提交。
        again = await _session(turn, bot)
        assert again.rebound_from is not None
        await sessions.settle_rebound(
            turn,
            bot_id=bot.id,
            session_key="g1",
            relay_session_id=info.relay_session_id,
            keep_fallback=True,
        )
        # 同时本人在会话列表里选了现在这个会话（另一个 worker）。
        pick = asyncio.ensure_future(
            sessions.switch_to(
                chooser,
                bot_id=bot.id,
                session_key="g1",
                relay_session_id=info.relay_session_id,
                backend="claude",
                speaker_user_id=None,
            )
        )
        await asyncio.wait_for(someone_waits_on_a_lock(), 5)
        await turn.commit()
        await asyncio.wait_for(pick, 5)
        await chooser.commit()

    row = await db_session.get(ChatSession, (bot.id, "g1"), populate_existing=True)
    # 已经接过来的会话不能又被记成「还在上一个实例上」：否则下一轮会拿旧文件盖掉新的。
    assert row is not None and sessions.rebound_of(row) is None, row.rebound_from


# ---- 接续摘要：只对「换了底座、还在等首轮文字续接」的那一次作数 ----


async def _handoff_turn(db_session: AsyncSession, bot: Bot, backend: str) -> sessions.SessionInfo:
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend=backend,
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    return info


async def _handoff_row(db_session: AsyncSession, bot: Bot) -> ChatSession:
    row = await db_session.get(ChatSession, (bot.id, "a"), populate_existing=True)
    assert row is not None
    return row


async def test_handoff_summary_is_wanted_only_for_a_text_carry_across_backends(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    # 没换过运行时：不需要摘要。
    assert sessions.handoff_target(await _handoff_row(db_session, bot)) is None
    # 同一种底座、原生会话带过去了：原样续，不需要。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep={first.relay_session_id})
    await db_session.commit()
    assert sessions.handoff_target(await _handoff_row(db_session, bot)) is None
    # 同一种底座、没带过去：文字续接，但不是换底座，照旧带原文。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert row.inherited_from == first.relay_session_id != row.relay_session_id
    assert sessions.handoff_target(row) is None
    # 换到另一种底座：要为被留在身后的那个 relay 会话（沿革最后一项）写摘要。
    behind = row.relay_session_id
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert sessions.handoff_target(row) == behind
    assert not sessions.handoff_tried(row) and sessions.handoff_of(row) is None
    # 沿革里的记法不像样（缺底座、编号不是 UUID）：当作不需要，照旧带原文。
    recorded = list(row.lineage)
    for entry in ({"id": str(behind)}, {"id": "junk", "backend": "claude"}, "junk"):
        row.lineage = [entry]  # type: ignore[list-item]
        assert sessions.handoff_target(row) is None
    row.lineage = recorded
    # 首轮成功之后，同一种底座之间又换了一次、这回原生会话带过去了：沿革里还留着另一种底座的
    # 旧项，但这一次是原样续（续接记着它自己），不需要。
    current = row.relay_session_id
    await sessions.settle_carry(
        db_session, bot_id=bot.id, session_key="a", relay_session_id=current
    )
    await sessions.carry_over(db_session, bot.id, backend="codex", keep={current})
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert row.inherited_from == row.relay_session_id == current
    assert row.lineage[-1]["backend"] == "claude" != row.backend
    assert sessions.handoff_target(row) is None


async def test_handoff_summary_lives_from_the_first_turn_until_it_succeeds(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    sid, behind = row.relay_session_id, first.relay_session_id

    async def note(summary: str | None, **changes: uuid.UUID) -> bool:
        values = {"relay_session_id": sid, "target": behind} | changes
        done = await sessions.note_handoff(
            db_session, bot_id=bot.id, session_key="a", summary=summary, **values
        )
        await db_session.commit()
        return done

    # 会话键已经不指向这个 relay 会话（等摘要的工夫被换新了）：不写。
    assert not await note("写晚了", relay_session_id=uuid.uuid4())
    assert (await _handoff_row(db_session, bot)).handoff_summary_for is None
    # 写成了：首轮带上；首轮没成功，下一轮仍带（不重写）。
    assert await note("摘要一")
    row = await _handoff_row(db_session, bot)
    assert sessions.handoff_tried(row) and sessions.handoff_of(row) == "摘要一"
    second = await _handoff_turn(db_session, bot, "codex")
    assert second.relay_session_id == sid and second.handoff_summary == "摘要一"
    assert (await _handoff_turn(db_session, bot, "codex")).handoff_summary == "摘要一"
    # 首轮成功收尾：和续接记号一起清掉。
    await sessions.settle_carry(db_session, bot_id=bot.id, session_key="a", relay_session_id=sid)
    await db_session.commit()
    assert (await _handoff_turn(db_session, bot, "codex")).handoff_summary is None
    row = await _handoff_row(db_session, bot)
    assert (row.handoff_summary, row.handoff_summary_for) == (None, None)


async def test_first_note_for_a_handoff_wins(db_session: AsyncSession) -> None:
    """同一次续接有两处同时在写（一处写成了、另一处晚一步没写成）：先写上的作数，晚到的「没写成」
    抹不掉已经写好的摘要。"""
    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    values = {
        "bot_id": bot.id,
        "session_key": "a",
        "relay_session_id": row.relay_session_id,
        "target": first.relay_session_id,
    }

    assert await sessions.note_handoff(db_session, summary="摘要一", **values)
    await db_session.commit()
    assert not await sessions.note_handoff(db_session, summary=None, **values)
    await db_session.commit()

    row = await _handoff_row(db_session, bot)
    assert sessions.handoff_of(row) == "摘要一"


async def test_failed_attempt_is_remembered_and_an_older_summary_never_counts(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    middle = row.relay_session_id
    # 没写成（超时、内容不像摘要）：记下试过了，这一次续接不再试，首轮照旧带原文。
    assert await sessions.note_handoff(
        db_session,
        bot_id=bot.id,
        session_key="a",
        relay_session_id=middle,
        target=first.relay_session_id,
        summary=None,
    )
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert sessions.handoff_tried(row) and sessions.handoff_of(row) is None
    assert (await _handoff_turn(db_session, bot, "codex")).handoff_summary is None
    # 首轮还没成功又换了一次底座：上一次的记号（哪怕带着摘要）是为更早那个 relay 会话写的，
    # 对这一次不作数——不用，也不算试过。
    row = await _handoff_row(db_session, bot)
    row.handoff_summary = "上一次的摘要"
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert sessions.handoff_target(row) == middle
    assert not sessions.handoff_tried(row) and sessions.handoff_of(row) is None
    assert (await _handoff_turn(db_session, bot, "claude")).handoff_summary is None


async def test_handoff_summary_dies_with_the_session(db_session: AsyncSession) -> None:
    """会话过期换新、指向历史会话、退回文字续接换新：摘要都作废，库里也不留着。"""
    bot = await _bot(db_session)

    async def carried() -> tuple[ChatSession, uuid.UUID]:
        first = await _handoff_turn(db_session, bot, "claude")
        await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
        await db_session.commit()
        row = await _handoff_row(db_session, bot)
        assert await sessions.note_handoff(
            db_session,
            bot_id=bot.id,
            session_key="a",
            relay_session_id=row.relay_session_id,
            target=first.relay_session_id,
            summary="摘要",
        )
        await db_session.commit()
        return await _handoff_row(db_session, bot), first.relay_session_id

    async def stored() -> tuple[str | None, uuid.UUID | None]:
        row = await _handoff_row(db_session, bot)
        return row.handoff_summary, row.handoff_summary_for

    # 过期换新。
    row, _ = await carried()
    row.last_active_at = datetime.now(UTC) - timedelta(hours=100)
    await db_session.commit()
    renewed = await _handoff_turn(db_session, bot, "codex")
    assert renewed.is_new and renewed.handoff_summary is None
    assert await stored() == (None, None)
    # 指向历史会话。
    await sessions.clear(db_session, bot.id, "a")
    row, _ = await carried()
    await sessions.switch_to(
        db_session,
        bot_id=bot.id,
        session_key="a",
        relay_session_id=uuid.uuid4(),
        backend="codex",
        speaker_user_id=None,
    )
    await db_session.commit()
    assert await stored() == (None, None)
    # 只改绑定之后接不过来、退回文字续接：换了新的 relay 会话，手上那份信息里的摘要也不能再用。
    await sessions.clear(db_session, bot.id, "a")
    row, _ = await carried()
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    assert info.handoff_summary == "摘要"
    detached = await sessions.detach(db_session, bot_id=bot.id, session_key="a", info=info)
    await db_session.commit()
    assert detached.relay_session_id != info.relay_session_id
    assert detached.handoff_summary is None
    assert await stored() == (None, None)


async def test_reusing_the_session_keeps_a_summary_noted_meanwhile(
    db_session: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开轮读到会话之后、写回之前，另一处（后台写完的接续摘要）刚记上摘要：续用这个会话时
    不能拿开轮时读到的旧值把它盖掉。"""
    from coreman.core.db.session import make_session_factory

    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    sid = row.relay_session_id
    factory = make_session_factory(db_engine)
    original = db_session.get

    async def read_then_noted_elsewhere(*args: Any, **kwargs: Any) -> Any:
        found = await original(*args, **kwargs)
        async with factory() as other:
            assert await sessions.note_handoff(
                other,
                bot_id=bot.id,
                session_key="a",
                relay_session_id=sid,
                target=first.relay_session_id,
                summary="刚写好的摘要",
            )
            await other.commit()
        return found

    monkeypatch.setattr(db_session, "get", read_then_noted_elsewhere)
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="a",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    monkeypatch.undo()

    assert info.relay_session_id == sid
    row = await _handoff_row(db_session, bot)
    assert (row.handoff_summary, row.handoff_summary_for) == (
        "刚写好的摘要",
        first.relay_session_id,
    )
    # 下一轮就带上它。
    assert (await _handoff_turn(db_session, bot, "codex")).handoff_summary == "刚写好的摘要"


async def test_no_summary_is_noted_once_the_carry_has_settled(db_session: AsyncSession) -> None:
    """等摘要的工夫首轮已经成功收尾（续接记号清掉了）：晚到的摘要不再写上去，留着也没人用。"""
    bot = await _bot(db_session)
    first = await _handoff_turn(db_session, bot, "claude")
    await sessions.carry_over(db_session, bot.id, backend="codex", keep=set())
    await db_session.commit()
    sid = (await _handoff_row(db_session, bot)).relay_session_id
    await sessions.settle_carry(db_session, bot_id=bot.id, session_key="a", relay_session_id=sid)
    await db_session.commit()

    assert not await sessions.note_handoff(
        db_session,
        bot_id=bot.id,
        session_key="a",
        relay_session_id=sid,
        target=first.relay_session_id,
        summary="写晚了",
    )
    await db_session.commit()
    row = await _handoff_row(db_session, bot)
    assert (row.handoff_summary, row.handoff_summary_for) == (None, None)
