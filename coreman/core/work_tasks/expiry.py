"""发出去等人处理的卡片、表单过期了没人理：告诉执行员工，不让这件事一直停在「等人」。

平台里有时限的几种，各自的扫描只管把它们标成过期：
- 写操作确认卡（业务系统、云服务）、群里以本人身份写飞书的确认卡：约 60 分钟；
- 凭证表单：约 60 分钟；
- 群里读飞书文档的放行卡、飞书授权的等待：30 分钟左右。
这里接着看它们是不是任务里的某一轮发的：是就把卡改成已过期，叫员工一轮，重发还是换办法由它定。

另有自己处理的不在这里：任务里「以你的身份操作飞书文档」的卡（见 feishu_access），云服务的审批
（到期由审批那边续接）；选择卡和要人回答的卡没有时限。
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.chat.dispatch import work_session_key
from coreman.core.cloud_proxy.confirm import KIND as CLOUD_KIND
from coreman.core.db.models import (
    CredentialRequest,
    FeishuAuthWait,
    FeishuDocConsent,
    InteractionState,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.feishu_docs.confirm import KIND as GROUP_WRITE_KIND
from coreman.core.systems_catalog import confirm
from coreman.core.work_tasks import handover, later, one_by_one, progress, waits, wakeups
from coreman.core.work_tasks.service import HELD, add_event, clip, name_of

TRIGGER = "expired"
SESSION_PREFIX = work_session_key("")
# 只看最近过期的：再早的多半早就另有安排，平台停过很久再起来时也不翻旧账。
RECENT = timedelta(days=1)
# 同一件事连着过期这么多次都没人处理：不再叫员工重发，停下来请人处理。
ROUNDS_MAX = 3
BATCH = 50
SYSTEM_KINDS = (confirm.KIND, "systems_batch", CLOUD_KIND)
CLOSED = "没有在时限内处理，已经过期，没有执行。已告诉 AI 员工，还需要的话它会重新发。"


@dataclass(frozen=True)
class Lapsed:
    """过期了没人处理的一张卡或表单。`key` 唯一；`turn_id` 是发它的那一轮。"""

    key: str
    turn_id: int
    what: str
    user_id: str
    state_id: uuid.UUID | None = None
    # 卡没发到他那里（平台拒收）：不是他没处理。
    unsent: bool = False
    # 什么时候过期（作废）的，只用来记账。
    at: datetime | None = None


async def tick(session: AsyncSession, now: datetime, base_url: str = "") -> int:
    """把刚过期的交回各自的任务，返回叫醒了几件。每件一个短事务。"""
    found = await _found(session, now)
    turns = {
        turn_id: (bot_id, key.removeprefix(SESSION_PREFIX))
        for turn_id, bot_id, key in await session.execute(
            select(Task.id, Task.bot_id, Task.session_key).where(
                Task.id.in_({item.turn_id for item in found}),
                Task.session_key.startswith(SESSION_PREFIX, autoescape=True),
            )
        )
    }
    by_code: dict[str, list[Lapsed]] = defaultdict(list)
    for item in found:
        if item.turn_id in turns:
            by_code[turns[item.turn_id][1]].append(item)
    rows = {
        row_id: by_code[code]
        for row_id, code in await session.execute(
            select(WorkTask.id, WorkTask.code).where(WorkTask.code.in_(by_code))
        )
    }
    told = await _told(session, list(rows))
    todo = {
        row_id: [item for item in items if item.key not in told[row_id]]
        for row_id, items in rows.items()
    }
    bots = {turn_id: bot_id for turn_id, (bot_id, _) in turns.items()}

    async def work(row_id: int) -> int:
        row = await one_by_one.lock(session, row_id)
        return await _tell(session, row, todo[row_id], bots, now, base_url) if row else 0

    ids = [row_id for row_id, items in todo.items() if items][:BATCH]
    return await one_by_one.each(session, ids, "expiry", work)


# ---- 哪些过期了 ---------------------


async def _found(session: AsyncSession, now: datetime) -> list[Lapsed]:
    since = now - RECENT
    found: list[Lapsed] = []
    # 只取用得上的几列：个人助理的内容整块封存，不去读它。
    states = await session.execute(
        select(
            InteractionState.id,
            InteractionState.kind,
            InteractionState.scope_key,
            InteractionState.status,
            InteractionState.state["user_id"].astext,
            InteractionState.updated_at,
        ).where(
            InteractionState.kind.in_((*SYSTEM_KINDS, GROUP_WRITE_KIND)),
            InteractionState.updated_at > since,
            or_(
                InteractionState.status == "expired",
                and_(
                    InteractionState.status == "cancelled",
                    InteractionState.state["undelivered"].astext == "true",
                ),
            ),
        )
    )
    for state_id, kind, scope, status, user_id, at in states:
        turn = str(scope).split(":")[0]
        if turn.isdigit():
            what = "以他的身份写飞书的确认卡" if kind == GROUP_WRITE_KIND else "写操作确认卡"
            unsent = status == "cancelled"
            found.append(
                Lapsed(f"{kind}:{state_id}", int(turn), what, user_id or "", state_id, unsent, at)
            )
    forms: tuple[tuple[Any, str, tuple[Any, ...]], ...] = (
        (CredentialRequest, "凭证表单", ()),
        # 同意过的是放行的有效期到了，不是没人点。
        (FeishuDocConsent, "读飞书文档的放行卡", (FeishuDocConsent.decided_at.is_(None),)),
        (FeishuAuthWait, "飞书授权", ()),
    )
    for model, what, still in forms:
        rows = await session.execute(
            select(model.id, model.origin_task_id, model.user_id, model.expires_at).where(
                model.status == "expired",
                model.origin_task_id.is_not(None),
                model.expires_at > since,
                *still,
            )
        )
        found += [
            Lapsed(f"{model.__tablename__}:{row_id}", turn_id, what, str(user_id), at=at)
            for row_id, turn_id, user_id, at in rows
        ]
    return found


async def _told(session: AsyncSession, row_ids: list[int]) -> dict[int, set[str]]:
    told: dict[int, set[str]] = defaultdict(set)
    events = await session.execute(
        select(WorkTaskEvent.work_task_id, WorkTaskEvent.agent_detail["keys"]).where(
            WorkTaskEvent.work_task_id.in_(row_ids), WorkTaskEvent.kind == TRIGGER
        )
    )
    for row_id, keys in events:
        told[row_id] |= set(keys or [])
    return told


# ---- 交回任务 ---------------------


async def _tell(
    session: AsyncSession,
    row: WorkTask,
    items: list[Lapsed],
    bots: dict[int, uuid.UUID],
    now: datetime,
    base_url: str,
) -> int:
    """调用方已锁住 `row`。返回叫醒了没有。"""
    told = await _told(session, [row.id])
    items = [item for item in items if item.key not in told[row.id]]
    current = row.status in ("in_progress", "waiting") and row.assignee_bot_id is not None
    if current and not progress.is_paused(row) and await _busy(session, row):
        return 0  # 有一轮排着、跑着：等它结束再看停在哪
    states = {}
    for item in items:
        if item.state_id is None:
            continue
        state = await session.get(
            InteractionState, item.state_id, with_for_update=True, populate_existing=True
        )
        if state is not None and state.status == ("cancelled" if item.unsent else "expired"):
            states[item.key] = state
    # 他刚点了「重新发起」的又能点了，不算过期；换了员工、已经结束的不用叫。
    items = [item for item in items if item.state_id is None or item.key in states]
    if not items:
        return 0
    before = await _rounds(session, row)
    live = current and any(bots[item.turn_id] == row.assignee_bot_id for item in items)
    if live:
        for item in items:
            await _close_card(session, item, states.get(item.key), now)
    said = "；".join(dict.fromkeys([await _line(session, item) for item in items]))
    add_event(
        session,
        row,
        kind=TRIGGER,
        actor_type="system",
        actor_id=None,
        human_text=clip(said, 200),
        detail={"keys": [item.key for item in items]},
    )
    if row.assignee_bot_id is None and row.assignee_user_id and row.status in HELD:
        # 整件事已经转给人负责：没有员工可叫，告诉他；交回 AI 员工时一起交。暂停着的只留着。
        later.keep(row, f"{TRIGGER}:{items[0].key}", f"{said}。还需要就重新提交、重新请他处理。")
        if not progress.is_paused(row):
            await handover.tell_news(session, row, said, items[0].key, base_url)
        return 0
    if not live:
        return 0
    note = (
        f"{said}。\n还需要就重新提交、重新请他处理；不是非他不可就换别的办法接着做。"
        if not before
        else f"{said}。\n这件事已经有 {before + 1} 次没人处理就过期了：别再原样重发，"
        "换别的办法，或用 report_stuck 写明要谁做什么、为什么非他不可。"
    )
    if not await _waited_on(session, row, items):
        later.keep(row, f"{TRIGGER}:{items[0].key}", note)
        return 0
    if before + 1 < ROUNDS_MAX and await wakeups._restart(
        session,
        row,
        trigger=TRIGGER,
        note=note,
        detail={"keys": [item.key for item in items]},
        happened_at=min((item.at for item in items if item.at is not None), default=None),
    ):
        return 1
    # 叫了几次还是没人处理，或者叫不起来：停下来请人处理，说明留着，下一轮一起交。
    later.keep(row, f"{TRIGGER}:{items[0].key}", note)
    await wakeups._give_up(session, row, said, base_url)
    return 0


async def _busy(session: AsyncSession, row: WorkTask) -> bool:
    kind = (row.waiting_on or {}).get("kind")
    return kind in ("queue", wakeups.RETRY) or await wakeups._turn_open(session, row)


async def _rounds(session: AsyncSession, row: WorkTask) -> int:
    """这件事最近一天内已经有过几次没人处理就过期。"""
    found = await session.scalar(
        select(func.count())
        .select_from(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == TRIGGER,
            WorkTaskEvent.created_at > func.now() - RECENT,
        )
    )
    return int(found or 0)


async def _line(session: AsyncSession, item: Lapsed) -> str:
    user = await session.get(User, uuid.UUID(item.user_id)) if item.user_id else None
    who = name_of(user) if user is not None else "对方"
    if item.unsent:
        return f"发给{who}的{item.what}没能送到他那里，已经作废，没有执行"
    return f"{who}没有在时限内处理{item.what}，已经过期，没有执行"


async def _waited_on(session: AsyncSession, row: WorkTask, items: list[Lapsed]) -> bool:
    """任务是不是正停在等这张卡：是才为它叫一轮，不是的只记下，跟着下一轮一起交。

    暂停着、在等子任务、CI、审批，或手里还有别的卡在等人的，都不打断。
    """
    waiting = row.waiting_on or {}
    if progress.is_paused(row) or waits.card(row):
        return False
    if row.status == "waiting" and waiting.get("kind") != "human":
        return False
    turns = {item.turn_id for item in items}
    last = await session.scalar(
        select(WorkTaskRun.chat_task_id)
        .where(WorkTaskRun.work_task_id == row.id)
        .order_by(WorkTaskRun.id.desc())
        .limit(1)
    )
    # 后来的一轮停下来要别的材料：等的不是这张卡。
    marked = row.status == "waiting" and (waiting.get("write_card") or waiting.get("credential"))
    if last not in turns and not marked:
        return False
    return not await _another_open(session, row)


async def _another_open(session: AsyncSession, row: WorkTask) -> bool:
    """它后来又发了一张、还能点：等那一张。"""
    ran = select(WorkTaskRun.chat_task_id).where(WorkTaskRun.work_task_id == row.id)
    turn_ids = [turn_id for turn_id in await session.scalars(ran) if turn_id is not None]
    form = await session.scalar(
        select(CredentialRequest.id)
        .where(CredentialRequest.origin_task_id.in_(turn_ids), CredentialRequest.status == "open")
        .limit(1)
    )
    card = await session.scalar(
        select(InteractionState.id)
        .where(
            InteractionState.kind.in_((*SYSTEM_KINDS, GROUP_WRITE_KIND)),
            InteractionState.status == "open",
            func.split_part(InteractionState.scope_key, ":", 1).in_([str(i) for i in turn_ids]),
        )
        .limit(1)
    )
    return form is not None or card is not None


# ---- 改卡 ---------------------


async def _close_card(
    session: AsyncSession, item: Lapsed, state: InteractionState | None, now: datetime
) -> None:
    """卡改成已过期、不能再点。凭证表单、飞书授权的由它们自己改过了。"""
    if item.unsent:
        return
    if state is not None and state.kind in SYSTEM_KINDS:
        # 交回员工重新安排了：不再给「重新发起」，免得两边各执行一遍。
        state.state = {**state.state, confirm.HANDED_BACK: True}
        key = str(state.state.get("card_key") or state.id)
        await confirm.expire(session, state, now, dedupe_key=f"{key}:handed_back")
        return
    if state is not None:
        await _grey(session, state.bot_id, f"feishu-group-write:{state.id}")
        return
    model, _, raw = item.key.partition(":")
    if model == FeishuDocConsent.__tablename__:
        consent = await session.get(FeishuDocConsent, uuid.UUID(raw))
        if consent is not None:
            await _grey(session, consent.bot_id, f"feishu-docs:{consent.id}:card")


async def _grey(session: AsyncSession, bot_id: uuid.UUID, sent_as: str) -> None:
    sent: Any = (
        await session.execute(
            select(OutboxItem.payload["_feishu_message_id"].astext, OutboxItem.target).where(
                OutboxItem.bot_id == bot_id,
                OutboxItem.dedupe_key == sent_as,
                OutboxItem.status == "sent",
            )
        )
    ).first()
    if sent is None or not sent[0]:
        return
    await outbox.add(
        session,
        bot_id=bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{sent_as}:expired",
        target={"chat_id": (sent[1] or {}).get("chat_id"), "message_id": sent[0]},
        payload={"card": confirm.notice_card("卡片已过期", CLOSED)},
    )
