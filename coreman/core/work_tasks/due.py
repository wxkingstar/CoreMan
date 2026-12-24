"""截止提醒：快到期（24 小时内）提醒一次，超期再提醒一次；卡片上可以直接延期。

快到期只在人能做点什么时提醒：执行人是同事，或者事情停在人身上（等人回答、处理、验收、
叫开工）。AI 员工自己在做的、建好时离截止就不到一天的，只在超期时提醒。卡片写明为什么找他、
现在在谁手上、该怎么办，时间按看卡人的时区显示。

提醒发给手上拿着这件事的人：执行人是同事就发给他，是 AI 员工就发给代表人（AI 员工不看卡片）。
镜像的账本记录不提醒（在原处处理）。

另有一种提醒：AI 员工问人的问题、请人批准的事发在群里（见 `cards`）之后一直没人答，过了
`ASK_REMIND_AFTER` 在那张卡下面 @ 被问的人说一次「还在等你定」。只提醒一次；事情停在等人
回答上，群里的人不该靠别人去催。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, and_, case, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import clock, escape_markdown
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.logging import get_logger
from coreman.core.work_tasks import aftercare, cards, reach, view
from coreman.core.work_tasks.service import (
    ACCEPT,
    add_event,
    ask_to,
    clip,
    current_line,
    finish,
    name_of,
    parent_open,
)

log = get_logger(__name__)

SOON = timedelta(hours=24)
# 群里的提问卡发出后多久没人答就提醒一次；太久以前的不再补提醒。
ASK_REMIND_AFTER = timedelta(minutes=10)
ASK_REMIND_WINDOW = timedelta(hours=24)
BATCH = 100
EVENT_KEY = "work_task_due"
POSTPONE_DAYS = (1, 3)


def holder(row: WorkTask) -> uuid.UUID | None:
    return row.assignee_user_id or row.principal_user_id or row.requester_user_id


def waiting_person(row: WorkTask) -> uuid.UUID | None:
    """事情停在谁身上：等他回答、处理、验收。没停在人身上是 None。"""
    if (row.ask or {}).get("id") and ask_to(row):
        return ask_to(row)
    waiting = row.waiting_on or {}
    if row.status == "waiting" and waiting.get("kind") == "human" and waiting.get("user_id"):
        return uuid.UUID(str(waiting["user_id"]))
    if row.status == "review":
        return row.reviewer_user_id or row.requester_user_id or row.principal_user_id
    return None


def _unstarted(row: WorkTask) -> bool:
    """派给 AI 员工、要人叫开工、还没叫。"""
    return (
        row.assignee_bot_id is not None
        and row.start_mode == "manual"
        and row.claimed_at is None
        and row.status == "todo"
    )


def needs_person(row: WorkTask) -> bool:
    """快到期时人能做点什么：执行人是同事，或者事情停在人身上。"""
    stuck = row.status == "waiting" and (row.waiting_on or {}).get("kind") == "human"
    unassigned = row.assignee_user_id is None and row.assignee_bot_id is None
    return (
        row.assignee_user_id is not None
        or unassigned
        or stuck
        or waiting_person(row) is not None
        or _unstarted(row)
    )


def _span(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 1)
    if minutes < 60:
        return f"{minutes} 分钟"
    if minutes < 48 * 60:
        return f"{minutes // 60} 小时"
    return f"{minutes // (24 * 60)} 天"


def _why(row: WorkTask, to: uuid.UUID, bot: str) -> str:
    if to == row.assignee_user_id:
        return "这件事由你来做"
    role = "代表人" if to == row.principal_user_id else "发起人"
    return f"你是这件事的{role}" + (f"，{bot}在做" if bot else "")


def _advice(row: WorkTask, to: uuid.UUID, names: dict[str, str], bot: str) -> tuple[str, bool]:
    """该怎么办，和这件事是不是在等他本人动手（决定主按钮叫「去处理」还是「看进展」）。"""
    person = waiting_person(row)
    if row.status == "review" and person == to:
        return "等你验收：去任务页看交付结果，通过或退回", True
    if person == to and (row.ask or {}).get("kind") == ACCEPT:
        if (row.ask or {}).get("proposal"):
            return "等你批准：在卡片或任务页上选一项，同意后 AI 员工去做；确实来不及再延期", True
        return "做完在卡片或任务页上点「已完成」；做不完就延期，让大家知道新的时间", True
    if person == to:
        return "这件事在等你：先去任务页处理，处理好它会接着做；确实来不及再延期", True
    if person is not None:
        return f"在等{names.get(str(person), '别人')}处理，可以催一下；来不及就延期", False
    if row.status == "waiting" and (row.waiting_on or {}).get("kind") == "human":
        return "卡住了，没指定谁来处理：去任务页看看找谁；来不及就延期", True
    if row.assignee_user_id is None and row.assignee_bot_id is None:
        return "还没指派：去任务页指派给同事或 AI 员工；不急就延期", True
    if _unstarted(row):
        return f"{bot}还没开工：去任务页点「开工」；不急就延期", True
    if to == row.assignee_user_id:
        return "做完在任务页点「已完成」；做不完就延期，让大家知道新的时间", False
    return f"{bot}还没做完：去任务页看看进展；需要更多时间就延期", False


def due_card(
    row: WorkTask, to: uuid.UUID, names: dict[str, str], base_url: str, now: datetime
) -> dict[str, Any]:
    """发给手上拿着这件事的人：为什么找他、现在怎样、该怎么办，主按钮去任务页，次按钮延期。"""
    assert row.due_at is not None
    overdue = row.due_at <= now
    left = f"已超期 {_span(now - row.due_at)}" if overdue else f"还剩 {_span(row.due_at - now)}"
    bot = names.get(str(row.assignee_bot_id), "") if row.assignee_bot_id else ""
    advice, act = _advice(row, to, names, bot)
    lines = [
        f"**截止**：{clock(row.due_at, now)}（{left}）",
        f"**为什么找你**：{escape_markdown(_why(row, to, bot))}",
    ]
    if not (to == row.assignee_user_id and row.status == "in_progress"):
        # 他自己在做的事，「现在」那一行只会是「某某处理中」，不用再说。
        lines.append(f"**现在**：{escape_markdown(clip(current_line(row, names), 120))}")
    lines.append(f"**怎么办**：{escape_markdown(advice)}")
    url = cards.task_url(base_url, row.code)
    postpone = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": f"延期 {days} 天"},
            "type": "default",
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": cards.card_task_id(row),
                        "event_key": EVENT_KEY,
                        "level": f"postpone:{days}",
                    },
                }
            ],
        }
        for days in POSTPONE_DAYS
    ]
    return {
        "schema": "2.0",
        "task_id": cards.card_task_id(row),
        "header": {
            "template": "red" if overdue else "orange",
            "title": {"tag": "plain_text", "content": clip(f"{row.code} {row.title}", 60)},
            "subtitle": {
                "tag": "plain_text",
                "content": f"截止提醒 · {left}",
            },
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n".join(lines)},
                cards._side_by_side([cards._open_button("去处理" if act else "看进展", url, True)]),
                cards._side_by_side(postpone),
            ]
        },
    }


async def _remind(
    session: AsyncSession, row: WorkTask, line: str, key: str, base: str, now: datetime
) -> None:
    to = holder(row)
    bot = await cards.sender(session, row, to=to)
    pid = await feishu_user_id(session, to) if to else None
    if bot is not None and pid and to is not None:
        names = await view.names_of(session, *view.ids_of([row]))
        await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"work-task:{row.id}:{key}:{row.due_at.isoformat() if row.due_at else ''}",
            target={"user_id": pid},
            payload={
                "card": due_card(row, to, names, base, now),
                **reach.mark([row], to, remind=True),
            },
        )
    add_event(session, row, kind=key, actor_type="system", actor_id=None, human_text=line)


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.due_at.is_not(None),
                WorkTask.due_at <= now + SOON,
                WorkTask.status.in_(WORK_TASK_OPEN),
                WorkTask.origin_ref.is_(None),
                WorkTask.overdue_notified_at.is_(None),
                parent_open(),
                # 已经提醒过「快到期」、还没超期的不占名额。
                or_(WorkTask.due_at <= now, WorkTask.due_reminded_at.is_(None)),
            )
            .order_by(WorkTask.due_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    sent = 0
    for row in rows:
        assert row.due_at is not None
        if row.due_at <= now:
            row.overdue_notified_at = now
            await _remind(
                session, row, f"已超期：截止 {row.due_at:%m-%d %H:%M} UTC", "overdue", base_url, now
            )
            sent += 1
        elif row.due_reminded_at is None:
            row.due_reminded_at = now
            if row.created_at > row.due_at - SOON or not needs_person(row):
                # 建好时离截止就不到一天：定截止的人心里有数。AI 员工在做、没停在人身上：
                # 人帮不上，超期再说。两种都只记下「提醒过了」，不发卡片。
                continue
            await _remind(
                session,
                row,
                f"快到期：截止 {row.due_at:%m-%d %H:%M} UTC",
                "due_soon",
                base_url,
                now,
            )
            sent += 1
    return sent


def postpone(row: WorkTask, days: int, now: datetime) -> None:
    base = row.due_at if row.due_at and row.due_at > now else now
    row.due_at = base + timedelta(days=days)
    row.due_reminded_at = row.overdue_notified_at = None


async def _being_answered(
    session: AsyncSession, row: WorkTask, root: WorkTask | None, now: datetime
) -> bool:
    """人在群里接着说了话（调度员把话补充给这件事），或者 AI 员工正在处理：不催。

    人在群里回答，问题要等 AI 员工读完那句话才记为已答；这段时间里催一句，等于刚答完又被问。
    人说的话没把问题答完的，从他最后说话起再等 `ASK_REMIND_AFTER`。
    """
    ids = [row.id] if root is None or root.id == row.id else [row.id, root.id]
    running = await session.scalar(
        select(WorkTaskRun.id)
        .where(WorkTaskRun.work_task_id.in_(ids), WorkTaskRun.status == "running")
        .limit(1)
    )
    if running is not None:
        return True
    said = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id.in_(ids),
            WorkTaskEvent.agent_detail.has_key("note"),
            WorkTaskEvent.created_at > now - ASK_REMIND_AFTER,
        )
        .limit(1)
    )
    return said is not None


async def _ensure_in_group(
    session: AsyncSession,
    root: WorkTask | None,
    bot_id: uuid.UUID | None,
    chat_id: str,
    user_id: uuid.UUID,
    pid: str,
    cipher: Cipher | None,
) -> None:
    """被问的人不在群里时 @ 他收不到：发提醒前由牵头的调度员把他拉进群（已在群里的拉了也没事）。
    拉不进来只记日志，提醒照发。"""
    from coreman.core.work_tasks import group_create

    if cipher is None or bot_id is None or root is None or root.chat_id != chat_id:
        return
    dispatcher = await session.get(Bot, bot_id)
    person = await session.get(User, user_id)
    if dispatcher is None or person is None or not group_create.can_add(root, dispatcher):
        return
    try:
        missed = await group_create.add_members(
            dispatcher, cipher, chat_id, people=[(pid, name_of(person))], bots=[]
        )
    except Exception as exc:  # 拉人失败不能拖累这一轮其他提醒
        log.warning("work_task_ask_remind_add_failed", task=root.code, error=str(exc))
        return
    if missed:
        log.warning("work_task_ask_remind_add_missed", task=root.code, missed=missed)


async def remind_asks(session: AsyncSession, now: datetime, cipher: Cipher | None = None) -> int:
    """群里的提问卡、批准卡没人答：在卡片下面 @ 被问的人提醒一次（不在群里的先拉进群）。
    返回这一轮提醒了几个。"""
    from coreman.core.db.models import OutboxItem
    from coreman.core.work_tasks import progress

    # 请人批准：员工做之前请他点头（approve），或派给他、点头后交给 AI 做（accept 带方案）。
    # 「我自己做」之后他在动手，不催。
    question = and_(
        WorkTask.assignee_user_id.is_not(None), WorkTask.brief.like(f"{progress.ASK_PREFIX}%")
    )
    kind = WorkTask.ask["kind"].astext
    approving = or_(kind == "approve", and_(kind == "accept", WorkTask.ask.has_key("proposal")))
    # 批准是任务做到一半才请的，从发出那张卡算起。
    asked_at = case(
        (approving, cast(WorkTask.ask["created_at"].astext, DateTime(timezone=True))),
        else_=WorkTask.created_at,
    )
    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.ask.is_not(None),
                or_(question, approving),
                WorkTask.status.in_(WORK_TASK_OPEN),
                parent_open(),
                asked_at <= now - ASK_REMIND_AFTER,
                asked_at >= now - ASK_REMIND_WINDOW,
            )
            .order_by(WorkTask.id)
            .limit(BATCH)
        )
    )
    sent = 0
    for row in rows:
        ask = row.ask or {}
        if not ask.get("id"):
            continue  # JSON 的 null：没有待答的问题
        root = await session.get(WorkTask, row.root_id) if row.root_id else None
        if root is not None and (root.status not in WORK_TASK_OPEN or progress.is_paused(root)):
            continue  # 整件事暂停或已结束：问题不用再答，不催
        if await _being_answered(session, row, root, now):
            continue
        key = f"work-task:{row.id}:ask:{ask.get('id')}"
        card = await session.scalar(
            select(OutboxItem).where(OutboxItem.dedupe_key == key, OutboxItem.status == "sent")
        )
        if card is None:
            # 问题画在群里的进展卡上：提醒回复在那张卡（最新的一张）下面。
            card = await progress.current_card(session, root) if root is not None else None
            if card is not None and f"ask:{ask.get('id')}" not in (
                ((card.payload or {}).get("_progress") or {}).get("attn") or []
            ):
                card = None
        message_id = (card.payload or {}).get("_feishu_message_id") if card is not None else None
        chat_id = (card.target or {}).get("chat_id") if card is not None else None
        # 只提醒发在群里的卡：私聊的卡对方自己看得到，不再追一条。
        if card is None or not message_id or not chat_id:
            continue
        # @ 卡上问的那个人：进展卡上写的「请谁确认」就是他，催别人会对不上。
        to = ask.get("to_user_id")
        pid = await feishu_user_id(session, uuid.UUID(to)) if to else None
        if not pid:
            continue
        await _ensure_in_group(session, root, card.bot_id, chat_id, uuid.UUID(to), pid, cipher)
        item = await outbox.add(
            session,
            bot_id=card.bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=f"{key}:remind",
            target={"chat_id": chat_id, "message_id": message_id},
            payload={
                "markdown": f"这件事还在等你定：{clip(str(ask.get('question') or ''), 80)}",
                "_mention_user_id": pid,
            },
        )
        if item is not None:
            add_event(
                session,
                row,
                kind="ask_reminded",
                actor_type="system",
                actor_id=None,
                human_text="过了 10 分钟没人回答，在群里提醒了一次",
            )
            sent += 1
    return sent


async def auto_pass(session: AsyncSession, now: datetime, base_url: str) -> int:
    """交付后请人验收（见 aftercare.to_check）到点没人回：自动通过，记一笔，卡片跟着更新。

    只管交付时写明请谁验收的；人建任务时要求的验收不自动通过。
    """
    from coreman.core.work_tasks import flow

    rows = list(
        await session.scalars(
            select(WorkTask)
            .where(
                WorkTask.status == "review",
                WorkTask.ask["kind"].astext == "review",
                cast(WorkTask.ask["auto_pass_at"].astext, DateTime(timezone=True)) <= now,
            )
            .order_by(WorkTask.id)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    for row in rows:
        before_ask, before_status = row.ask, row.status
        finish(row, "")
        add_event(
            session,
            row,
            kind="review_auto_pass",
            actor_type="system",
            actor_id=None,
            human_text=f"验收 {aftercare.AUTO_PASS_AFTER.days} 天没人回，自动通过",
        )
        await session.flush()
        await flow.settle(
            session,
            row,
            before_ask=before_ask,
            before_status=before_status,
            actor_id=None,
            base_url=base_url,
        )
    return len(rows)
