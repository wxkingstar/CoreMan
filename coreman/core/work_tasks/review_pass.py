"""AI 员工交付的事请人验收，`service.AUTO_PASS_AFTER` 没人回就自动通过。

- 卡片上写明哪天自动通过，前一天提醒一次；没提醒过的不会自动通过。
- 还有没合并、没关闭的 PR，有没答的问题，有人说过有问题、还没复验，或整件事暂停着的，不自动
  通过：写明原因，隔一天再看。
- 不拦了以后重新提醒一次、再留一天；整件事暂停着的不提醒，继续以后再提醒。
- 只算这件事收尾：不记成需求方在合并前的验收（`delivery` 的 accepted），也不算谁同意了合并、
  上线，后面安排给 AI 员工的事也不会跟着开工。
- 验收人在汇总卡上点了「先放着」的不提醒、也不自动通过，一直等他。
- 人交付的一直等人验收。以前就在等的（没有 `reminded` 记号），从平台第一次看到起算。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import clock, escape_markdown
from coreman.core.db.models import OutboxItem, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import delivery, merge_review, service
from coreman.core.work_tasks.service import add_event, ask_to, clip, finish

SOON = timedelta(days=1)
# 到点了还不能自动通过：隔多久再看。
AGAIN = timedelta(days=1)
BATCH = 100
_PR = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
PAUSED = "整件事暂停着"
PARKED = "先放着了，也不再提醒；看好了点「通过」或「退回」"
MEANING = "只算这件事收尾，不算需求方验收，也不算同意合并、上线"


def _at(ask: dict[str, Any]) -> datetime | None:
    raw = ask.get(service.PASS_AT)
    return datetime.fromisoformat(raw) if raw else None


def _when(at: datetime) -> str:
    """带日期的时间，按看的人的时区显示。"""
    return clock(at, at - timedelta(days=1))


def note(ask: dict[str, Any]) -> str:
    """验收卡上写的那一句：哪天自动通过，或为什么先不自动通过。"""
    at = _at(ask)
    if at is None:
        return ""
    if ask.get("parked"):
        return f"先不自动通过：{PARKED}"
    if ask.get("held"):
        return f"先不自动通过：{escape_markdown(ask['held'])}。{_when(at)} 再看一次"
    return f"到 {_when(at)} 还没人验收就自动通过，{MEANING}"


def _waiting(*more: ColumnElement[bool]) -> Any:
    return (
        select(WorkTask)
        .where(
            WorkTask.status == "review",
            WorkTask.ask["kind"].astext == "review",
            WorkTask.assignee_bot_id.is_not(None),
            *more,
        )
        .order_by(WorkTask.id)
        .limit(BATCH)
    )


async def _links(session: AsyncSession, row: WorkTask, tree: list[WorkTask]) -> list[str]:
    """这件事的 PR：交付记录里的，和结果、产出、交付时写的正文里的链接。"""
    texts = [t.summary or "" for t in tree]
    texts += [str(a.get("url") or "") for t in tree for a in t.artifacts or []]
    submitted = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "submitted")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    texts += [str((submitted or {}).get(key) or "") for key in ("result", "output")]
    opened = [str(entry["url"]) for entry in delivery.open_prs(row).values()]
    found = {merge_review.pr_key(url): url for url in opened}
    for text in texts:
        for url in _PR.findall(text):
            found.setdefault(merge_review.pr_key(url), url)
    return list(found.values())


async def _said_wrong(session: AsyncSession, row: WorkTask) -> bool:
    """最近一次验收是退回或写了意见：改过再交付的，他还没复验。"""
    kind = await session.scalar(
        select(WorkTaskEvent.kind)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind.in_(("review_reject", "review_other", "review_pass")),
        )
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    return kind in ("review_reject", "review_other")


async def blocked(session: AsyncSession, row: WorkTask) -> str:
    """现在为什么不能自动通过；能的话是空。读不到状态的 PR 当没合并：宁可等人。"""
    from coreman.core.work_tasks import progress, view

    root = await delivery.root_of(session, row)
    if progress.is_paused(root):
        return PAUSED
    if ((row.delivery or {}).get(service.WATCH) or {}).get("verdict") == "short":
        return service.WATCH_SHORT
    tree = await view.subtree(session, row)
    for child in tree[1:]:
        # 收尾会把下面还开着的一起取消：不能在平台合并、发布到一半时停掉它。
        if progress.shipping(child):
            return f"{child.code} 平台还在替人合并、发布"
    for asked in view.open_asks(tree[1:]):
        if not service.is_notice(asked):
            return f"{asked.code} 的问题还没人答"
    if await _said_wrong(session, row):
        return "上次验收说有问题，改过之后还没复验"
    links = await _links(session, row, tree)
    for url in links or ([""] if row is root else []):
        if wrong := await delivery.disputed(session, root, url):
            return wrong.split("。", 1)[0]
    over = delivery.merged_prs(root) | delivery.closed(root)
    left = [url for url in links if merge_review.pr_key(url) not in over]
    seen = await asyncio.gather(*(merge_review.read(url) for url in left))
    unmerged = [
        f"#{url.rsplit('/', 1)[1]}"
        for url, pr in zip(left, seen, strict=True)
        if pr is None or (pr.state == "open" and not pr.merged)
    ]
    return f"PR {'、'.join(unmerged)} 还没合并或关闭" if unmerged else ""


async def redraw(session: AsyncSession, row: WorkTask, base_url: str) -> None:
    """日期、原因变了：原来那张验收卡原地更新（画在群里进展卡上的更新进展卡）。"""
    from coreman.core.work_tasks import cards, progress, reach

    ask = row.ask or {}
    to = ask_to(row)
    if to is not None and await progress.shows_ask(session, row, to):
        await progress.refresh(session, row, base_url=base_url)
        return
    key = f"work-task:{row.id}:ask:{ask['id']}"
    sent = await session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key.in_((key, key + reach.RESENT)), OutboxItem.status == "sent"
        )
    )
    message_id = (sent.payload or {}).get("_feishu_message_id") if sent else None
    if sent is None or not message_id:
        return
    await outbox.add(
        session,
        bot_id=sent.bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{key}:auto:{ask.get(service.PASS_AT)}:{bool(ask.get('held'))}"
        + (":parked" if ask.get("parked") else ""),
        target={"chat_id": "", "message_id": message_id},
        payload={"card": cards.ask_card(row, ask, base_url)},
    )


async def _remind(session: AsyncSession, row: WorkTask, base_url: str) -> None:
    """在卡片所在的地方 @ 验收人说一次：在群里的回复在进展卡下面，私聊的另发一条。"""
    from coreman.core.work_tasks import cards, progress, reach

    ask = row.ask or {}
    to: uuid.UUID | None = ask_to(row)
    pid = await feishu_user_id(session, to) if to else None
    if to is None or not pid:
        return
    text = f"这件事还在等你验收：{escape_markdown(clip(service.question_of(ask), 80))}\n{note(ask)}"
    key = f"work-task:{row.id}:ask:{ask['id']}:auto_pass_soon:{ask[service.PASS_AT]}"
    if await progress.shows_ask(session, row, to):
        card = await progress.current_card(session, await delivery.root_of(session, row))
        message_id = (card.payload or {}).get("_feishu_message_id") if card is not None else None
        if card is None or not message_id:
            return
        await outbox.add(
            session,
            bot_id=card.bot_id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"chat_id": card.target["chat_id"], "message_id": message_id},
            payload={"markdown": text, "_mention_user_id": pid},
        )
        return
    bot = await cards.sender(session, row, to=to)
    if bot is None:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=key,
        target={"user_id": pid},
        payload={
            "card": cards.result_card(row, text, base_url, rich=True),
            **reach.mark([row], to),
        },
    )


def _event(session: AsyncSession, row: WorkTask, kind: str, text: str) -> None:
    add_event(session, row, kind=kind, actor_type="system", actor_id=None, human_text=text)


async def _lock(session: AsyncSession, row: WorkTask) -> bool:
    """读 GitHub 时没锁着：锁住再看还是不是那张卡，他可能正好点了。"""
    asked = (row.ask or {}).get("id")
    await session.refresh(row, with_for_update=True)
    return row.status == "review" and (row.ask or {}).get("id") == asked


def _hold(session: AsyncSession, row: WorkTask, why: str) -> None:
    before = (row.ask or {}).get("held") or ""
    row.ask = {**(row.ask or {}), "held": why}
    if why and why != before:
        _event(session, row, "review_held", f"先不自动通过：{why}")


async def _warn(session: AsyncSession, row: WorkTask, now: datetime, base_url: str) -> None:
    """提醒一次。平台停过、提醒晚了的：提醒之后仍留一天。"""
    at = max(_at(row.ask or {}) or now, now + SOON)
    row.ask = {**(row.ask or {}), "reminded": True, service.PASS_AT: at.isoformat()}
    _event(session, row, "review_auto_pass_soon", "还没人验收，提醒了一次")
    await _remind(session, row, base_url)
    await redraw(session, row, base_url)


async def _soon(session: AsyncSession, row: WorkTask, now: datetime, base_url: str) -> bool:
    """离自动通过还有一天：提醒；整件事暂停着的先不打扰他，隔一天再看。"""
    why = await blocked(session, row)
    if not await _lock(session, row):
        return False
    _hold(session, row, why)
    if why != PAUSED:
        await _warn(session, row, now, base_url)
        return True
    row.ask = {**(row.ask or {}), service.PASS_AT: (now + SOON + AGAIN).isoformat()}
    await redraw(session, row, base_url)
    return False


async def _due(session: AsyncSession, row: WorkTask, now: datetime, base_url: str) -> bool:
    """到点了：自动通过，或写明为什么先不。"""
    from coreman.core.work_tasks import flow

    why = await blocked(session, row)
    if not await _lock(session, row):
        return False
    held = (row.ask or {}).get("held")
    _hold(session, row, why)
    if why:
        row.ask = {**(row.ask or {}), service.PASS_AT: (now + AGAIN).isoformat()}
        await redraw(session, row, base_url)
        return False
    if held:
        # 上次跟他说的是先不自动通过：重新说一次哪天通过。
        await _warn(session, row, now, base_url)
        return True
    before_ask, before_status = row.ask, row.status
    finish(row, "")
    text = f"验收 {service.AUTO_PASS_AFTER.days} 天没人回，自动通过：{MEANING}"
    if left := [x["code"] for x in (before_ask or {}).get("follow") or []]:
        text += f"。后面安排给 AI 员工的没有开工：{'、'.join(left)}"
    _event(session, row, "review_auto_pass", text)
    await session.flush()
    await flow.settle(
        session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        actor_id=None,
        base_url=base_url,
    )
    return True


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    """给以前就在等的补上日期，前一天提醒，到点自动通过。返回提醒和通过了几件。

    每件各自提交：下一件要读 GitHub，不能锁着这一件让人点不动。"""
    for row in await session.scalars(
        _waiting(~WorkTask.ask.has_key("reminded")).with_for_update(skip_locked=True)
    ):
        row.ask = {
            # 旧版只看 auto_pass_at、到点就通过：不留给它。
            **{k: v for k, v in (row.ask or {}).items() if k != "auto_pass_at"},
            service.PASS_AT: (now + service.AUTO_PASS_AFTER).isoformat(),
            "reminded": False,
        }
        await redraw(session, row, base_url)
    await session.commit()

    changed = 0
    due_at = cast(WorkTask.ask[service.PASS_AT].astext, DateTime(timezone=True))
    reminded = WorkTask.ask["reminded"].astext
    kept = ~WorkTask.ask.has_key("parked")
    soon = _waiting(reminded == "false", due_at <= now + SOON, kept)
    for row in list(await session.scalars(soon)):
        changed += await _soon(session, row, now, base_url)
        await session.commit()
    for row in list(await session.scalars(_waiting(reminded == "true", due_at <= now, kept))):
        changed += await _due(session, row, now, base_url)
        await session.commit()
    return changed
