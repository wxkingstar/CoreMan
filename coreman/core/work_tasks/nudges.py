"""不靠模型的两种提醒：「等你处理」消息流卡片、任务群每日进展。

- 等你处理：调度员牵头的事在群里的进展卡上问了谁（问题、批准、要不要接、待验收），那个人的消息列表里
  这个群的那张消息流卡片改成「等你处理」，点开定位到进展卡；问了一天还没回，再提醒一次，之后
  每天一次。卡片由飞书网关写（`_pending_feed`）。
- 每日进展：每天北京时间 10 点，调度员牵头、还没结束、过去一天有进展的事，在群里发一张小卡：
  昨天办完了什么、正在做什么、在等谁。没有变化的群不发。

见 docs/superpowers/specs/2026-12-01-dispatcher-drives-to-done-design.md。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import feishu_open
from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    OutboxItem,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import delivery, progress
from coreman.core.work_tasks.cards import task_url
from coreman.core.work_tasks.service import ask_to, clip, name_of, parent_open

DAY = timedelta(days=1)
DAILY_ZONE = ZoneInfo("Asia/Shanghai")
DAILY_HOUR = 10
# 10 点之后这么久内发；调度器每 30 秒一轮，错过（例如正在发布）就等第二天。
DAILY_WINDOW = timedelta(minutes=30)
DAILY_LINES = 5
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
    """给群里等着回答的人发、补「等你处理」卡片。返回这一轮新排了几张。"""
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
        if to is None or row.root_id is None:
            continue
        if row.root_id not in roots:
            roots[row.root_id] = await session.get(WorkTask, row.root_id)
        root = roots[row.root_id]
        if root is None or not progress.group_root(root) or root.dispatcher_bot_id is None:
            continue
        if not await progress.shows_ask(session, row, to):
            continue
        mid = await card_message_id(session, root)
        pid = await feishu_user_id(session, to)
        if not mid or not pid:
            continue
        asked_at = (row.ask or {}).get("created_at")
        try:
            since = datetime.fromisoformat(asked_at) if asked_at else row.created_at
        except ValueError:
            since = row.created_at
        day = int((now - since) / DAY) if now > since else 0
        question = str((row.ask or {}).get("question") or row.title)
        active.add((str(root.chat_id), pid))
        made = await outbox.add(
            session,
            bot_id=root.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"pending-feed:{row.id}:{(row.ask or {}).get('id')}:{day}",
            target={"chat_id": root.chat_id, "user_id": pid},
            payload={
                "_pending_feed": {
                    "user": pid,
                    "message_id": mid,
                    "question": clip(question, 60),
                    "code": root.code,
                    "again": day > 0,
                }
            },
        )
        sent += 1 if made is not None else 0
    sent += await _waiting_tick(session, now, active)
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


async def _waiting_tick(session: AsyncSession, now: datetime, active: set[tuple[str, str]]) -> int:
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
        raw = waiting.get("user_id") or root.principal_user_id
        to = uuid.UUID(str(raw)) if raw else None
        mid = await card_message_id(session, root)
        pid = await feishu_user_id(session, to) if to else None
        if not mid or not pid:
            continue
        active.add((str(root.chat_id), pid))
        text = str(waiting.get("human_text") or "等你处理")
        since = root.updated_at or now
        day = int((now - since) / DAY) if now > since else 0
        mark = hashlib.sha256(text.encode()).hexdigest()[:8]
        made = await outbox.add(
            session,
            bot_id=root.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"pending-feed:{root.id}:wait:{mark}:{day}",
            target={"chat_id": root.chat_id, "user_id": pid},
            payload={
                "_pending_feed": {
                    "user": pid,
                    "message_id": mid,
                    "question": clip(text, 60),
                    "code": root.code,
                    "again": day > 0,
                }
            },
        )
        sent += 1 if made is not None else 0
    return sent


def _daily_slot(now: datetime) -> datetime | None:
    local = now.astimezone(DAILY_ZONE)
    slot = local.replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    return slot if slot <= local < slot + DAILY_WINDOW else None


async def daily_tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    """每天 10 点给有进展的任务群发一张每日进展。返回发了几个群。"""
    slot = _daily_slot(now)
    if slot is None:
        return 0
    since = now - DAY
    roots = list(
        await session.scalars(
            select(WorkTask).where(
                WorkTask.parent_id.is_(None),
                WorkTask.dispatcher_bot_id.is_not(None),
                WorkTask.assignee_bot_id == WorkTask.dispatcher_bot_id,
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.chat_id.is_not(None),
            )
        )
    )
    posted = 0
    for root in roots:
        if not progress.group_root(root):
            continue
        card = await daily_card(session, root, since, base_url)
        if card is None:
            continue
        made = await outbox.add(
            session,
            bot_id=root.dispatcher_bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"daily:{root.id}:{slot.date().isoformat()}",
            target={"chat_id": root.chat_id},
            payload={"card": card},
        )
        posted += 1 if made is not None else 0
    return posted


async def daily_card(
    session: AsyncSession, root: WorkTask, since: datetime, base_url: str
) -> dict[str, Any] | None:
    """过去一天这件事的进展；没有新进展返回 None。"""
    tree = list(
        await session.scalars(
            select(WorkTask)
            .where(or_(WorkTask.id == root.id, WorkTask.root_id == root.id))
            .order_by(WorkTask.id)
        )
    )
    ids = [t.id for t in tree]
    moved = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(ids),
            WorkTaskEvent.created_at >= since,
            WorkTaskEvent.kind.not_in(("patrol", "claimed", "started", "waiting", "plan")),
        )
        .limit(1)
    )
    if moved is None:
        return None
    done = [
        t
        for t in tree
        if t.id != root.id
        and t.status == "done"
        and t.closed_at is not None
        and t.closed_at >= since
        and not progress.is_question(t)
    ]
    doing = [t for t in tree if t.id != root.id and t.status in ("todo", "in_progress", "waiting")]
    asks = await progress.pending_asks(session, root)
    lines: list[str] = []
    if done:
        lines.append("**昨天办完**")
        lines += [f"- {t.title}" for t in done[:DAILY_LINES]]
    working = [t for t in doing if not progress.is_question(t)]
    if working:
        lines.append("**正在做**")
        for t in working[:DAILY_LINES]:
            who = ""
            if t.assignee_bot_id:
                bot = await session.get(Bot, t.assignee_bot_id)
                who = bot.name if bot else ""
            elif t.assignee_user_id:
                user = await session.get(User, t.assignee_user_id)
                who = name_of(user) if user else ""
            lines.append(f"- {t.title}" + (f"（{who}）" if who else ""))
    if asks:
        lines.append("**在等**")
        for q in asks[:DAILY_LINES]:
            to = ask_to(q)
            user = await session.get(User, to) if to else None
            question = clip(str((q.ask or {}).get("question") or q.title), 40)
            lines.append(f"- {name_of(user) if user else '有人'}：{question}")
    stage = delivery.line(root)
    if stage:
        lines.insert(0, stage)
    lines.append(f"[在任务页查看 {root.code}]({task_url(base_url, root.code)})")
    return {
        "schema": "2.0",
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": clip(f"每日进展 · {root.title}", 60)},
        },
        "body": {"elements": [{"tag": "markdown", "content": "\n".join(lines)}]},
    }
