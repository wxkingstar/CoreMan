"""chat_sessions：只管 relay_session_id，对话历史由 relay 按 session_id 自持。

所以「清会话」= 删掉这里的映射行，下一轮自然换一个新的 relay 会话；不需要、也无法去 relay
上删历史。超 TTL、/clear 都走这条路。换运行时不清：会话文件带得走的原样续用，带不走的换新
会话并记下原会话（carry_over），首轮由平台补上原会话最近的对话。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Delete, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import ChatSession


@dataclass(frozen=True)
class SessionInfo:
    """本轮用哪个 relay 会话，以及要不要在本轮块里加换人提醒。"""

    relay_session_id: uuid.UUID
    is_new: bool
    speaker_changed: bool
    # 换了人时，上一轮的发言者：本轮块的换人提醒要点名前后两个人。
    previous_speaker_user_id: uuid.UUID | None = None
    # 换运行时后的首轮：要续上的原 relay 会话（本轮块带上它最近的对话）。
    inherited_from: uuid.UUID | None = None
    # 飞书话题选了继承群主会话后的首轮：从这个 relay 会话分叉。
    forked_from: uuid.UUID | None = None
    # 这个会话键从上次换新以来用过的 relay 会话（旧 → 新）：续接文本按它取全。
    lineage: tuple[uuid.UUID, ...] = ()
    # 自动切换换了模型、还没告诉过使用者：这一轮成功时在回复末尾说一句（值是模型名）。
    switch_notice: str | None = None
    # 这个 relay 会话的上一轮由节点确认做了状态镜像（见 note_state_mirror）。
    state_mirrored: bool = False


# 沿革最多记这么多项：再往前的对话早已超出续接文本的长度上限。
LINEAGE_MAX = 10


async def get_or_create(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    backend: str,
    ttl_hours: int,
    speaker_user_id: uuid.UUID | None,
) -> SessionInfo:
    """取（或新建）本轮的 relay 会话，并顺手把活跃时间与发言者刷成本轮的值。

    无记录 / 超 TTL / backend 变了（claude ↔ codex）都算「新会话」：旧的 relay 会话 id 在
    新后端上根本不存在，必须换一个。upsert 立即落库（同调用方事务），这样即便本轮对话后面
    炸了，下一轮也不会拿到一个 relay 侧从没建过的会话 id。
    """
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    now = datetime.now(UTC)
    fresh = (
        row is not None
        and row.backend == backend
        and row.last_active_at >= now - timedelta(hours=ttl_hours)
    )
    # 只有「续用旧会话 + 两边都认得出人」才算换人：匿名 → 具名不是换人，是刚认出来。
    speaker_changed = bool(
        fresh
        and row is not None
        and row.last_speaker_user_id is not None
        and speaker_user_id is not None
        and row.last_speaker_user_id != speaker_user_id
    )
    previous = row.last_speaker_user_id if speaker_changed and row is not None else None
    sid = row.relay_session_id if (fresh and row is not None) else uuid.uuid4()
    inherited = row.inherited_from if (fresh and row is not None) else None
    forked = row.forked_from if (fresh and row is not None) else None
    # 换了新会话（过期、换底座）就不再有沿革。
    lineage = list(row.lineage or []) if (fresh and row is not None) else []
    # 换了新会话也就没有「接着处理」可言：不再提醒换过模型。
    notice = row.switch_notice if (fresh and row is not None) else None
    stmt = insert(ChatSession).values(
        bot_id=bot_id,
        session_key=session_key,
        relay_session_id=sid,
        backend=backend,
        last_speaker_user_id=speaker_user_id,
        last_active_at=func.now(),
        lineage=lineage,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ChatSession.bot_id, ChatSession.session_key],
            set_={
                "relay_session_id": sid,
                "backend": backend,
                "last_speaker_user_id": speaker_user_id,
                "last_active_at": func.now(),
                # 续接留到这一轮成功收尾（settle_carry）才清：首轮失败的话下一轮仍要带上。
                # 换了新会话的（超 TTL、换后端）不再续接。
                "inherited_from": inherited,
                # 分叉同理：首轮成功收尾（settle_fork）才清。
                "forked_from": forked,
                "lineage": lineage,
                "switch_notice": notice,
            },
        )
    )
    return SessionInfo(
        sid,
        not fresh,
        speaker_changed,
        previous,
        inherited,
        forked,
        tuple(uuid.UUID(item["id"]) for item in lineage),
        notice,
        state_mirrored=bool(fresh and row is not None and row.mirrored_session_id == sid),
    )


async def renew(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    backend: str,
    speaker_user_id: uuid.UUID | None,
) -> SessionInfo:
    """这个会话键换一个新的 relay 会话（旧会话续不上时用），不带续接。"""
    sid = uuid.uuid4()
    await switch_to(
        session,
        bot_id=bot_id,
        session_key=session_key,
        relay_session_id=sid,
        backend=backend,
        speaker_user_id=speaker_user_id,
    )
    return SessionInfo(sid, True, False)


async def settle_carry(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> None:
    """换运行时后的首轮成功了：上下文已进了新会话，之后不再附续接。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(inherited_from=None)
    )


async def mark_switch_notice(session: AsyncSession, bot_id: uuid.UUID, model: str) -> None:
    """自动切换换了这位员工的模型：它的每个会话下一条成功的回复末尾各说一次换成了哪个模型。"""
    await session.execute(
        update(ChatSession).where(ChatSession.bot_id == bot_id).values(switch_notice=model)
    )


