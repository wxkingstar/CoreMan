"""卡在别人手里满一个工作日，私聊告诉提需求的人：谁、在等他做什么、停了多久。不用模型。

每个工作日北京时间 11 点（排在被等的人 10 点的「等你处理」之后），提需求的人（没有就是代表人）一天
最多收一张，几件合在一起。平台不替他转人、不替他定：不用管就是继续等，要换人、补话、不做了都去
任务页。同一件停在同一个人手上只说一次，又过 `AGAIN` 个工作日还没动再说一次。

在等谁由 `whose` 判断，和被等的人自己那张汇总卡同一个。不说的：等的就是他自己（他有自己的卡）、
暂停和先放着的、到期会自动通过的验收、派给人还没回应而 `unanswered` 会单独告诉他的。那个人说了
自己在做的，满 `DOING` 个工作日还没完才说。
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import OutboxItem, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import cards, reach, unanswered, whose
from coreman.core.work_tasks.due import _span
from coreman.core.work_tasks.service import (
    ACCEPT,
    PASS_AT,
    ZONE,
    add_event,
    after_workdays,
    bot_subtask,
    clip,
    held_since,
    name_of,
    owner_of,
    receivable,
)
from coreman.core.work_tasks.waiting_digest import _handed_at

KIND = "stalled"
HOUR = 11
# 11 点之后这么久内发；错过（例如正在发布）就等下一个工作日。
WINDOW = timedelta(minutes=30)
AFTER = 1
DOING = 5
AGAIN = 5
ITEMS_MAX = 10
TEXT_MAX = 100


def _slot(now: datetime) -> bool:
    local = now.astimezone(ZONE)
    start = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    return local.weekday() < 5 and start <= local < start + WINDOW


def _mark(one: whose.Held) -> str:
    """停在他手上的是哪一回。没有卡的按原话认：它的起点跟着任务的每次改动走，不能用。"""
    raw = held_since(one.row.ask) or one.text
    return hashlib.sha256(f"{one.user_id}:{raw}".encode()).hexdigest()[:16]


def _quiet(one: whose.Held) -> bool:
    """别处已经会告诉提需求的人，或到期自己会往下走。"""
    ask = one.row.ask or {}
    if ask.get("kind") == "review" and ask.get(PASS_AT) and not ask.get("held"):
        return True
    return (
        ask.get("kind") == ACCEPT
        and receivable(ask)
        and not bot_subtask(one.row)
        and not ask.get(unanswered.TOLD)
    )


async def _last(session: AsyncSession, one: whose.Held) -> tuple[datetime | None, datetime | None]:
    """这一回最早是什么时候看到的、上次告诉他是什么时候。"""
    found = list(
        await session.scalars(
            select(WorkTaskEvent)
            .where(
                WorkTaskEvent.work_task_id == one.row.id,
                WorkTaskEvent.kind.in_((KIND, "unanswered")),
            )
            .order_by(WorkTaskEvent.id)
        )
    )
    mark = _mark(one)
    mine = [e for e in found if e.kind == KIND and (e.agent_detail or {}).get("mark") == mark]
    since = (mine[0].agent_detail or {}).get("since") if mine else None
    start = datetime.fromisoformat(since) if since else one.since
    told = [e.created_at for e in mine]
    if (one.row.ask or {}).get(unanswered.TOLD):
        told += [e.created_at for e in found if e.kind == "unanswered"]
    return start, max(told, default=None)


async def collect(
    session: AsyncSession, now: datetime
) -> dict[uuid.UUID, list[tuple[whose.Held, datetime]]]:
    """该告诉谁哪几件（各停了多久），等得最久的在前。"""
    found, _ = await whose.held(session)
    out: dict[uuid.UUID, list[tuple[whose.Held, datetime]]] = {}
    for one in found:
        if not one.push or _quiet(one):
            continue
        start, told = await _last(session, one)
        start = start or await _handed_at(session, one.row)
        days = DOING if (one.row.ask or {}).get("own") else AFTER
        if after_workdays(start, days) > now:
            continue
        if told is not None and after_workdays(told, AGAIN) > now:
            continue
        owner = await owner_of(session, one.root)
        if owner is None or owner.id == one.user_id:
            continue
        out.setdefault(owner.id, []).append((one, start))
    for items in out.values():
        items.sort(key=lambda item: item[1])
    return out


def card(
    items: list[tuple[whose.Held, datetime]],
    names: dict[uuid.UUID, str],
    base_url: str,
    now: datetime,
) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    for number, (one, start) in enumerate(items[:ITEMS_MAX], 1):
        if elements:
            elements.append({"tag": "hr"})
        who = escape_markdown(names[one.user_id])
        title = escape_markdown(clip(one.root.title, 50))
        what = escape_markdown(clip(one.text, TEXT_MAX))
        verb = one.verb.removeprefix("等你")
        lines = [
            f"**{number}. {title}**（{one.root.code}）",
            f"**在等{who}{verb}**：{what}",
            f"<font color='grey'>停了 {_span(now - start)}</font>",
        ]
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
        buttons = [cards._open_button("看这一步", cards.task_url(base_url, one.row.code), True)]
        if one.row is not one.root:
            buttons.append(
                cards._open_button("看整件事", cards.task_url(base_url, one.root.code), False)
            )
        elements += cards._option_rows(buttons)
    notes = [
        f"不用管就是继续等，{AGAIN} 个工作日后还没动再告诉你一次。平台不会自己换人",
        "要换人、补充或催一下：在整件事的任务页上写一句（例如「改问某某」），或直接改派；"
        "不做了就在任务页上取消",
    ]
    if len(items) > ITEMS_MAX:
        notes.insert(0, f"还有 {len(items) - ITEMS_MAX} 件，下一个工作日接着告诉你")
    elements += [{"tag": "hr"}] + [
        {"tag": "markdown", "content": f"<font color='grey'>{note}</font>"} for note in notes
    ]
    title = f"你提的事有 {len(items)} 处卡在别人手里"
    return {
        "schema": "2.0",
        "header": {"template": "orange", "title": {"tag": "plain_text", "content": title}},
        "body": {"elements": elements},
    }


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    """返回发了几张。"""
    if not _slot(now):
        return 0
    sent = 0
    today = now.astimezone(ZONE).date().isoformat()
    for owner_id, items in (await collect(session, now)).items():
        key = f"work-stalled:{owner_id}:{today}"
        if await session.scalar(select(OutboxItem.id).where(OutboxItem.dedupe_key == key)):
            continue
        shown = items[:ITEMS_MAX]
        owner = await session.get(User, owner_id)
        pid = await feishu_user_id(session, owner_id)
        root: WorkTask = shown[0][0].root
        bot = await cards.sender(session, root, to=owner_id)
        if owner is None or not pid or bot is None:
            continue
        names = {one.user_id: name_of(await session.get(User, one.user_id)) for one, _ in shown}
        made = await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={"user_id": pid},
            payload={
                "card": card(items, names, base_url, now),
                **reach.mark([one.row for one, _ in shown], owner_id, remind=True),
            },
        )
        if made is None:
            continue
        for one, start in shown:
            add_event(
                session,
                one.row,
                kind=KIND,
                actor_type="system",
                actor_id=None,
                human_text=f"停在{names[one.user_id]}手上 {_span(now - start)}，"
                f"告诉了{name_of(owner)}",
                detail={"mark": _mark(one), "since": start.isoformat()},
            )
        sent += 1
    return sent
