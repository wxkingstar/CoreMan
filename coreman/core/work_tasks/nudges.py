"""不靠模型的即时提醒：「等你处理」消息流卡片。

调度员牵头的事在群里的进展卡上问了谁（问题、批准、要他做的事、待验收），那个人的消息列表里
这个群的那张消息流卡片改成「等你处理」，点开定位到进展卡。一个问题只提醒一次，之后还没回的
进每天 10 点的汇总卡（见 `waiting_digest`）；暂停的事不提醒。卡片由飞书网关写（`_pending_feed`）。

见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import feishu_open
from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    OutboxItem,
    WorkTask,
)
from coreman.core.work_tasks import progress
from coreman.core.work_tasks.service import ask_to, clip, parent_open, question_of, rings

# 回头看多久以内发出的「等你处理」「待确认」卡片。
CLEAR_LOOKBACK = timedelta(days=7)
CONFIRM_FEED_TTL = timedelta(hours=24)


async def card_message_id(session: AsyncSession, root: WorkTask) -> str | None:
    """群里最新那张进展卡的消息 ID（还没发出去时没有）。"""
    items = await session.scalars(
        select(OutboxItem)
        .where(
            OutboxItem.kind == "send",
            or_(
                OutboxItem.dedupe_key == progress._key(root),
                OutboxItem.dedupe_key.like(f"{progress._key(root)}:post:%"),
            ),
        )
        .order_by(OutboxItem.id.desc())
        .limit(1)
    )
    item = items.first()
    mid = (item.payload or {}).get("_feishu_message_id") if item is not None else None
    return str(mid) if mid else None


async def pending_tick(session: AsyncSession, now: datetime) -> int:
    """给群里等着回答的人发「等你处理」卡片。返回这一轮新排了几张。"""
    asks = list(
        await session.scalars(
            select(WorkTask).where(
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.root_id.is_not(None),
                WorkTask.ask["to_user_id"].astext.is_not(None),
                parent_open(),
            )
        )
    )
    sent = 0
    active: set[tuple[str, str]] = set()
    roots: dict[int, WorkTask | None] = {}
    for row in asks:
        to = ask_to(row)
        if to is None or row.root_id is None or not rings(row.ask):
            continue  # 他说了自己做的，不再提醒他看卡
        if row.root_id not in roots:
            roots[row.root_id] = await session.get(WorkTask, row.root_id)
        root = roots[row.root_id]
        if root is None or not progress.group_root(root) or root.dispatcher_bot_id is None:
            continue
        if progress.is_paused(root):
            continue
        if not await progress.shows_ask(session, row, to):
            continue
        mid = await card_message_id(session, root)
        pid = await feishu_user_id(session, to)
        if not mid or not pid:
            continue
        question = question_of(row.ask or {}) or row.title
        active.add((str(root.chat_id), pid))
        made = await outbox.add(
            session,
            bot_id=root.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"pending-feed:{row.id}:{(row.ask or {}).get('id')}:0",
            target={"chat_id": root.chat_id, "user_id": pid},
            payload={
                "_pending_feed": {
                    "user": pid,
                    "message_id": mid,
                    "question": clip(question, 60),
                    "code": root.code,
                }
            },
        )
        sent += 1 if made is not None else 0
    sent += await _waiting_tick(session, active)
    await _clear_answered(session, now, active)
    await _expire_confirm_feeds(session, now)
    return sent


async def _clear_answered(
    session: AsyncSession, now: datetime, active: set[tuple[str, str]]
) -> None:
    """「等你处理」发出去以后，这个群里已经没有在等他的事了（答过、事情结束）：删掉那张卡片。"""
    items = await session.scalars(
        select(OutboxItem).where(
            OutboxItem.kind == "send",
            OutboxItem.status == "sent",
            OutboxItem.dedupe_key.like("pending-feed:%"),
            OutboxItem.created_at >= now - CLEAR_LOOKBACK,
        )
    )
    for item in items:
        chat = str((item.target or {}).get("chat_id") or "")
        user = str((item.target or {}).get("user_id") or "")
        if not chat or not user or (chat, user) in active:
            continue
        await outbox.add(
            session,
            bot_id=item.bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"pending-feed-clear:{item.id}",
            target={"user_id": user},
            payload={"_feed_delete": {"biz": feishu_open.chat_biz(chat), "user": user}},
        )


async def _expire_confirm_feeds(session: AsyncSession, now: datetime) -> None:
    """「待确认」卡片 24 小时没处理（确认卡多半被新的一张替掉了）：删掉，不一直挂在消息列表里。"""
    items = await session.scalars(
        select(OutboxItem).where(
            OutboxItem.kind == "send",
            OutboxItem.status == "sent",
            OutboxItem.payload.has_key("_feed"),
            OutboxItem.created_at < now - CONFIRM_FEED_TTL,
            OutboxItem.created_at >= now - CLEAR_LOOKBACK,
        )
    )
    for item in items:
        marker = (item.payload or {}).get("_feed")
        item.payload = {k: v for k, v in (item.payload or {}).items() if k != "_feed"}
        if not isinstance(marker, dict) or not marker.get("biz") or not marker.get("user"):
            continue
        await outbox.add(
            session,
            bot_id=item.bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"confirm-feed-ttl:{item.id}",
            target={"user_id": str(marker["user"])},
            payload={"_feed_delete": {"biz": str(marker["biz"]), "user": str(marker["user"])}},
        )


async def _waiting_tick(session: AsyncSession, active: set[tuple[str, str]]) -> int:
    """群里的事停在等某人（补充、确认、卡住要他处理）：他的消息流里同样出「等你处理」。"""
    roots = await session.scalars(
        select(WorkTask).where(
            WorkTask.parent_id.is_(None),
            WorkTask.status == "waiting",
            WorkTask.waiting_on["kind"].astext == "human",
            WorkTask.dispatcher_bot_id.is_not(None),
        )
    )
    sent = 0
    for root in roots:
        # 卡住了要人处理、指定处理人：已经作为问题画在卡上，由上面按问题提醒。
        if root.ask or not progress.group_root(root) or root.dispatcher_bot_id is None:
            continue
        waiting = root.waiting_on or {}
        if waiting.get("write_card"):
            # 要点的是写操作的确认卡，它自己有提醒；「等你处理」点进去是没有按钮的进展卡。
            continue
        raw = waiting.get("user_id") or root.principal_user_id
        to = uuid.UUID(str(raw)) if raw else None
        mid = await card_message_id(session, root)
        pid = await feishu_user_id(session, to) if to else None
        if not mid or not pid:
            continue
        active.add((str(root.chat_id), pid))
        text = str(waiting.get("human_text") or "等你处理")
        mark = hashlib.sha256(text.encode()).hexdigest()[:8]
        made = await outbox.add(
            session,
            bot_id=root.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"pending-feed:{root.id}:wait:{mark}:0",
            target={"chat_id": root.chat_id, "user_id": pid},
            payload={
                "_pending_feed": {
                    "user": pid,
                    "message_id": mid,
                    "question": clip(text, 60),
                    "code": root.code,
                }
            },
        )
        sent += 1 if made is not None else 0
    return sent