async def take_switch_notice(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str
) -> str | None:
    """取走这个会话待说的「换成了哪个模型」并清空；没有待说的返回 None。并发的两轮只有一轮取到。"""
    row = await session.scalar(
        select(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.switch_notice.is_not(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return None
    model, row.switch_notice = row.switch_notice, None
    await session.flush()
    return model


async def settle_fork(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> None:
    """话题分叉后的首轮成功了：新会话已有群主会话的上下文，之后照常续聊。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(forked_from=None)
    )


async def note_state_mirror(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    relay_session_id: uuid.UUID,
    mirrored: bool,
) -> None:
    """记下这个 relay 会话的最近一轮有没有被节点确认做状态镜像。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(mirrored_session_id=relay_session_id if mirrored else None)
    )


async def switch_to(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    relay_session_id: uuid.UUID,
    backend: str,
    speaker_user_id: uuid.UUID | None,
) -> None:
    """把这个会话键指向一个历史 relay 会话（sessions 命令的序号切换）。

    同时刷 `last_active_at`：刚切过去的会话要是还挂着几天前的活跃时间，下一条消息就会被
    TTL 判成过期，用户刚切完又被弹回一个新会话。
    """
    stmt = insert(ChatSession).values(
        bot_id=bot_id,
        session_key=session_key,
        relay_session_id=relay_session_id,
        backend=backend,
        last_speaker_user_id=speaker_user_id,
        last_active_at=func.now(),
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ChatSession.bot_id, ChatSession.session_key],
            set_={
                "relay_session_id": relay_session_id,
                "backend": backend,
                "last_speaker_user_id": speaker_user_id,
                "last_active_at": func.now(),
                "inherited_from": None,
                "forked_from": None,
                # 指向历史会话或换新时沿革作废。
                "lineage": [],
                # 「已改用〈模型〉接着处理」说的是原来那个会话：换了会话就不说了。
                "switch_notice": None,
            },
        )
    )


async def _deleted(session: AsyncSession, stmt: Delete) -> int:
    """跑一条 DELETE，返回删掉几行。

    `AsyncSession.execute` 的静态返回类型是 `Result`，只有 DML 实际拿到的 `CursorResult`
    才有 `rowcount`——这里把这处收窄集中掉，别让每个调用点各写一遍 cast。
    """
    res = cast(CursorResult[Any], await session.execute(stmt))
    return int(res.rowcount or 0)


async def clear(session: AsyncSession, bot_id: uuid.UUID, session_key: str) -> bool:
    """清掉一个会话（/clear 命令）。返回「本来有没有」，好给用户区分提示。"""
    stmt = delete(ChatSession).where(
        ChatSession.bot_id == bot_id, ChatSession.session_key == session_key
    )
    return bool(await _deleted(session, stmt))


async def clear_bot(session: AsyncSession, bot_id: uuid.UUID) -> int:
    """清掉这个机器人的所有会话（换机 / 换模型 / 换工作目录），返回清掉几个。"""
    return await _deleted(session, delete(ChatSession).where(ChatSession.bot_id == bot_id))


async def carry_over(
    session: AsyncSession, bot_id: uuid.UUID, *, backend: str, keep: set[uuid.UUID]
) -> None:
    """换运行时后保留每个会话键。

    keep 里的会话文件已在新运行时上，原样续用；其余换一个新的 relay 会话，记下原会话以便首轮
    补上下文。连换两次还没聊过的，记的仍是最初那条（中间那条没有任何对话）。

    原样续用的也记下自己（inherited_from == relay_session_id）：首轮把续接文本交给驱动备用，
    目标上实际续不上（--resume 找不到会话）时驱动才用它，不至于悄悄从空会话开始。

    带不过去的原会话记进沿革（lineage），下次再换时续接文本仍能取到。
    """
    for row in await list_for_bot(session, bot_id):
        row.inherited_from = row.inherited_from or row.relay_session_id
        if row.relay_session_id in keep and row.backend == backend:
            continue
        # 带不过去的换新会话，原来那条记进沿革：下次再换时续接文本还能取到它。
        entry = {"id": str(row.relay_session_id), "backend": row.backend}
        earlier = [item for item in (row.lineage or []) if item.get("id") != entry["id"]]
        row.lineage = [*earlier, entry][-LINEAGE_MAX:]
        row.relay_session_id = uuid.uuid4()
        row.backend = backend


async def list_for_bot(session: AsyncSession, bot_id: uuid.UUID) -> list[ChatSession]:
    return list(
        (await session.execute(select(ChatSession).where(ChatSession.bot_id == bot_id))).scalars()
    )


async def day_of(session: AsyncSession, *, bot_id: uuid.UUID, session_key: str) -> date | None:
    """这个会话键当前的 relay 会话是哪一天开始的（所有者时区）；没记过返回 None。"""
    found: date | None = await session.scalar(
        select(ChatSession.local_day).where(
            ChatSession.bot_id == bot_id, ChatSession.session_key == session_key
        )
    )
    return found


async def stamp_day(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, day: date
) -> None:
    """记下这个会话键当前的 relay 会话从 `day` 开始（个人助理的主会话每天换新用）。"""
    await session.execute(
        update(ChatSession)
        .where(ChatSession.bot_id == bot_id, ChatSession.session_key == session_key)
        .values(local_day=day)
    )
