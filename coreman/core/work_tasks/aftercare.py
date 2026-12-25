"""交付后的安排：办完一件事时还要人（或别的员工）接着做的，交付那一刻就分流到现成的机制里。

以前交付时写的是一张「还要人处理的事」清单：没有负责人、不进「待我处理」、没有截止和提醒，
卡片刷上去就没人再看，几乎没人去勾。现在每一条都要写明类型和对象，平台按类型处理：

- check（验收）：这件事停在待验收（「通过 / 退回」），没人回到期自动通过（见 review_pass）；
- decide（拍板）：另起一件事交回交付的员工，由它问这个人、按他的答复办；
- todo（人去办）：建成派给他的任务，有截止，进他的「待我处理」，到期照常提醒；写了 proposal 的
  他点同意就由 AI 员工去做，只能由人动手的写 human_only（见 by_hand）；
- ai（AI 员工接着做）：建成派给那位员工的任务，列在验收卡上，点「通过，后续一起开工」就开始；
  不用验收的在交付结果卡上点「全部开工」（见 `offer`、`start_all`），以点的人的身份做。原来那件事
  由调度员牵头的，交回 PR 时转给调度员推到上线（见 `led_origin`）；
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
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import Bot, User, WorkTask, WorkTaskEvent
from coreman.core.work_tasks import approval, by_hand, cards, execute, progress
from coreman.core.work_tasks.service import (
    PASS_ONLY,
    REVIEW_OPTIONS,
    SUMMARY_MAX,
    TITLE_MAX,
    WorkTaskError,
    add_event,
    can_manage,
    clip,
    hand_card,
    human_event,
    make_ask,
    name_of,
    now,
    review_times,
    usable_bot,
)

KINDS = ("check", "decide", "todo", "ai", "notice")
LABELS = {"check": "验收", "decide": "拍板", "todo": "待办", "ai": "AI 接着做", "notice": "知会"}
ITEMS_MAX = 5
TEXT_MAX = 80
# 待办、AI 接着做、拍板没写截止时默认几天后到期（到期前一天、超期各提醒一次，见 due）。
# AI 接着做的等人点了才开工：从开工那天算起，没开工的不催。
DEFAULT_DUE = timedelta(days=3)
DUE_DAYS = "due_days"
EVENT_KIND = "aftercare"
# 「全部开工」按钮的回调；点了之后记在经过里的那一条。
START_EVENT = "work_task_follow"
STARTED = "follow_started"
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
    """交给写明的人验收：不直接完成，「通过 / 退回」，没人回到期自动通过。"""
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
    row.ask |= review_times()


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
            # follow：点一下就开工的（见 `unstarted`）。以前安排的没有这个记号，不会被带着开工。
            detail={**item, "code": code, **({"follow": True} if item["kind"] == "ai" else {})},
        )
        if code:
            row.related_codes = [*(row.related_codes or []), code]
    await offer(session, row)


async def unstarted(
    session: AsyncSession, row: WorkTask, *, lock: bool = False
) -> list[tuple[WorkTask, dict[str, Any]]]:
    """交付后安排给 AI 员工、还没开工的事，和安排时写的那一条。"""
    await session.flush()
    planned = {x["code"]: x for x in await routed(session, row) if x.get("follow")}
    if not planned:
        return []
    found = (
        select(WorkTask)
        .where(
            WorkTask.code.in_(planned),
            WorkTask.status == "todo",
            WorkTask.claimed_at.is_(None),
            WorkTask.assignee_bot_id.is_not(None),
        )
        .order_by(WorkTask.id)
    )
    if lock:
        found = found.with_for_update().execution_options(populate_existing=True)
    return [(task, planned[task.code]) for task in await session.scalars(found)]


async def offer(session: AsyncSession, row: WorkTask) -> None:
    """在等验收、后面有安排给 AI 员工的事：列在验收卡上，点通过时一起开工（也可以先不做）。"""
    ask = row.ask or {}
    if row.status != "review" or ask.get("kind") != "review":
        return
    if left := await unstarted(session, row):
        row.ask = {
            **ask,
            "follow": [
                {"code": task.code, "to_name": item["to_name"], "text": item["text"]}
                for task, item in left
            ],
        }


async def offered(session: AsyncSession, row: WorkTask) -> list[WorkTask]:
    """交付结果卡上「全部开工」管的那几件：办完了、还没开工的。验收时选了「后续先不做」的不再问。"""
    if row.status != "done" or not (left := await unstarted(session, row)):
        return []
    return [] if await _declined(session, row) else [task for task, _ in left]


async def _declined(session: AsyncSession, row: WorkTask) -> bool:
    """验收时选了「后续先不做」。"""
    passed = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "review_pass")
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    return (passed or {}).get("chosen") == PASS_ONLY["key"]


async def start_all(
    session: AsyncSession, row: WorkTask, user: User, codes: list[str] | None = None
) -> str:
    """安排给 AI 员工的事一起开工，以 `user` 的身份做；`codes` 只开这几件（他在卡上看到的）。
    返回说了什么：开了哪几件、哪几件没开成和为什么。没开成的照样留着等人叫。

    只是开工：要合并、发布的，到时照常发合并卡、发布卡请放行人点。"""
    started, failed = [], []
    for task, _ in await unstarted(session, row, lock=True):
        if codes is not None and task.code not in codes:
            continue
        why = await execute.start_now(session, task, user)
        if why:
            failed.append(f"{task.code}（{why}）")
        else:
            started.append(task.code)
    said = []
    if started:
        said.append(f"后续一起开工：{'、'.join(started)}")
    if failed:
        said.append(f"没开成：{'、'.join(failed)}")
    line = "；".join(said)
    if line:
        human_event(
            session,
            row,
            user,
            STARTED,
            f"{name_of(user)}：{line}",
            {"started": started, "failed": failed},
        )
    return line


def follow_elements(ask: dict[str, Any]) -> list[dict[str, Any]]:
    """验收卡上列出点「通过」会一起开工的事。"""
    if not ask.get("follow"):
        return []
    lines = [
        f"- {escape_markdown(x['to_name'])}：{escape_markdown(x['text'])}（{x['code']}）"
        for x in ask["follow"]
    ]
    note = "以你的身份做；要合并、上线的，到时另发卡请放行的人点"
    return [
        {
            "tag": "markdown",
            "content": "\n".join(
                ["**通过后 AI 接着做**", *lines, f"<font color='grey'>{note}</font>"]
            ),
        }
    ]


def start_button(row: WorkTask, count: int) -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": f"全部开工（{count} 件）"},
        "type": "primary",
        "behaviors": [
            {
                "type": "callback",
                "value": {
                    "task_id": cards.card_task_id(row),
                    "event_key": START_EVENT,
                    "level": "start",
                },
            }
        ],
    }


async def result_card(
    session: AsyncSession, row: WorkTask, line: str, base_url: str, user: User
) -> dict[str, Any]:
    """发给 `user` 的交付结果卡：后面有安排给 AI 员工、还没开工的，他能管这件事就带「全部开工」。"""
    card = cards.result_card(row, line, base_url)
    if can_manage(row, user) and (left := await offered(session, row)):
        listed = "\n".join(f"- {task.code} {escape_markdown(task.title)}" for task in left)
        card["task_id"] = cards.card_task_id(row)
        card["body"]["elements"] += [
            {"tag": "markdown", "content": f"**安排给 AI 接着做的**\n{listed}"},
            start_button(row, len(left)),
        ]
    return card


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
    """派给那位员工、等人叫它开工：进代表人的「待我处理」，写了截止的到期提醒他。"""
    brief = (
        f"{item['text']}\n\n{_background(row, result)}\n"
        "叫你开工不算同意合并、发布：要合并、发布的，照常走合并卡、发布卡。"
    )
    task = _new(row, item, brief=brief)
    task.assignee_bot_id, task.start_mode = uuid.UUID(item["to_id"]), "manual"
    if not item.get("due_at"):
        task.due_at = None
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
        detail={
            "brief": task.brief,
            "from": row.code,
            **({} if item.get("due_at") else {DUE_DAYS: DEFAULT_DUE.days}),
        },
    )
    return task


async def _made_from(session: AsyncSession, row: WorkTask) -> dict[str, Any]:
    created = await session.scalar(
        select(WorkTaskEvent.agent_detail)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "created")
        .order_by(WorkTaskEvent.id)
        .limit(1)
    )
    return created or {}


async def due_from_start(session: AsyncSession, row: WorkTask) -> None:
    """第一次开工：安排时没写截止的，从现在起算。"""
    if row.due_at is None and (days := (await _made_from(session, row)).get(DUE_DAYS)):
        row.due_at = now() + timedelta(days=days)


async def not_yet(session: AsyncSession, row: WorkTask) -> str:
    """安排给 AI、还没开工的这件要不要催他：原来那件还在等验收（点「通过」才一起开工）是 wait，
    他选了「后续先不做」是 declined，其余是空串。"""
    code = str((await _made_from(session, row)).get("from") or "")
    source = await session.scalar(select(WorkTask).where(WorkTask.code == code)) if code else None
    if source is None or row.code not in {
        x["code"] for x in await routed(session, source) if x["kind"] == "ai"
    }:
        return ""
    if source.status == "review":
        return "wait"
    return "declined" if source.status == "done" and await _declined(session, source) else ""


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
