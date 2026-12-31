"""每天一张「等你处理」汇总卡：只发给被事情卡住的人，不用模型。

每天北京时间 10 点，凡是停在谁手上的事（等他做、回答、确认、验收、补充，平台替人发布时在等他确认、
填令牌的，见 `ship_wait`），合成一张私聊发给他，
列出每件事要他做什么、在他手上多久了、耽误了什么，等得最久的排最前；没有在等他的事就不发。
都是同一位调度员牵头的由它发，没有人牵头的、分属几位调度员的由默认调度员发：一个人一天只收一张。
刚开始等时的即时提醒见 `nudges`。暂停的事不算；AI 员工自己卡住的由 `patrol` 叫醒调度员处理，
不发给人。

要他动手的事直接带「已完成」（合并、发布、批准、提问、验收的没有：只认各自的卡）。调度员牵头的事
可以点「先放着」（要能管这件事）：整件事暂停，和进展卡上的「暂停」一样；已经做完、只差验收的没有
可暂停的，记下不再提醒。点击由 worker 的 `work_task_waiting_cards` 处理。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.bus import outbox
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import WORK_TASK_OPEN, Bot, OutboxItem, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import cards, progress, reach, ship_wait, todo
from coreman.core.work_tasks.due import _span
from coreman.core.work_tasks.service import (
    ACCEPT,
    DONE,
    HANDLED,
    UNNEEDED,
    ask_to,
    asks_him,
    can_manage,
    clip,
    dispatchers,
    held_since,
    left_why,
    options_of,
    parent_open,
    question_of,
)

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
    "accept": "等你做完",
    "review": "等你验收",
    "asked": "等你回复",
}
# 早先接下的事没有卡（见 service.ask_own），从最近一次交到他手上的这几种记录算起。
HANDED = (
    "handoff",
    "reopened",
    "review_reject",
    "returned_self",
    "returned_again",
    "asked_self",
    "asked_again",
)


@dataclass(frozen=True)
class Item:
    row: WorkTask
    root: WorkTask
    verb: str
    text: str
    since: datetime
    # 别的部分还有 AI 员工在做：没有整件停住。
    moving: bool
    # 它下面还有没结束的子任务：点「已完成」会一并取消。
    below: bool = False
    # 平台的发布停在这里：那次运行的链接。
    run_url: str = ""


def _slot(now: datetime) -> datetime | None:
    local = now.astimezone(ZONE)
    slot = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    return slot if slot <= local < slot + WINDOW else None


async def _handed_at(session: AsyncSession, row: WorkTask) -> datetime:
    """从什么时候起在他手上。"""
    raw = held_since(row.ask)
    if raw:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return row.created_at
    at = await session.scalar(
        select(func.max(WorkTaskEvent.created_at)).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind.in_(HANDED)
        )
    )
    return at or row.created_at


def _verb(ask: dict[str, Any]) -> str:
    kind = "acceptance" if ask.get("acceptance") is not None else str(ask.get("kind"))
    if ask.get("proposal") and kind in ("approve", ACCEPT):
        return "等你批准"
    if kind in ("approve", ACCEPT):
        return VERBS[kind]
    return "等你做完" if ask.get("holds") else VERBS.get(kind, "等你处理")


async def _item(
    session: AsyncSession, row: WorkTask, root: WorkTask
) -> tuple[uuid.UUID, Item] | None:
    """这一件在等谁、等他做什么；没有在等人的返回 None。`moving` 由调用方补。"""
    led = root.dispatcher_bot_id is not None
    waiting = row.waiting_on or {}
    to = ask_to(row)
    if to is not None:
        ask = row.ask or {}
        text = row.title if ask.get("own") else (question_of(ask) or row.title)
        return to, Item(row, root, _verb(ask), text, await _handed_at(session, row), False)
    if row.assignee_user_id is not None and row.status in ("todo", "in_progress"):
        # 早先接下的事没有卡：不在这里列，就再没有人提醒他。
        verb = "等你处理" if asks_him(row) else "等你做完"
        since = await _handed_at(session, row)
        return row.assignee_user_id, Item(row, root, verb, row.title, since, False)
    # 不跟进的闲聊里问了一句的不算：那是在对话里等他，不是停着的事。
    stopped = row is root and row.status == "waiting" and waiting.get("kind") == "human"
    if stopped and (led or row.tracked):
        raw = waiting.get("user_id") or row.principal_user_id
        if raw:
            text = str(waiting.get("human_text") or row.title)
            return uuid.UUID(str(raw)), Item(row, root, "等你处理", text, row.updated_at, False)
    return None


async def _sender(session: AsyncSession, items: list[Item], default: Bot | None) -> Bot | None:
    """一个人只收一张：都是同一位调度员牵头的由它发，不然由默认调度员发；没有默认的，由等得最久的
    那件的牵头调度员发。"""
    leads: list[Bot | None] = []
    for item in items:
        bot_id = item.root.dispatcher_bot_id
        bot = await session.get(Bot, bot_id) if bot_id else None
        usable = bot is not None and bot.enabled and bot.platform == "feishu"
        leads.append(bot if usable else None)
    if leads[0] is not None and all(lead is leads[0] for lead in leads):
        return leads[0]
    return default or next((lead for lead in leads if lead is not None), None)


async def collect(
    session: AsyncSession, now: datetime
) -> dict[tuple[uuid.UUID, uuid.UUID], list[Item]]:
    """现在停在人手上的事，按（发给他的调度员，被等的人）分组，每人一组，等得最久的在前。"""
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
    above = {row.parent_id for row in rows}
    mine: dict[uuid.UUID, list[Item]] = {}
    for row in rows:
        root = by_id.get(row.root_id) if row.root_id is not None else row
        if root is None or progress.is_paused(root) or (row.ask or {}).get("parked"):
            continue
        found = await _item(session, row, root)
        held = [
            (one.user_id, Item(row, root, one.verb, one.text, one.since, False, run_url=one.url))
            for one in await ship_wait.waits(session, row)
        ]
        for to, item in [*([found] if found else []), *held]:
            if now - item.since < MIN_WAIT:
                continue
            item = replace(item, moving=root.id in busy, below=row.id in above)
            mine.setdefault(to, []).append(item)
    default = next(iter(await dispatchers(session)), None)
    out: dict[tuple[uuid.UUID, uuid.UUID], list[Item]] = {}
    for user_id, items in mine.items():
        items.sort(key=lambda item: item.since)
        bot = await _sender(session, items, default)
        if bot is not None:
            out[(bot.id, user_id)] = items
    return out


def finishable(row: WorkTask) -> str | None:
    """这张汇总卡上能不能直接点「已完成」：能的返回要答的选项（没有卡的旧数据是空的），不能的
    返回 None。合并、发布、批准、提问、验收都不能：只认各自的卡。"""
    ask = row.ask
    if ask is None:
        mine = row.assignee_user_id is not None and row.status in ("todo", "in_progress")
        return "" if mine and not asks_him(row) else None
    keys = {o["key"] for o in options_of(row, ask)}
    if ask.get("kind") in (ACCEPT, "handle"):
        return next((key for key in (DONE, HANDLED) if key in keys), None)
    return None


def parkable(item: Item, user: User) -> bool:
    """这个人能不能把这件事先放着：和进展卡上的「暂停」一样，要能管整件事。"""
    root = item.root
    if not can_manage(root, user):
        return False
    if root.status == "review":
        return item.row is root
    if root.dispatcher_bot_id is None:
        return False  # 没有进展卡，暂停了没有地方点「继续推进」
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


def _do(item: Item) -> str:
    """要他做什么（和卡片开头那句一样）；停在平台发布上的，说明在下面那行。"""
    return "" if item.run_url or not item.row.ask else todo.do_of(item.row, item.row.ask)


def _button(label: str, level: str, primary: bool) -> dict[str, Any]:
    value = {"task_id": CARD_TASK_ID, "event_key": EVENT_KEY, "level": level}
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": "primary" if primary else "default",
        "behaviors": [{"type": "callback", "value": value}],
    }


def card(items: list[Item], user: User, base_url: str, now: datetime) -> dict[str, Any]:
    elements: list[dict[str, Any]] = []
    parks = reviews = False
    for number, item in enumerate(items[:ITEMS_MAX], 1):
        if elements:
            elements.append({"tag": "hr"})
        title = escape_markdown(clip(item.root.title, 50))
        lines = [
            f"**{number}. {title}**（{item.root.code}）",
            f"**{item.verb}**：{escape_markdown(clip(item.text, QUESTION_MAX))}",
            *([f"**要你做**：{escape_markdown(do)}"] if (do := _do(item)) else []),
            f"<font color='grey'>在你手上 {_span(now - item.since)} · {_effect(item, now)}</font>",
        ]
        if item.run_url:
            lines.append(f"[发布的运行记录]({item.run_url})，确认之后平台自动接着发")
        done = finishable(item.row) is not None
        if done and item.below:
            after = left_why(item.row, user.id).removeprefix("；")
            lines.append(f"<font color='grey'>点「已完成」，{after}</font>")
        asked = item.row.ask or {}
        if asked.get("ship_warned"):
            lines.append(f"<font color='grey'>{escape_markdown(asked['noted'])}</font>")
        elements.append({"tag": "markdown", "content": "\n".join(lines)})
        url = cards.task_url(base_url, item.row.code)
        # 不做的要写理由，去任务页上点。
        refusable = asked and any(o["key"] == UNNEEDED for o in options_of(item.row, asked))
        buttons = [cards._open_button("去处理 / 不做" if refusable else "去处理", url, not done)]
        if done:
            buttons.insert(0, _button("已完成", f"done:{item.row.id}", True))
        if parkable(item, user):
            reviews |= item.root.status == "review"
            parks |= item.root.status != "review"
            buttons.append(_button("先放着", f"park:{item.row.id}", False))
        elements += cards._option_rows(buttons)
    notes = []
    if len(items) > ITEMS_MAX:
        url = f"{base_url.rstrip('/')}/work-tasks"
        notes.append(f"还有 {len(items) - ITEMS_MAX} 件，[在任务页查看全部]({url})")
    if parks:
        notes.append("「先放着」会暂停整件事、不再提醒；要接着做，在进展卡或任务页上点「继续推进」")
    if reviews:
        notes.append(
            "待验收的「先放着」：不再提醒，也不自动通过；看好了在任务页上点「通过」或「退回」"
        )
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
    today = slot.date().isoformat()
    # 今天谁发过都算：半小时里他处理掉几件、发卡的人换了，也不再发第二张。编号里仍带由谁发，
    # 和旧版一样：正好在这半小时里发布或退回，两边都认得出对方发过的。
    done = set(
        await session.scalars(
            select(func.split_part(OutboxItem.dedupe_key, ":", 3)).where(
                OutboxItem.dedupe_key.like(f"waiting-digest:%:{today}")
            )
        )
    )
    for (bot_id, user_id), items in (await collect(session, now)).items():
        bot = await session.get(Bot, bot_id)
        user = await session.get(User, user_id)
        pid = await feishu_user_id(session, user_id)
        if str(user_id) in done:
            continue
        if bot is None or not bot.enabled or user is None or user.status != "active" or not pid:
            continue
        # 牵头的调度员发不到他：换发得到的（见 reach）。
        bot = await reach.pick(session, items[0].row, [bot], pid)
        made = await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"waiting-digest:{bot.id}:{user_id}:{today}",
            target={"user_id": pid},
            payload={
                "card": card(items, user, base_url, now),
                **reach.mark([item.row for item in items[:ITEMS_MAX]], user_id, remind=True),
            },
        )
        sent += 1 if made is not None else 0
    return sent
