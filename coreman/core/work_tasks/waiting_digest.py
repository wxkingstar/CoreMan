"""每天一张「等你处理」汇总卡：只发给被事情卡住的人，不用模型。

每天北京时间 10 点，调度员牵头的事里在等谁回答、确认、验收、补充、做完，就由调度员私聊发给他一张，
列出每件事要他做什么、等了多久、耽误了什么，等得最久的排最前；没有在等他的事就不发。刚开始等时
的即时提醒见 `nudges`。暂停的事不算；AI 员工自己卡住的由 `patrol` 叫醒调度员处理，不发给人。

每件事可以点「先放着」（要能管这件事）：整件事暂停，和进展卡上的「暂停」一样；已经做完、只差
验收的没有可暂停的，记下不再提醒。点击由 worker 的 `work_task_waiting_cards` 处理。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import WORK_TASK_OPEN, Bot, User, WorkTask
from coreman.core.work_tasks import cards, progress, reach
from coreman.core.work_tasks.due import _span
from coreman.core.work_tasks.service import ask_to, can_manage, clip, parent_open

EVENT_KEY = "work_task_waiting"
ZONE = ZoneInfo("Asia/Shanghai")
HOUR = 10
# 10 点之后这么久内发；调度器每 30 秒一轮，错过（例如正在发布）就等第二天。
WINDOW = timedelta(minutes=30)
# 刚问的已经有即时提醒，等满这么久才进汇总。
MIN_WAIT = timedelta(hours=2)
ITEMS_MAX = 10
QUESTION_MAX = 100
# 一张卡上有好几件事，卡片编号不能用某一件的：点的是哪件写在按钮的 level 里。
CARD_TASK_ID = "personal:work_task_waiting"
VERBS = {
    "question": "等你回答",
    "acceptance": "等你验收",
    "approve": "等你批准",
    "accept": "等你确认接不接",
    "review": "等你验收",
    "asked": "等你回复",
}


@dataclass(frozen=True)
class Item:
    row: WorkTask
    root: WorkTask
    verb: str
    text: str
    since: datetime
    # 别的部分还有 AI 员工在做：没有整件停住。
    moving: bool


def _slot(now: datetime) -> datetime | None:
    local = now.astimezone(ZONE)
    slot = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    return slot if slot <= local < slot + WINDOW else None


def _asked_at(row: WorkTask) -> datetime:
    raw = (row.ask or {}).get("created_at")
    try:
        return datetime.fromisoformat(raw) if raw else row.created_at
    except ValueError:
        return row.created_at


async def collect(
    session: AsyncSession, now: datetime
) -> dict[tuple[uuid.UUID, uuid.UUID], list[Item]]:
    """现在在等人的事，按（调度员，被等的人）分组，等得最久的在前。"""
    rows = list(
        await session.scalars(
            select(WorkTask).where(
                WorkTask.status.in_(WORK_TASK_OPEN), WorkTask.origin_ref.is_(None), parent_open()
            )
        )
    )
    by_id = {row.id: row for row in rows}
    busy = {
        row.root_id
        for row in rows
        if row.root_id is not None and row.assignee_bot_id and row.status == "in_progress"
    }
    found: dict[tuple[uuid.UUID, uuid.UUID], list[Item]] = {}
    for row in rows:
        root = by_id.get(row.root_id) if row.root_id is not None else row
        if root is None or root.dispatcher_bot_id is None or root.platform != "feishu":
            continue
        if progress.is_paused(root) or (row.ask or {}).get("parked"):
            continue
        waiting = row.waiting_on or {}
        to = ask_to(row)
        if to is not None:
            ask = row.ask or {}
            kind = "acceptance" if ask.get("acceptance") is not None else str(ask.get("kind"))
            verb = "等你做完" if ask.get("holds") else VERBS.get(kind, "等你处理")
            text, since = str(ask.get("question") or row.title), _asked_at(row)
        elif row.assignee_user_id is not None and row.status == "in_progress":
            # 他接下了还没做完：接的时候卡就收了，这里不列就再没有人提醒他。
            to, verb = row.assignee_user_id, "等你做完"
            text, since = row.title, row.created_at
        elif row is root and row.status == "waiting" and waiting.get("kind") == "human":
            raw = waiting.get("user_id") or row.principal_user_id
            if not raw:
                continue
            to = uuid.UUID(str(raw))
            verb, since = "等你处理", row.updated_at
            text = str(waiting.get("human_text") or row.title)
        else:
            continue
        if now - since < MIN_WAIT:
            continue
        found.setdefault((root.dispatcher_bot_id, to), []).append(
            Item(row, root, verb, text, since, root.id in busy)
        )
    for items in found.values():
        items.sort(key=lambda item: item.since)
    return found


def parkable(item: Item, user: User) -> bool:
    """这个人能不能把这件事先放着：和进展卡上的「暂停」一样，要能管整件事。"""
    root = item.root
    if not can_manage(root, user):
        return False
    if root.status == "review":
        return item.row is root
    return root.status in ("todo", "in_progress", "waiting") and root.assignee_bot_id is not None


def _effect(item: Item, now: datetime) -> str:
    if item.root.status == "review":
        text = "已经做完，只差验收"
    elif item.moving:
        text = "其他部分还在推进"
    else:
        text = "整件事停在这里"
    due = item.root.due_at
    return text + (f"，已超期 {_span(now - due)}" if due is not None and due <= now else "")


def card(items: list[Item], user: User, base_url: str, now: datetime) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    parks = False
    for number, item in enumerate(items[:ITEMS_MAX], 1):
        if elements:
            elements.append({"tag": "hr"})
        title = escape_markdown(clip(item.root.title, 50))
        lines = [
            f"**{number}. {title}**（{item.root.code}）",
            f"**{item.verb}**：{escape_markdown(clip(item.text, QUESTION_MAX))}",
            f"<font color='grey'>等了 {_span(now - item.since)} · {_effect(item, now)}</font>",
        ]
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
        buttons = [cards._open_button("去处理", cards.task_url(base_url, item.row.code), True)]
        if parkable(item, user):
            parks = True
            value = {
                "task_id": CARD_TASK_ID,
                "event_key": EVENT_KEY,
                "level": f"park:{item.row.id}",
            }
            buttons.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "先放着"},
                    "type": "default",
                    "behaviors": [{"type": "callback", "value": value}],
                }
            )
        elements.append(cards._side_by_side(buttons))
    notes = []
    if len(items) > ITEMS_MAX:
        url = f"{base_url.rstrip('/')}/work-tasks"
        notes.append(f"还有 {len(items) - ITEMS_MAX} 件，[在任务页查看全部]({url})")
    if parks:
        notes.append("「先放着」会暂停整件事、不再提醒；要接着做，在群里的进展卡上点「继续推进」")
    if not items:
        notes.append("现在没有在等你处理的事了")
    elements += [
        {"tag": "markdown", "content": f"<font color='grey'>{note}</font>"} for note in notes
    ]
    title = f"有 {len(items)} 件事在等你处理" if items else "等你处理的事"
    return {
        "schema": "2.0",
        "task_id": CARD_TASK_ID,
        "header": {
            "template": "orange" if items else "grey",
            "title": {"tag": "plain_text", "content": title},
        },
        "body": {"elements": elements},
    }


async def tick(session: AsyncSession, now: datetime, base_url: str) -> int:
    """每天 10 点给每个被等的人私聊发一张。返回发了几张。"""
    slot = _slot(now)
    if slot is None:
        return 0
    sent = 0
    for (bot_id, user_id), items in (await collect(session, now)).items():
        bot = await session.get(Bot, bot_id)
        user = await session.get(User, user_id)
        pid = await feishu_user_id(session, user_id)
        if bot is None or not bot.enabled or user is None or user.status != "active" or not pid:
            continue
        # 牵头的调度员发不到他：换发得到的（见 reach）。幂等键仍按牵头的调度员算，一天一张。
        bot = await reach.pick(session, items[0].row, [bot], pid)
        made = await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"waiting-digest:{bot_id}:{user_id}:{slot.date().isoformat()}",
            target={"user_id": pid},
            payload={
                "card": card(items, user, base_url, now),
                **reach.mark([item.row for item in items[:ITEMS_MAX]], user_id),
            },
        )
        sent += 1 if made is not None else 0
    return sent
