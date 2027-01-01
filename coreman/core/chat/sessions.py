"""chat_sessions：只管 relay_session_id，对话历史由 relay 按 session_id 自持。

所以「清会话」= 删掉这里的映射行，下一轮自然换一个新的 relay 会话；不需要、也无法去 relay
上删历史。超 TTL、/clear 都走这条路。换运行时不清：会话文件带得走的原样续用，带不走的换新
会话并记下原会话（carry_over），首轮由平台补上原会话最近的对话。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Delete, delete, func, null, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import ChatSession


@dataclass(frozen=True)
class Rebound:
    """只改绑定之后，一个 relay 会话的原生记录还留在哪：上一个实例，和它那边的工作目录。"""

    relay_id: uuid.UUID
    directory: str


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
    # 只改绑定之后还没接过来：原生记录还在这个实例上（见 mark_rebound），开轮前要先接过来。
    rebound_from: Rebound | None = None
    # 换到另一种底座后的首轮：开轮前为这个会话写好的接续摘要，代替原会话的对话原文。
    handoff_summary: str | None = None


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
    # 记号在这一轮把活跃时间刷新之前看：刷新之后它就作废了（见 rebound_of）。
    rebound = rebound_of(row) if fresh else None
    # 接续摘要随会话走：续用旧会话时原样留着（作不作数见 handoff_of），换了新会话就清掉。
    kept = row if (fresh and row is not None) else None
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
                # 续用时留着库里此刻的值，不用上面读到的：读完到这里的工夫，后台写完的摘要可能
                # 刚记上（note_handoff 不拿员工的行锁）。
                "handoff_summary": ChatSession.handoff_summary if kept else None,
                "handoff_summary_for": ChatSession.handoff_summary_for if kept else None,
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
        rebound_from=rebound,
        handoff_summary=handoff_of(kept),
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


# 先放到一边的会话存在哪个会话键下：换运行时、到期清理都照常管它。
ASIDE = ":aside"


async def set_aside(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, info: SessionInfo
) -> None:
    """换新会话之前，把上一个人用的会话（`info` 是刚取到的）放到一边，等他回来接着用
    （见 `take_back`）。还没续上、记录还在别处的不留。"""
    await clear(session, bot_id, session_key + ASIDE)
    if info.inherited_from or info.forked_from or info.rebound_from:
        return
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    if row is None:
        return
    session.add(
        ChatSession(
            bot_id=bot_id,
            session_key=session_key + ASIDE,
            relay_session_id=row.relay_session_id,
            backend=row.backend,
            last_speaker_user_id=info.previous_speaker_user_id,
            last_active_at=row.last_active_at,
        )
    )
    await session.flush()


async def take_back(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    backend: str,
    ttl_hours: int,
    speaker_user_id: uuid.UUID | None,
) -> SessionInfo | None:
    """接回放到一边的会话；没有、过期了或换运行时没带过去的返回 None。"""
    row = await session.get(ChatSession, (bot_id, session_key + ASIDE), populate_existing=True)
    if row is None:
        return None
    sid, before = row.relay_session_id, row.last_speaker_user_id
    usable = (
        row.backend == backend
        and row.last_active_at >= datetime.now(UTC) - timedelta(hours=ttl_hours)
        and row.inherited_from is None
        and rebound_of(row) is None
    )
    await clear(session, bot_id, session_key + ASIDE)
    if not usable:
        return None
    await switch_to(
        session,
        bot_id=bot_id,
        session_key=session_key,
        relay_session_id=sid,
        backend=backend,
        speaker_user_id=speaker_user_id,
    )
    changed = None not in (before, speaker_user_id) and before != speaker_user_id
    return SessionInfo(sid, False, changed, before if changed else None)


async def settle_carry(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> None:
    """换运行时后的首轮成功了：上下文已进了新会话，之后不再附续接（接续摘要一并清掉）。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(inherited_from=None, handoff_summary=None, handoff_summary_for=None)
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

    选的正是会话键现在这个会话、它又还没从上一个实例接过来（`rebound_of`）：续接照旧留着，
    记号里的活跃时间跟着刷新，记号仍然有效——它在下一轮开轮前照样接过来。
    """
    # 带锁读：同一时刻一轮可能正在开流、去掉这个记号；按它提交之后的值判断，不拿旧快照写回。
    row = await session.get(
        ChatSession, (bot_id, session_key), populate_existing=True, with_for_update=True
    )
    pending = (
        row is not None
        and row.relay_session_id == relay_session_id
        and row.backend == backend
        and rebound_of(row) is not None
    )
    now: Any = func.now()
    kept: dict[str, Any] = {}
    if pending and row is not None:
        now = datetime.now(UTC)
        kept = {
            "inherited_from": row.inherited_from,
            "rebound_from": {**(row.rebound_from or {}), "at": now.isoformat()},
        }
    stmt = insert(ChatSession).values(
        bot_id=bot_id,
        session_key=session_key,
        relay_session_id=relay_session_id,
        backend=backend,
        last_speaker_user_id=speaker_user_id,
        last_active_at=now,
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[ChatSession.bot_id, ChatSession.session_key],
            set_={
                "relay_session_id": relay_session_id,
                "backend": backend,
                "last_speaker_user_id": speaker_user_id,
                "last_active_at": now,
                "inherited_from": None,
                "forked_from": None,
                # 指向历史会话或换新时沿革作废。
                "lineage": [],
                # 「已改用〈模型〉接着处理」说的是原来那个会话：换了会话就不说了。
                "switch_notice": None,
                # 接续摘要是给换底座后的首轮用的：指向别的会话就用不上了。
                "handoff_summary": None,
                "handoff_summary_for": None,
                **kept,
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


def rebound_of(row: ChatSession | None) -> Rebound | None:
    """这一行会话「原生记录还在上一个实例上」的记号。没有记、记的不是它现在这个 relay 会话
    （会话换新之后旧记号自然对不上）、或记得不像样，都返回 None。

    记号只在记下之后这个会话还没开过轮时有效：记的时候存了当时的活跃时间（`at`），开轮会刷新
    它（`get_or_create` 等）。之后有一轮没经过接手就开了（比如还不认识这个记号的旧版本处理了
    它），现在的实例上已经有了更新的原生记录，再从上一个实例搬过来会盖掉它，所以作废。收尾
    不刷新活跃时间：改绑时正在跑的那一轮跑完不影响它。没有 `at` 的记号照旧算数。
    """
    note = row.rebound_from if row is not None else None
    if row is None or not isinstance(note, dict):
        return None
    if note.get("session") != str(row.relay_session_id):
        return None
    if "at" in note:
        try:
            if datetime.fromisoformat(str(note["at"])) != row.last_active_at:
                return None
        except ValueError:
            return None
    try:
        return Rebound(uuid.UUID(str(note["relay"])), str(note["dir"]))
    except (KeyError, ValueError):
        return None


async def rebound_for(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, relay_session_id: uuid.UUID
) -> Rebound | None:
    """同 `rebound_of`，按会话键现查一次：给不经 `get_or_create`、自己指定 relay 会话的入口用。
    会话键现在指的不是这个 relay 会话时返回 None。"""
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    if row is None or row.relay_session_id != relay_session_id:
        return None
    return rebound_of(row)


async def mark_rebound(
    session: AsyncSession,
    bot_id: uuid.UUID,
    *,
    relay_sessions: set[uuid.UUID],
    relay_id: uuid.UUID,
    directory: str,
) -> None:
    """只改绑定之后：这些 relay 会话的原生记录还在 `relay_id` 那个实例上（它那边的工作目录是
    `directory`），各自在新实例上的第一轮开轮前再接过来。

    已经记着更早一个实例的不改：连着改绑两次、中间没聊过的会话，原生记录仍在最初那个实例上。
    """
    # 按库里此刻的值读：记号里存的活跃时间必须是这一行真正的值（见 rebound_of）。先把调用方
    # 改过还没写下去的（carry_over）写下去，重读时才不会丢。
    await session.flush()
    rows = await session.scalars(
        select(ChatSession)
        .where(ChatSession.bot_id == bot_id)
        .execution_options(populate_existing=True)
    )
    for row in rows:
        if row.relay_session_id in relay_sessions and rebound_of(row) is None:
            row.rebound_from = {
                "session": str(row.relay_session_id),
                "relay": str(relay_id),
                "dir": directory,
                "at": row.last_active_at.isoformat(),
            }
    await session.flush()


async def settle_rebound(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    relay_session_id: uuid.UUID,
    keep_fallback: bool = False,
) -> None:
    """这个 relay 会话的原生记录已经在员工现在的实例上了：去掉「还在上一个实例上」的记号（写成
    SQL 的 NULL，`rebound_from IS NOT NULL` 数得出还没接过来的）。

    `keep_fallback`：刚从上一个实例接过来。续接已经被清掉的（改绑时手上那一轮正是上一次切换
    后的首轮，它收尾时清了）重新指向自己：目标上原生续不上时仍有原对话可用。
    """
    values: dict[str, Any] = {"rebound_from": null()}
    if keep_fallback:
        values["inherited_from"] = func.coalesce(
            ChatSession.inherited_from, ChatSession.relay_session_id
        )
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(**values)
    )


async def detach(
    session: AsyncSession, *, bot_id: uuid.UUID, session_key: str, info: SessionInfo
) -> SessionInfo:
    """这个会话键离开 `info` 里的 relay 会话、换一个新的：原会话记进沿革，首轮带上原对话。
    与 `carry_over` 对带不过去的会话做的一样，只动这一个会话键。

    只改绑定之后原生记录接不过来时用（上一个实例连不上、它的后台任务还在写这个会话）：现在的
    实例不能续同一个会话，退回文字续接。会话键已经不指向 `info` 里那个会话时什么都不做。
    """
    row = await session.get(ChatSession, (bot_id, session_key), populate_existing=True)
    if row is None or row.relay_session_id != info.relay_session_id:
        return info
    row.inherited_from = row.inherited_from or row.relay_session_id
    entry = {"id": str(row.relay_session_id), "backend": row.backend}
    earlier = [item for item in (row.lineage or []) if item.get("id") != entry["id"]]
    row.lineage = [*earlier, entry][-LINEAGE_MAX:]
    row.relay_session_id = uuid.uuid4()
    # 接续摘要是为上一次换底座写的：这里又换了一个新会话（底座没变），不再用它。
    row.handoff_summary, row.handoff_summary_for = None, None
    await session.flush()
    return replace(
        info,
        relay_session_id=row.relay_session_id,
        inherited_from=row.inherited_from,
        lineage=tuple(uuid.UUID(item["id"]) for item in row.lineage),
        state_mirrored=False,
        rebound_from=None,
        handoff_summary=None,
    )


def handoff_target(row: ChatSession | None) -> uuid.UUID | None:
    """这一行会话换到了另一种底座、还在等首轮的文字续接：返回被留在身后的那个 relay 会话
    （沿革最后一项），接续摘要就是为它写的。其余情况返回 None：没换过、原生会话带过来了
    （`inherited_from == relay_session_id`）、同一种底座之间没带过来（照旧带原文）、沿革记得
    不像样。

    摘要和「试过了」的记号都按这个值认：之后再换一次底座，沿革多出一项，为上一次写的自然对不上，
    不用谁来清（包括不认识这两列的旧版本做的切换）。
    """
    if row is None or row.inherited_from is None or row.inherited_from == row.relay_session_id:
        return None
    lineage: list[Any] = list(row.lineage or [])
    last = lineage[-1] if lineage else None
    if not isinstance(last, dict) or last.get("backend") in (None, row.backend):
        return None
    try:
        return uuid.UUID(str(last.get("id")))
    except ValueError:
        return None


def handoff_tried(row: ChatSession | None) -> bool:
    """这一次续接已经试过写摘要了（写成没写成都算）：不再试。"""
    target = handoff_target(row)
    return row is not None and target is not None and row.handoff_summary_for == target


def handoff_of(row: ChatSession | None) -> str | None:
    """这一行会话此刻该带给首轮的接续摘要；没有、或不是为这一次续接写的，返回 None。"""
    if row is None or not handoff_tried(row):
        return None
    return row.handoff_summary or None


async def note_handoff(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    relay_session_id: uuid.UUID,
    target: uuid.UUID,
    summary: str | None,
) -> bool:
    """记下为这个会话写好的接续摘要；`summary` 为 None 表示试过、没写成。`target` 是它为哪个
    relay 会话写的（`handoff_target`）。以下情况不写，返回 False：会话键已经不指向
    `relay_session_id`（等摘要的工夫被换新、又换了一次运行时）；这一次续接已经不在等了（首轮已经
    成功收尾，`handoff_target` 不再是 `target`），写了也没人用；这一次续接已经记过（先写上的作数）。

    锁住这一行再比对：判断和写入之间不会被别处改掉。调用方提交时放锁，期间不能等别的。"""
    row = await session.get(
        ChatSession, (bot_id, session_key), populate_existing=True, with_for_update=True
    )
    if (
        row is None
        or row.relay_session_id != relay_session_id
        or handoff_target(row) != target
        # 先写上的作数：同一次续接晚到的一次（尤其是没写成的）抹不掉已经写好的摘要。
        or row.handoff_summary_for == target
    ):
        return False
    row.handoff_summary, row.handoff_summary_for = summary, target
    await session.flush()
    return True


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
