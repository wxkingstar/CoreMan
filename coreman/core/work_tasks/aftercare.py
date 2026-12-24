"""交付后的安排：办完一件事时还要人（或别的员工）接着做的，交付那一刻就分流到现成的机制里。

以前交付时写的是一张「还要人处理的事」清单：没有负责人、不进「待我处理」、没有截止和提醒，
卡片刷上去就没人再看，几乎没人去勾。现在每一条都要写明类型和对象，平台按类型处理：

- check（验收）：这件事不直接完成，交给他验收（「通过 / 退回」），`AUTO_PASS_AFTER` 没回就自动通过；
- decide（拍板）：另起一件事交回交付的员工，由它问这个人、按他的答复办；
- todo（人去办）：建成派给他的任务，有截止，进他的「待我处理」，到期照常提醒；写了 proposal 的
  他点同意就由 AI 员工去做，只能由人动手的写 human_only（见 by_hand）；
- ai（AI 员工接着做）：建成派给那位员工的任务，等代表人叫它开工；原来那件事由调度员牵头的，
  交回 PR 时转给调度员推到上线（见 `led_origin`）；
- notice（知会）：在群里 @ 他说一声，不算待办。

同一件事被退回重做、再次交付时，已经安排过的同一条（类型、对象、内容都一样）不再重复安排。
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
from coreman.core.db.models import Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import approval, by_hand, cards, execute, progress
from coreman.core.work_tasks.service import (
    REVIEW_OPTIONS,
    SUMMARY_MAX,
    TITLE_MAX,
    WorkTaskError,
    add_event,
    clip,
    hand_card,
    make_ask,
    name_of,
    now,
    usable_bot,
)

KINDS = ("check", "decide", "todo", "ai", "notice")
LABELS = {"check": "验收", "decide": "拍板", "todo": "待办", "ai": "AI 接着做", "notice": "知会"}
ITEMS_MAX = 5
TEXT_MAX = 80
# 待办、AI 接着做、拍板没写截止时默认几天后到期（到期前一天、超期各提醒一次，见 due）。
DEFAULT_DUE = timedelta(days=3)
# 交付后的验收多久没人回就自动通过。
AUTO_PASS_AFTER = timedelta(days=3)
EVENT_KIND = "aftercare"
# 安排出来的事又安排别的事：往上最多找几层。
ORIGIN_DEPTH = 5


class Invalid(ValueError):
    """交付时写的安排不对：原因给员工看，改了再交。"""


async def parse(
    session: AsyncSession,
    raw: Any,
    principal_id: uuid.UUID | None,
    me_id: uuid.UUID,
) -> list[dict[str, Any]]:
    """核对交付的员工（`me_id`）写的安排，返回规范化的一份（存进交付记录，完成时按它分流）。"""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > ITEMS_MAX:
        raise Invalid(f"aftercare 最多 {ITEMS_MAX} 条")
    items: list[dict[str, Any]] = []
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise Invalid(f"aftercare 第 {i} 条要是对象：{{kind, to_id, text}}")
        kind = item.get("kind")
        if kind not in KINDS:
            raise Invalid(f"aftercare 第 {i} 条的 kind 只能是 {'、'.join(KINDS)}")
        text = " ".join(str(item.get("text") or "").split())
        if not 0 < len(text) <= TEXT_MAX:
            raise Invalid(f"aftercare 第 {i} 条的 text 要 1～{TEXT_MAX} 字")
        try:
            to_id = uuid.UUID(str(item.get("to_id") or ""))
        except ValueError:
            raise Invalid(
                f"aftercare 第 {i} 条的 to_id 要是同事或 AI 员工的 id，先用 find_assignees 查"
            ) from None
        if kind == "ai":
            if principal_id is None:
                raise Invalid("这件事没有代表人，不能安排 AI 员工接着做")
            try:
                bot = await usable_bot(session, to_id, principal_id)
            except WorkTaskError as exc:
                raise Invalid(f"aftercare 第 {i} 条：{exc.message}") from None
            to_name = bot.name
        else:
            person = await session.get(User, to_id)
            if person is None or person.status != "active":
                raise Invalid(f"aftercare 第 {i} 条的 to_id 不是在职同事，先用 find_assignees 查")
            to_name = name_of(person)
        plan: dict[str, Any] = {}
        if kind == "todo":
            label = f"aftercare 第 {i} 条的 "
            try:
                proposal, only = approval.choice(item, label)
                only = by_hand.reason(item, only, label)
                if proposal is None:
                    by_hand.refuse_shipping([text, only], label=label)
                if proposal is not None:
                    doer = await usable_bot(
                        session, uuid.UUID(str(item["proposal"].get("bot_id"))), to_id
                    )
                    if doer.id != me_id and not doer.accept_bot_help:
                        raise approval.Invalid(
                            f"{label}「{doer.name}」没有开启接受其他 AI 员工的协作"
                        )
                    proposal = await approval.with_bot(
                        session, proposal, doer, item["proposal"].get("writes"), f"{label}proposal."
                    )
            except approval.Invalid as exc:
                raise Invalid(str(exc)) from None
            except WorkTaskError as exc:
                raise Invalid(f"{label}proposal.bot_id：{exc.message}") from None
            except ValueError:
                raise Invalid(
                    f"{label}proposal.bot_id 要是 AI 员工的 id，先用 find_assignees 查"
                ) from None
            plan = {"proposal": proposal} if proposal else {"human_only": only}
        due_at = None
        if item.get("due_at") and kind in ("todo", "ai", "decide"):
            try:
                due_at = datetime.fromisoformat(str(item["due_at"]))
            except ValueError:
                raise Invalid(f"aftercare 第 {i} 条的 due_at 要是带时区的 ISO 8601 时间") from None
            if due_at.tzinfo is None:
                raise Invalid(f"aftercare 第 {i} 条的 due_at 要带时区")
        items.append(
            {
                "kind": kind,
                "to_id": str(to_id),
                "to_name": to_name,
                "text": text,
                **plan,
                **({"due_at": due_at.isoformat()} if due_at else {}),
            }
        )
    if len({x["to_id"] for x in items if x["kind"] == "check"}) > 1:
        raise Invalid("验收只能交给一个人：check 只写一位")
    return items


def check_of(items: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((x for x in items if x["kind"] == "check"), None)


def to_check(row: WorkTask, item: dict[str, Any], result: str) -> None:
    """交给写明的人验收：不直接完成，「通过 / 退回」，`AUTO_PASS_AFTER` 没回就自动通过。"""
    reviewer = uuid.UUID(item["to_id"])
    row.reviewer_user_id = reviewer
    row.status, row.waiting_on, row.closed_at = "review", None, None
    row.summary = clip(result, SUMMARY_MAX)
    row.ask = make_ask(
        kind="review",
        to_user_id=reviewer,
        question=clip(f"请验收：{item['text']}", TEXT_MAX),
        why=f"结果：{row.summary}",
        options=[dict(x) for x in REVIEW_OPTIONS],
    )
    row.ask["auto_pass_at"] = (now() + AUTO_PASS_AFTER).isoformat()


def _key(item: dict[str, Any]) -> tuple[str, str, str]:
    return item["kind"], item["to_id"], item["text"]


async def routed(session: AsyncSession, row: WorkTask) -> list[dict[str, Any]]:
    """这件事交付后已经安排下去的（按先后），每条带上建成的任务编号。"""
    out: list[dict[str, Any]] = []
    for event in await session.scalars(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == EVENT_KIND)
        .order_by(WorkTaskEvent.id)
    ):
        out.append(dict(event.agent_detail or {}))
    return out


async def route(
    session: AsyncSession,
    row: WorkTask,
    items: list[dict[str, Any]],
    *,
    bot: Bot,
    result: str,
    base_url: str,
) -> None:
    """交付那一刻把安排分流出去（验收已在 `to_check` 处理，这里只记一笔）。"""
    done = {_key(x) for x in await routed(session, row)}
    for item in items:
        if _key(item) in done:
            continue
        code = ""
        if item["kind"] == "todo":
            code = (await _todo(session, row, item, bot, result, base_url)).code
        elif item["kind"] == "ai":
            code = (await _ai(session, row, item, result)).code
        elif item["kind"] == "decide":
            code = (await _decide(session, row, item, bot, result)).code
        elif item["kind"] == "notice":
            await _notice(session, row, item, bot)
        who = item["to_name"]
        line = f"{LABELS[item['kind']]}：{who} {clip(item['text'], 50)}"
        add_event(
            session,
            row,
            kind=EVENT_KIND,
            actor_type="bot",
            actor_id=str(bot.id),
            human_text=f"{line}（{code}）" if code else line,
            detail={**item, "code": code},
        )
        if code:
            row.related_codes = [*(row.related_codes or []), code]


async def led_origin(session: AsyncSession, row: WorkTask) -> WorkTask | None:
    """这件事是从哪件由调度员经手的事安排下来的（隔了几层也算），没有返回 None。"""
    code = row.code
    for _ in range(ORIGIN_DEPTH):
        created = await session.scalar(
            select(WorkTaskEvent)
            .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
            .where(WorkTask.code == code, WorkTaskEvent.kind == "created")
            .order_by(WorkTaskEvent.id)
            .limit(1)
        )
        code = str(((created.agent_detail or {}) if created else {}).get("from") or "")
        source: WorkTask | None = await session.scalar(
            select(WorkTask).where(WorkTask.code == code)
        )
        if source is None:
            return None
        if source.dispatcher_bot_id is not None:
            return source
    return None


def _due(item: dict[str, Any]) -> datetime:
    raw = item.get("due_at")
    return datetime.fromisoformat(raw) if raw else now() + DEFAULT_DUE


def _new(row: WorkTask, item: dict[str, Any], *, brief: str) -> WorkTask:
    """另起的一件事：顶层任务，代表人、发起人沿用原来那件事的代表人，互相记为相关任务。"""
    principal = row.principal_user_id
    return WorkTask(
        title=clip(item["text"], TITLE_MAX),
        summary=clip(item["text"], SUMMARY_MAX),
        brief=brief,
        status="todo",
        source="agent",
        requester_user_id=principal,
        requester_name=row.requester_name,
        principal_user_id=principal,
        related_codes=[row.code],
        review_required=False,
        priority=row.priority,
        due_at=_due(item),
    )


def _background(row: WorkTask, result: str) -> str:
    return f"来自 {row.code}「{row.title}」交付后的安排。{row.code} 的结果：{result}"


async def _todo(
    session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot, result: str, base_url: str
) -> WorkTask:
    person = uuid.UUID(item["to_id"])
    task = _new(row, item, brief=f"{item['text']}\n\n{_background(row, result)}")
    task.assignee_user_id, task.start_mode = person, "manual"
    # 「交给 AI 试试」优先交回安排它的这位员工。
    task.origin_bot_id = bot.id
    session.add(task)
    await session.flush()
    task.root_id = task.id
    task.ask = await hand_card(
        session,
        task,
        person,
        bot.name,
        proposal=item.get("proposal"),
        human_only=str(item.get("human_only") or ""),
    )
    add_event(
        session,
        task,
        kind="created",
        actor_type="bot",
        actor_id=str(bot.id),
        human_text=f"{bot.name}在 {row.code} 交付时交给{item['to_name']}",
        detail={"brief": task.brief, "from": row.code},
    )
    await cards.sync(
        session, task, before_ask=None, before_status="", actor_id=None, base_url=base_url
    )
    return task


async def _ai(session: AsyncSession, row: WorkTask, item: dict[str, Any], result: str) -> WorkTask:
    """派给那位员工、等代表人叫它开工：进代表人的「待我处理」，到期提醒他。"""
    task = _new(row, item, brief=f"{item['text']}\n\n{_background(row, result)}")
    task.assignee_bot_id, task.start_mode = uuid.UUID(item["to_id"]), "manual"
    session.add(task)
    await session.flush()
    task.root_id = task.id
    add_event(
        session,
        task,
        kind="created",
        actor_type="system",
        actor_id=None,
        human_text=f"{row.code} 交付时安排给{item['to_name']}，等叫开工",
        detail={"brief": task.brief, "from": row.code},
    )
    return task


async def _decide(
    session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot, result: str
) -> WorkTask:
    """交回交付的员工另起一件事：它问这个人、按答复办。群里发起的照样回到那个群。"""
    brief = (
        f"[拍板] 请{item['to_name']}定：{item['text']}\n"
        f"先用 ask_human 问他（to_user_id={item['to_id']}），选项写清各自的后果；"
        "按他的答复办：要做就照常推进（自己做或拆给合适的员工），不用做就用 submit_result "
        "交付并写明他的决定。\n\n"
        f"{_background(row, result)}"
    )
    task = _new(row, item, brief=brief)
    task.title = clip(f"定：{item['text']}", TITLE_MAX)
    task.assignee_bot_id, task.start_mode = bot.id, "auto"
    task.platform, task.chat_id = row.platform, row.chat_id
    task.dispatcher_bot_id, task.tracked = row.dispatcher_bot_id, row.tracked
    task.owners, task.principal_pinned = row.owners, row.principal_pinned
    session.add(task)
    await session.flush()
    task.root_id = task.id
    add_event(
        session,
        task,
        kind="created",
        actor_type="bot",
        actor_id=str(bot.id),
        human_text=f"{row.code} 交付时留下：请{item['to_name']}定",
        detail={"brief": brief, "from": row.code},
    )
    await execute.start(
        session,
        task,
        bot=bot,
        trigger=EVENT_KIND,
        triggered_by={"bot": bot.name, "from": row.code},
    )
    return task


async def _notice(session: AsyncSession, row: WorkTask, item: dict[str, Any], bot: Bot) -> None:
    """群里发起的事：在完成卡下面 @ 他说一声。别的事只记在任务上（完成通知会发给代表人）。"""
    if not progress.group_root(row):
        return
    pid = await feishu_user_id(session, uuid.UUID(item["to_id"]))
    if not pid:
        return
    digest = hashlib.sha1(item["text"].encode()).hexdigest()[:12]
    await session.flush()
    card = await progress.current_card(session, row)
    message_id = (card.payload or {}).get("_feishu_message_id") if card is not None else None
    await outbox.add(
        session,
        bot_id=progress.sender_id(row) or bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:aftercare:{item['to_id']}:{digest}",
        target={"chat_id": row.chat_id, **({"message_id": message_id} if message_id else {})},
        payload={"markdown": f"知会：{item['text']}", "_mention_user_id": pid},
    )


async def view(session: AsyncSession, row: WorkTask) -> list[dict[str, Any]]:
    """任务页和群卡片上列的「交付后的安排」：每条带上建成的任务现在怎样了。"""
    items = await routed(session, row)
    codes = [x["code"] for x in items if x.get("code")]
    states = (
        {
            t.code: t.status
            for t in await session.scalars(select(WorkTask).where(WorkTask.code.in_(codes)))
        }
        if codes
        else {}
    )
    return [
        {
            "kind": x.get("kind") or "",
            "to_name": x.get("to_name") or "",
            "text": x.get("text") or "",
            "code": x.get("code") or "",
            # 验收就是这件事本身：跟着它走；其余看建成的那件事。
            "status": row.status
            if x.get("kind") == "check"
            else states.get(x.get("code") or "", ""),
        }
        for x in items
    ]


STATUS_TEXT = {
    "todo": "待开始",
    "in_progress": "在办",
    "waiting": "等人",
    "review": "待验收",
    "done": "已办完",
    "cancelled": "已取消",
}


def lines(items: list[dict[str, Any]], base_url: str) -> list[str]:
    """群卡片上「交付后的安排」：一条一行，建成任务的带链接和现在的状态。"""
    out = []
    for x in items:
        text = f"{LABELS.get(x['kind'], '')}：{x['to_name']} {clip(x['text'], 50)}"
        if x["code"]:
            url = f"{base_url.rstrip('/')}/work-tasks/{x['code']}"
            state = STATUS_TEXT.get(x["status"], "")
            text += f"（[{x['code']}]({url})" + (f" {state}）" if state else "）")
        out.append(f"- {text}")
    return out
