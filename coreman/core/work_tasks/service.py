"""任务平台的操作：建、指派与转交、接受、回答待选择事项、评论、交付、验收、取消、重开。

两条线（spec §3）：每个动作写一条事件，`human_text` 是给人看的一行，`agent_detail` 是给 Agent
看的全部细节。人话线上的字段有长度上限，超了直接拒绝，不替人截断。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from coreman.core.api_tasks.service import allowed_to_use
from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    WORK_TASK_PRIORITIES,
    Bot,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskWatcher,
)
from coreman.core.work_tasks import gate, unsettled

TITLE_MAX = 30
SUMMARY_MAX = 60
LINE_MAX = 80
REASON_MAX = 200
COMMENT_MAX = 4000
BRIEF_MAX = 20000
ANSWER_MAX = 2000
MANAGER_ROLES = ("ai_committee", "platform_admin")
# 人类执行人「待我处理」里算还在手上的状态。
HELD = ("todo", "in_progress", "waiting")
# 从哪里答的：管理台页面、飞书卡片、GitHub 上批准、命令行或令牌（api）。
Channel = Literal["web", "feishu", "github", "api"]


class WorkTaskError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Assignee:
    kind: Literal["human", "bot"]
    id: uuid.UUID


def now() -> datetime:
    return datetime.now(UTC)


def clip(text: str, limit: int = LINE_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_MD_LEAD = re.compile(r"^\s*(#{1,6}|>+|[-*+]|\d+[.)])\s+")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_MARK = re.compile(r"\*\*|__|~~|`+")


def plain_line(text: str) -> str:
    """给人看的一句话里不留 Markdown 记号：AI 的回复原文常带加粗、标题、列表符号和链接。"""
    lines = [_MD_LEAD.sub("", line) for line in text.splitlines() if line.strip()]
    return _MD_MARK.sub("", _MD_LINK.sub(r"\1", " ".join(lines)))


def name_of(user: User | None) -> str:
    if user is None:
        return "已删除的成员"
    return user.display_name or user.login_name or ""


def _require(value: str, field: str, limit: int, *, required: bool = True) -> str:
    value = value.strip()
    if required and not value:
        raise WorkTaskError(422, f"{field}不能为空")
    if len(value) > limit:
        raise WorkTaskError(422, f"{field}最多 {limit} 字，请写得更精炼")
    return value


def add_event(
    session: AsyncSession,
    row: WorkTask,
    *,
    kind: str,
    actor_type: str,
    actor_id: str | None,
    human_text: str = "",
    detail: dict[str, Any] | None = None,
    chat_task_id: int | None = None,
) -> WorkTaskEvent:
    row.updated_at = now()
    event = WorkTaskEvent(
        work_task_id=row.id,
        kind=kind,
        actor_type=actor_type,
        actor_id=actor_id,
        human_text=clip(human_text) if human_text else "",
        agent_detail=detail or {},
        chat_task_id=chat_task_id,
    )
    session.add(event)
    return event


def human_event(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    kind: str,
    human_text: str,
    detail: dict[str, Any] | None = None,
) -> WorkTaskEvent:
    return add_event(
        session,
        row,
        kind=kind,
        actor_type="human",
        actor_id=str(user.id),
        human_text=human_text,
        detail=detail,
    )


def can_manage(row: WorkTask, user: User) -> bool:
    """发起人、代表人、执行人、验收人和管理员（MANAGER_ROLES）能改；其他成员只能评论和关注。"""
    return user.role in MANAGER_ROLES or user.id in {
        row.requester_user_id,
        row.principal_user_id,
        row.assignee_user_id,
        row.reviewer_user_id,
    }


def _manage(row: WorkTask, user: User) -> None:
    if row.origin_ref:
        # 镜像的账本记录（API 任务、求助）：在原处处理，这里只能看、评论、关注。
        raise WorkTaskError(409, "这是自动记下的记录，请在原处处理")
    if not can_manage(row, user):
        raise WorkTaskError(403, "只有发起人、代表人、执行人、验收人或管理员能这样做")


def _open(row: WorkTask) -> None:
    if row.status in ("shadow", "done", "cancelled"):
        raise WorkTaskError(409, "任务已结束，先重开再操作")


async def active_user(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None or user.status != "active":
        raise WorkTaskError(422, "这位成员不存在或未启用")
    return user


async def usable_bot(session: AsyncSession, bot_id: uuid.UUID, principal_id: uuid.UUID) -> Bot:
    """能接任务的 AI 员工：启用的飞书员工、不是个人助理、代表人能用它。"""
    bot = await session.get(Bot, bot_id)
    if bot is None:
        raise WorkTaskError(422, "AI 员工不存在")
    if not bot.enabled:
        raise WorkTaskError(422, f"「{bot.name}」已停用")
    if bot.platform != "feishu":
        raise WorkTaskError(422, "目前只有飞书 AI 员工能接任务")
    if is_assistant(bot):
        raise WorkTaskError(422, "个人助理不接任务")
    if not await allowed_to_use(session, bot, principal_id):
        raise WorkTaskError(403, f"代表人不在「{bot.name}」的可用名单里")
    return bot


async def assignee_name(session: AsyncSession, row: WorkTask) -> str:
    if row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        return bot.name if bot else "已删除的员工"
    if row.assignee_user_id:
        return name_of(await session.get(User, row.assignee_user_id))
    return "未指派"


# ---- 待选择事项 ----------------------------------------------------------------------------

# 每个待选择事项最后都有「其他」：人可以写自己的话（spec §3.4）。
OTHER = "other"
ACCEPT_OPTIONS = [{"key": "accept", "label": "接受"}, {"key": "decline", "label": "拒绝"}]
# 写了方案（见 approval）的事：点同意就由方案里的 AI 员工以他的身份去做。
DELEGATE = "delegate"
APPROVE = "approve"
SELF = "self"
_DECLINE = {"key": "decline", "label": "不同意"}
DELEGATE_OPTIONS = [
    {"key": DELEGATE, "label": "同意，交给 AI 做"},
    {"key": "accept", "label": "我自己做"},
    _DECLINE,
]
APPROVE_OPTIONS = [
    {"key": APPROVE, "label": "同意，交给 AI 做"},
    {"key": SELF, "label": "我自己做"},
    _DECLINE,
]
REVIEW_OPTIONS = [{"key": "pass", "label": "通过"}, {"key": "reject", "label": "退回"}]
# 问题卡上的「该问别人」：被问的人觉得不该由他定，点一下交回提问的员工按群公告改问别人。
FORWARD = {"key": "forward", "label": "该问别人"}
# 验收卡（ask 里有 acceptance）的选项：点了由平台记验收通过；不通过的写在「有问题」里。
ACCEPTED = {"key": "accepted", "label": "验收通过"}
# 这些选项要写一句理由。
NEEDS_TEXT = {"decline", "reject", OTHER, "again"}
# 这些选项要选交给谁：被派的人「转给别人」（只能是同事），提出人「改派」（同事或 AI 员工）。
TRANSFER = {"key": "transfer", "label": "转给别人"}
REASSIGN = {"key": "reassign", "label": "改派"}
NEEDS_ASSIGNEE = {"transfer", "reassign"}
# 被派的人没接（returned）或有话要问（asked）：事情转到提出人手上，由他定下一步。
OWNER_KINDS = ("returned", "asked")
# 一次问好几条待定问题（ask 里有 items）：每条点一个选项、可写备注，一起提交。
ITEMS = "items"
ITEMS_OPTION = {"key": ITEMS, "label": "提交逐条答复"}
ITEMS_MAX = 15
ITEM_OPTIONS_MAX = 4
ITEM_NOTE_MAX = 300


def is_notice(row: WorkTask) -> bool:
    """牵头的调度员先定下、发给他看的事（ask_human 只有 settled）：不等他答，他还能改。"""
    return bool((row.ask or {}).get("notice"))


def too_late(top: WorkTask | None) -> str:
    """先定下的事现在还改不改得了，看它所属的整件事：空是还能改，否则是给他看的原因。"""
    if top is None or top.status not in WORK_TASK_OPEN:
        return "这件事已经结束，改不了了"
    if top.status == "review":
        return "这件事已经交付、在等验收：要改的请在验收时退回，写清怎么改"
    return ""


def awaited(ask: dict[str, Any] | None) -> str:
    """在等被问的人做什么。"""
    return "验收" if (ask or {}).get("acceptance") is not None else "回答"


def items_answer(
    ask: dict[str, Any], picks: dict[str, str] | None, notes: dict[str, str] | None
) -> tuple[str, list[dict[str, Any]], int]:
    """逐条答复：没选的按推荐。返回交回 AI 员工的那段话、每条的结果、没按推荐的条数。"""
    picks, notes = picks or {}, notes or {}
    lines: list[str] = []
    out: list[dict[str, Any]] = []
    changed = 0
    for n, item in enumerate(ask.get("items") or [], start=1):
        labels = {o["key"]: o["label"] for o in item["options"]}
        chosen = str(picks.get(item["key"]) or item.get("recommended") or "")
        if chosen not in labels:
            raise WorkTaskError(422, f"第 {n} 条还没选")
        note = " ".join(str(notes.get(item["key"]) or "").split())
        if len(note) > ITEM_NOTE_MAX:
            raise WorkTaskError(422, f"第 {n} 条的备注最多 {ITEM_NOTE_MAX} 字")
        recommended = item.get("recommended") or ""
        if recommended and chosen != recommended:
            changed += 1
            mark = f"（没按推荐，推荐是「{labels[recommended]}」）"
        else:
            mark = "（推荐）" if recommended else ""
        lines.append(
            f"{n}. {item['question']}：{labels[chosen]}{mark}" + (f"；备注：{note}" if note else "")
        )
        out.append(
            {
                "question": item["question"],
                "chosen": labels[chosen],
                "recommended": bool(recommended and chosen == recommended),
                "note": note,
            }
        )
    return "\n".join(lines), out, changed


def make_ask(
    *,
    kind: str,
    to_user_id: uuid.UUID,
    question: str,
    options: list[dict[str, str]],
    why: str = "",
    other: bool = True,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "kind": kind,
        "to_user_id": str(to_user_id),
        "question": question,
        "why": why,
        "options": options,
        "other": other,
        "created_at": now().isoformat(),
    }


def _plan_of(row: WorkTask) -> dict[str, Any]:
    """派给人时写的方案（或只能由人做的原因）：转给别人、退回再问时跟着走。

    请人批准、卡住时写的只是其中一步，改派整件事时不带。"""
    ask = row.ask or {}
    if ask.get("kind") not in ("accept", *OWNER_KINDS):
        return {}
    return {key: ask[key] for key in ("proposal", "human_only") if ask.get(key)}


def ask_accept(
    row: WorkTask,
    to_user_id: uuid.UUID,
    by_name: str,
    said: str = "",
    *,
    proposal: dict[str, str] | None = None,
    human_only: str = "",
) -> dict[str, Any]:
    """`said`：交给他的人附的话，写在问题下面。`proposal`、`human_only` 见 approval，不给时
    沿用这件事上一个问题里的。"""
    plan = _plan_of(row)
    if proposal:
        plan = {"proposal": proposal}
    elif human_only:
        plan = {"human_only": human_only}
    proposed = plan.get("proposal")
    ask = make_ask(
        kind="accept",
        to_user_id=to_user_id,
        question=clip(
            f"{clip(by_name, 12)}请你批准「{clip(row.title, TITLE_MAX)}」："
            f"同意后由{clip(proposed['bot_name'], 12)}以你的身份去做"
            if proposed
            else f"{by_name}把「{row.title}」交给你，接不接？",
            # 执行人和身份写在句尾，不能被截掉。
            LINE_MAX if proposed else SUMMARY_MAX,
        ),
        options=DELEGATE_OPTIONS if proposed else ACCEPT_OPTIONS,
    )
    ask.update(plan)
    return {**ask, "said": clip(f"{by_name}：{said}", ANSWER_MAX)} if said else ask


def ask_approve(
    row: WorkTask,
    to_user_id: uuid.UUID,
    question: str,
    *,
    proposal: dict[str, str] | None = None,
    context: str = "",
) -> None:
    """AI 员工做之前要人批准：停下等他，点了同意它接着做。没有 `proposal` 时是它只在回复里写了
    要确认什么（见 approval.question_in），原话放在背景里。"""
    row.closed_at = None
    # 不跟进的事也要跟进了：在群里出编号和卡片，等的人收到提醒。
    row.tracked = True
    row.ask = {
        **make_ask(
            kind="approve",
            to_user_id=to_user_id,
            question=clip(f"请你批准：{question}", ANSWER_MAX),
            options=APPROVE_OPTIONS,
        ),
        "action": question,
        "holds": True,
        **({"proposal": proposal} if proposal else {}),
        **({"context": context} if context else {}),
    }
    wait_on_ask(row)


# `waiting_on` 里先收着的、原来在等的那些（见 waits）。
KEPT = "kept"


def _kept(row: WorkTask) -> dict[str, Any]:
    kept = (row.waiting_on or {}).get(KEPT)
    return {KEPT: kept} if kept else {}


def wait_on_ask(row: WorkTask) -> None:
    """停在等人回答那张批准卡（见 holds）：请批准时、暂停后继续、有人补充之后都按卡片写。
    原来在等的 CI 这些照旧收着，他答复之后接着等。"""
    ask = row.ask or {}
    said = (
        f"等确认：{ask['action']}" if ask["kind"] == "approve" else f"等他自己做完：{ask['reason']}"
    )
    row.status = "waiting"
    row.waiting_on = {
        "kind": "human",
        "user_id": ask["to_user_id"],
        "human_text": clip(said, STUCK_TEXT_MAX),
        **_kept(row),
    }


def bot_subtask(row: WorkTask) -> bool:
    """AI 员工拆出来派给人的子任务：没接或写了话都交回上级的 AI 员工安排，不找提出人。"""
    return row.requester_bot_id is not None and row.parent_id is not None


def options_of(row: WorkTask, ask: dict[str, Any]) -> list[dict[str, str]]:
    """问题的选项。要不要接时多一个「转给别人」（改动之前发出的问题也有）。"""
    options: list[dict[str, str]] = ask["options"]
    if ask.get("kind") == "accept" and not bot_subtask(row):
        return [*options[:-1], TRANSFER, options[-1]]
    return options


def other_label(row: WorkTask, ask: dict[str, Any]) -> str:
    if ask.get("acceptance") is not None:
        return "有问题"
    return "有话要问" if ask.get("kind") == "accept" and not bot_subtask(row) else "其他"


async def owner_of(session: AsyncSession, row: WorkTask) -> User | None:
    """被派的人没接时由谁定下一步：提出人；AI 员工建的、或提出人已停用时是代表人。"""
    for user_id in (row.requester_user_id, row.principal_user_id):
        user = await session.get(User, user_id) if user_id else None
        if user is not None and user.status == "active":
            return user
    return None


def ask_owner(row: WorkTask, owner: User, person: User, kind: str, text: str) -> None:
    """`person` 没接（returned）或有话要问（asked）：转到提出人手上，问他接下来怎么办。"""
    name = name_of(person)
    if kind == "returned":
        question, line = f"{name}没接「{row.title}」，接下来怎么办？", f"{name}没接：{text}"
        row.assignee_user_id = None
    else:
        question, line = f"{name}对「{row.title}」有话要问", f"{name}问：{text}"
    options = [REASSIGN, {"key": SELF, "label": "我自己做"}, {"key": "cancel", "label": "取消任务"}]
    if owner.id != person.id:
        label = "再问一次" if kind == "returned" else "回复"
        options.insert(0, {"key": "again", "label": label})
    ask = make_ask(
        kind=kind,
        to_user_id=owner.id,
        question=clip(question, SUMMARY_MAX),
        options=options,
        other=False,
    )
    row.ask = {**ask, **_plan_of(row), "said": f"{name}：{text}", "person_id": str(person.id)}
    row.status = "waiting"
    row.waiting_on = {
        "kind": "human",
        "user_id": str(owner.id),
        "human_text": clip(line, SUMMARY_MAX),
    }


def ask_review(row: WorkTask, to_user_id: uuid.UUID, result: str) -> dict[str, Any]:
    return make_ask(
        kind="review",
        to_user_id=to_user_id,
        question=clip(f"「{row.title}」已交付：{result}。通过吗？", SUMMARY_MAX),
        options=REVIEW_OPTIONS,
    )


# 讨论结论确认卡（agent_tools.propose_plan）的背景开头：交回调度员时带上确认的是哪版结论。
PLAN_BRIEF_PREFIX = "[问题]\n讨论结论："


def can_answer(row: WorkTask, user: User) -> bool:
    """被问的人自己、仓库放行名单里的人、合并前能拍板的负责人，或代表人、管理员代答。"""
    return bool(row.ask) and (
        user.id == ask_to(row)
        or gate.may_approve(row.ask, user.id)
        or gate.may_decide(row.ask, user.id)
        or user.id == row.principal_user_id
        or user.role in MANAGER_ROLES
    )


def ask_to(row: WorkTask) -> uuid.UUID | None:
    raw = (row.ask or {}).get("to_user_id")
    return uuid.UUID(raw) if raw else None


def to_review(row: WorkTask, result: str) -> None:
    """交付后进入待验收：问验收人（没指定时问创建人，AI 员工建的问代表人）。"""
    reviewer = row.reviewer_user_id or row.requester_user_id or row.principal_user_id
    if reviewer is None:
        finish(row, result)
        return
    row.reviewer_user_id = reviewer
    row.status, row.waiting_on, row.closed_at = "review", None, None
    row.summary = clip(result, SUMMARY_MAX)
    row.ask = ask_review(row, reviewer, row.summary)


def finish(row: WorkTask, result: str) -> None:
    row.status, row.ask, row.waiting_on, row.closed_at = "done", None, None, now()
    if result:
        row.summary = clip(result, SUMMARY_MAX)


# ---- AI 员工卡住了：交到人手上 ---------------------------------------------------------------

# 处理人点「处理好了」；需求方点「我来处理」或选一位建议人选（key 是 user:<id>）。
# 卡住是要人二选一（如发不发布）时，员工给出选项（key 是 choice:<序号>），卡上不出「处理好了」。
HANDLED = "handled"
CANDIDATE = "user:"
CHOICE = "choice:"
CANDIDATES_MAX = 3
CHOICES_MAX = 4
CHOICE_LABEL_MAX = 20
STUCK_TEXT_MAX = 120


def stuck_owner(row: WorkTask) -> uuid.UUID | None:
    """不清楚谁来处理时回到需求方：建任务的人；AI 员工拆出来的子任务回代表人。"""
    return row.requester_user_id or row.principal_user_id


def ask_handle(
    to_user_id: uuid.UUID,
    reason: str,
    choices: list[str] | None = None,
    human_only: str = "",
) -> dict[str, Any]:
    if choices:
        ask = make_ask(
            kind="handle",
            to_user_id=to_user_id,
            question=clip(f"卡住了：{reason}", LINE_MAX),
            options=[{"key": f"{CHOICE}{i + 1}", "label": c} for i, c in enumerate(choices)],
            why="选一项，或写一句补充，AI 员工会按你的答复接着做",
        )
        return {**ask, "reason": reason, "choices": choices}
    ask = make_ask(
        kind="handle",
        to_user_id=to_user_id,
        question=clip(f"卡住了：{reason}", LINE_MAX),
        options=[{"key": HANDLED, "label": "处理好了"}],
        why="处理好后点「处理好了」，或写一句补充，AI 员工会接着做",
    )
    return {**ask, "reason": reason, **({"human_only": human_only} if human_only else {})}


def ask_self(ask: dict[str, Any], to_user_id: uuid.UUID) -> dict[str, Any]:
    """请他批准的事他要自己做：做完点「做完了」，AI 员工接着做后面的。"""
    action = str(ask["action"])
    mine = make_ask(
        kind="handle",
        to_user_id=to_user_id,
        question=clip(f"你自己做：{action}", ANSWER_MAX),
        options=[{"key": HANDLED, "label": "做完了"}],
        why="做完后点「做完了」，AI 员工会接着做后面的",
    )
    kept = {key: ask[key] for key in ("proposal", "context") if ask.get(key)}
    return {**mine, **kept, "reason": action, "holds": True}


def holds(row: WorkTask) -> bool:
    """停在等人批准、或批准的事他在自己做：答复后执行员工自己接着做，不算有了结果，不交回上级。"""
    return bool((row.ask or {}).get("holds"))


def click_only(row: WorkTask) -> bool:
    """这张卡只认卡片上的点击：批准（点了平台以他的身份去做）、同意合并、同意发布。

    他在群里打字说同意不算；说不同意、要改的可以照他说的办。
    """
    ask = row.ask or {}
    return ask.get("kind") == "approve" or any(ask.get(k) for k in ("proposal", "merge", "release"))


def ask_pick(
    to_user_id: uuid.UUID,
    reason: str,
    people: list[User],
    choices: list[str] | None = None,
    human_only: str = "",
) -> dict[str, Any]:
    options = [{"key": f"{CANDIDATE}{p.id}", "label": clip(name_of(p), 20)} for p in people]
    ask = make_ask(
        kind="pick",
        to_user_id=to_user_id,
        question=clip(f"卡住了：{reason}。谁来处理？", LINE_MAX),
        options=[*options, {"key": SELF, "label": "我来处理"}],
        why="选一位处理人，平台会通知他；也可以直接写补充，AI 员工会接着做",
    )
    return {
        **ask,
        "reason": reason,
        **({"choices": choices} if choices else {}),
        **({"human_only": human_only} if human_only else {}),
    }


def stuck(
    row: WorkTask,
    reason: str,
    *,
    handler: User | None,
    candidates: list[User],
    choices: list[str] | None = None,
    human_only: str = "",
) -> None:
    """AI 员工卡住了，停下来等人：知道谁来处理就交到他手上（发卡片、进他的待我处理）；
    不清楚就回到需求方，附上建议人选让他指定。执行人仍是 AI 员工，人处理好或补了话它接着做。

    AI 员工拆出来的子任务不发卡：结果交回上级员工，由它决定找谁。
    """
    subtask = row.requester_bot_id is not None
    owner = handler.id if handler is not None and not subtask else stuck_owner(row)
    row.status, row.closed_at = "waiting", None
    row.waiting_on = {
        "kind": "human",
        "user_id": str(owner) if owner else None,
        "human_text": f"卡住了：{reason}"[:STUCK_TEXT_MAX],
    }
    if owner is None or subtask:
        row.ask = None
    elif handler is None and candidates:
        row.ask = ask_pick(owner, reason, candidates[:CANDIDATES_MAX], choices, human_only)
    else:
        row.ask = ask_handle(owner, reason, choices, human_only)


# ---- 建与指派 ------------------------------------------------------------------------------


async def create(
    session: AsyncSession,
    user: User,
    *,
    title: str,
    summary: str = "",
    brief: str = "",
    assignee: Assignee | None = None,
    reviewer_user_id: uuid.UUID | None = None,
    review_required: bool | None = None,
    priority: str = "normal",
    due_at: datetime | None = None,
    source: str = "web",
    origin_bot_id: uuid.UUID | None = None,
    via: str = "",
) -> WorkTask:
    """人建任务（网页上，或在 AI 员工私聊里确认建立）：建的人就是发起人和代表人。

    `via`：业务系统以这个人的名义建的，写明是哪个系统。"""
    title = _require(title, "标题", TITLE_MAX)
    summary = _require(summary, "一句话说明", SUMMARY_MAX, required=False)
    brief = _require(brief, "背景与要求", BRIEF_MAX, required=False)
    if priority not in WORK_TASK_PRIORITIES:
        raise WorkTaskError(422, "优先级只能是 normal、high、urgent")
    if reviewer_user_id is not None:
        await active_user(session, reviewer_user_id)
    row = WorkTask(
        title=title,
        summary=summary,
        brief=brief,
        status="todo",
        source=source,
        origin_bot_id=origin_bot_id,
        requester_user_id=user.id,
        requester_name=name_of(user),
        principal_user_id=user.id,
        reviewer_user_id=reviewer_user_id,
        review_required=bool(review_required) or reviewer_user_id is not None,
        priority=priority,
        due_at=due_at,
        start_mode="manual",
    )
    session.add(row)
    await session.flush()
    row.root_id = row.id
    made = f"{via}以{name_of(user)}的名义建了任务" if via else f"{name_of(user)}建了任务"
    human_event(session, row, user, "created", made, {"brief": brief})
    if assignee is not None:
        await assign(
            session, row, user, assignee, note="", review_required=review_required, via=via
        )
    await session.flush()
    return row


async def assign(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    target: Assignee,
    *,
    note: str = "",
    review_required: bool | None = None,
    via: str = "",
) -> WorkTask:
    """指派或转交。交给 AI 员工时等人叫它开工（叫开工的人成为代表人，见 `start_refusal`）；
    先记转交人为代表人。要验收时默认由创建人验收：创建人是提需求的人。`via` 见 `create`。"""
    by = f"{via}（{name_of(user)}）" if via else name_of(user)
    _manage(row, user)
    _open(row)
    from coreman.core.work_tasks import stop  # 它引用本模块

    stop.refuse_shipping(row)
    unsettled.drop(row)
    note = _require(note, "交接说明", BRIEF_MAX, required=False)
    before = await assignee_name(session, row)
    if target.kind == "bot":
        bot = await usable_bot(session, target.id, user.id)
        if row.assignee_bot_id == bot.id:
            raise WorkTaskError(409, f"任务已经在「{bot.name}」手上")
        await stop.stop_turns(session, row, f"{row.code} 改派给了{bot.name}")
        row.assignee_bot_id, row.assignee_user_id = bot.id, None
        row.principal_user_id = user.id
        row.start_mode, row.claimed_at = "manual", None
        row.status, row.ask, row.waiting_on, row.closed_at = "todo", None, None, None
        row.review_required = True if review_required is None else review_required
        if row.review_required and row.reviewer_user_id is None:
            row.reviewer_user_id = row.requester_user_id or user.id
        after = bot.name
    else:
        held_by = row.assignee_user_id
        person = await active_user(session, target.id)
        if row.assignee_user_id == person.id:
            raise WorkTaskError(409, f"任务已经在{name_of(person)}手上")
        await stop.stop_turns(session, row, f"{row.code} 转交给了{name_of(person)}")
        row.assignee_user_id, row.assignee_bot_id = person.id, None
        row.claimed_at, row.waiting_on, row.closed_at = None, None, None
        if review_required is not None:
            row.review_required = review_required
        if person.id == user.id and not via:
            # 指派给自己就是自己接了。业务系统建的不算：他本人还不知道，照样发卡片问他。
            row.status, row.ask = "in_progress", None
        else:
            row.status = "todo"
            row.ask = ask_accept(row, person.id, by, note)
            if held_by == user.id:
                # 被派的人转给了别人：告诉提出人一声（见 cards.sync）。
                row.ask["passed_by"] = str(user.id)
        after = name_of(person)
    # 两种写法都写明是谁做的：「张三把这件事交给 X」「张三：甲 → 乙」。
    text = (
        f"{by}：{before} → {after}" if before != "未指派" else f"{by}交给{after}"
    )
    if note:
        text += f"：{note}"
    human_event(
        session,
        row,
        user,
        "handoff",
        text,
        {"from": before, "to": after, "to_kind": target.kind, "note": note},
    )
    return row


# ---- 回答待选择事项------------------------------------------------------------------------


@dataclass
class Answered:
    """回答后要做的事：交给 AI 员工重跑的说明（验收退回），或卡住后人处理好、补了话接着做。"""

    rerun_note: str | None = None
    resume_note: str | None = None
    # 验收时没选通过也没选退回、写了自己的话：交回 AI 员工按这句处理后再交付。
    remark_note: str | None = None
    # 点了「同意，交给 AI 做」：这条批准记录。交不出去时由 execute 改记成没交出去。
    approved: WorkTaskEvent | None = None
    # 改了调度员先定下的事（见 is_notice）：改成了什么，交回它照着改。
    changed_note: str | None = None


async def answer(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    *,
    ask_id: str,
    option: str,
    text: str = "",
    channel: Channel = "web",
    picks: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    assignee: Assignee | None = None,
) -> Answered:
    """网页和飞书卡片共用：任一处先回答就生效，另一处再点会被拒绝（问题已经变了）。

    `assignee`：转给别人、改派时交给谁。
    `picks`、`notes`：逐条答复（选项 `ITEMS`）时每条选了哪个、写了什么备注，按条目的 key。
    """
    ask = row.ask
    if not ask or ask.get("id") != ask_id:
        raise WorkTaskError(409, "这个问题已经回答过了或已经变了，请刷新")
    # 仓库放行名单里的人、合并前能拍板的负责人答的是自己的份，不算代答：这张卡的承接人改成他。
    listed = user.id != ask_to(row) and (
        gate.may_approve(ask, user.id) or gate.may_decide(ask, user.id)
    )
    on_behalf = user.id != ask_to(row) and not listed
    if not can_answer(row, user):
        raise WorkTaskError(403, "只有被问的人能回答（代表人和管理员可以代答）")
    if ask.get("notice"):
        # 锁住再看：同一时刻正在交付的，改了也没有人接着做。按批交付过的看正开着的那一批。
        from coreman.core.work_tasks import batches

        top = await session.get(WorkTask, row.root_id, with_for_update=True, populate_existing=True)
        if top is not None:
            top = await batches.latest(session, top, lock=True)
        if reason := too_late(top):
            raise WorkTaskError(409, reason)
    options = options_of(row, ask)
    keys = {o["key"] for o in options} | ({OTHER} if ask.get("other") else set())
    if option not in keys:
        raise WorkTaskError(422, "没有这个选项")
    text = _require(text, "补充说明", ANSWER_MAX, required=option in NEEDS_TEXT)
    if option in NEEDS_ASSIGNEE:
        if assignee is None:
            raise WorkTaskError(422, "请选交给谁")
        if option == TRANSFER["key"] and assignee.kind != "human":
            raise WorkTaskError(422, "只能转给同事；要交给 AI 员工，请拒绝并写明建议交给谁")
        await assign(session, row, user, assignee, note=text, review_required=row.review_required)
        return Answered()
    label = next((o["label"] for o in options if o["key"] == option), other_label(row, ask))
    detail = {
        "question": ask["question"],
        "options": options,
        "chosen": option,
        "text": text,
        "by": str(user.id),
        "on_behalf": on_behalf,
        "channel": channel,
        # 合并卡：拍板人在哪个 PR、哪个提交上点的同意（批准合并只认这个，见 merge_review）。
        **({"merge": ask["merge"]} if ask.get("merge") else {}),
        **({"release": ask["release"]} if ask.get("release") else {}),
    }
    result = Answered()
    if option == ITEMS and ask.get("items"):
        items_text, items, changed = items_answer(ask, picks, notes)
        detail["items"] = items
        detail["items_text"] = items_text
        label = f"逐条答复，{changed} 条没按推荐" if changed else "逐条答复，都按推荐"
        if ask.get("notice"):
            touched = sum(1 for i in items if not i["recommended"] or i["note"])
            changes = [f"改了 {touched} 条"] if touched else []
            label = "，".join(changes + (["有补充"] if text else [])) or "看过了，没有要改的"
            if touched or text:
                result.changed_note = items_text + (f"\n补充：{text}" if text else "")
    who = name_of(user)
    if on_behalf:
        # 写明替谁答：只写「代答」时，交回 AI 员工和群里的结果都只看得到被问的人，会当成他本人定的。
        asked = ask_to(row)
        who += f"（代{name_of(await session.get(User, asked))}答）" if asked else "（代答）"
    line = f"{who}：{label}" + (f"，{text}" if text else "")
    kind = ask["kind"]
    if holds(row) and (row.waiting_on or {}).get("kind") == "paused":
        # 暂停中不推进，回答不生效：问题留着、写明怎么办。换一个新编号，卡片重画。
        row.ask = {
            **ask,
            "id": uuid.uuid4().hex,
            "noted": "刚才任务在暂停，回答没有生效：先在进展卡上点「继续推进」，再回答",
        }
        return result
    if kind == "question":
        # AI 员工问的问题：选项和「其他」都是答复，这件小事就此完成，答复原文交回问的员工。
        # 代答时结果里带上实际回答的人（子任务的承接人仍是被问的人）。
        # 合并卡、发布卡上点了同意：配了平台去做时先不交回，平台做完带上结果再交回（见 ship）。
        action, manual = None, ""
        if ask.get("merge") or ask.get("release"):
            from coreman.core.work_tasks import ship

            action = await ship.hold(session, row, user, option)
            manual = ship.manual_note(ask, option) if action is None else ""
            if manual:
                # 只交回调度员看（答复的细节），群里的进展卡上不写。
                detail["platform"] = manual
        elif ask.get("acceptance") is not None and option == ACCEPTED["key"]:
            from coreman.core.work_tasks import delivery

            detail["platform"] = await delivery.accept(session, row, user, ask["acceptance"])
        if listed:
            row.assignee_user_id = user.id
        row.ask, row.status, row.closed_at, row.waiting_on = None, "done", now(), None
        row.summary = clip(
            (f"{who}：" if on_behalf else "") + label + (f"：{text}" if text else ""),
            SUMMARY_MAX,
        )
        human_event(session, row, user, "answer", line, detail)
        if action is not None:
            agreed = {"code": row.code, "at": now().isoformat(), "channel": channel}
            queued = ship.queue(row, user, action, ask, option, agreed)
            add_event(
                session, row, kind="ship", actor_type="system", actor_id=None, human_text=queued
            )
        return result
    if option in (DELEGATE, APPROVE):
        proposal = ask.get("proposal")
        action = str(proposal["action"] if proposal else ask["action"])
        if option == DELEGATE:
            # 改由方案里的员工做，以点的人的身份；上级任务仍在等这一件，做完照常交回。
            row.assignee_user_id, row.assignee_bot_id = None, uuid.UUID(ask["proposal"]["bot_id"])
            row.principal_user_id, row.start_mode = user.id, "auto"
            row.status, row.claimed_at = "todo", None
            row.waiting_on = None
        elif row.parent_id is not None:
            # 子任务由他批准，之后几轮（含中断后自动重试）都以他的身份做。
            row.principal_user_id = user.id
        row.ask = None
        result.resume_note = f"{who}同意了：{action}" + (f"；他补充：{text}" if text else "")
        result.approved = human_event(
            session,
            row,
            user,
            "approved",
            f"{who}同意了" + (f"：{text}" if text else ""),
            {
                **detail,
                "question": action,
                "proposal": proposal,
                "bot_id": str(row.assignee_bot_id),
                "ask_id": ask_id,
            },
        )
        return result
    if kind == "approve":
        action = str(ask["action"])
        if option == SELF:
            row.ask = ask_self(ask, user.id)
            row.waiting_on = {
                "kind": "human",
                "user_id": str(user.id),
                "human_text": clip(f"{name_of(user)}自己做：{action}", STUCK_TEXT_MAX),
                **_kept(row),
            }
        else:
            row.ask = None
            result.resume_note = (
                f"{who}不同意：{text}\n不要做「{action}」。按理由改方案、换别的办法，"
                "或就已有的结果交付。"
                if option == "decline"
                else f"{who}回复：{text}\n他还没有同意「{action}」：按他说的调整或回答，"
                "仍要做的再用 request_approval 请他批准。"
            )
        human_event(session, row, user, f"approve_{option}", line, detail)
        return result
    if kind == "handle" or (kind == "pick" and option == OTHER):
        # 卡住的事：处理好了、选了一项或补了一句话，都交回 AI 员工接着做。
        row.ask = None
        if option == HANDLED:
            said = f"{who}自己做完了「{ask['reason']}」" if ask.get("holds") else f"{who}处理好了"
        elif option.startswith(CHOICE):
            said = f"{who}选了「{label}」"
        else:
            said = f"{who}补充"
        result.resume_note = said + (f"：{text}" if text else "")
        human_event(session, row, user, f"{kind}_{option}", line, detail)
        return result
    if kind == "pick":
        person = (
            user
            if option == SELF
            else await active_user(session, uuid.UUID(option.removeprefix(CANDIDATE)))
        )
        reason = str(ask.get("reason") or "")
        row.ask = ask_handle(
            person.id, reason, ask.get("choices"), str(ask.get("human_only") or "")
        )
        row.waiting_on = {**(row.waiting_on or {"kind": "human"}), "user_id": str(person.id)}
        line = f"{who}：交给{name_of(person)}处理" + (f"，{text}" if text else "")
        human_event(session, row, user, "pick", line, {**detail, "handler": str(person.id)})
        return result
    if option == OTHER and kind == "review" and row.assignee_bot_id is not None:
        # AI 员工交付的事验收时写了自己的话：交回它按这句处理，处理完再交付验收。
        row.ask, row.closed_at, row.waiting_on = None, None, None
        row.status = "todo"
        result.remark_note = f"{who}：{text}"
        human_event(session, row, user, "review_other", line, detail)
        return result
    if kind in OWNER_KINDS:
        if option == "again":
            person = await active_user(session, uuid.UUID(ask["person_id"]))
            row.assignee_user_id, row.status, row.waiting_on = person.id, "todo", None
            row.ask = ask_accept(row, person.id, name_of(user), text)
        elif option == SELF:
            row.assignee_user_id, row.status = user.id, "in_progress"
            row.ask, row.waiting_on = None, None
        else:
            row.status, row.closed_at = "cancelled", now()
            row.ask, row.waiting_on = None, None
        human_event(session, row, user, f"{kind}_{option}", line, detail)
        return result
    owner = None
    if kind == "accept" and option in ("decline", OTHER) and not bot_subtask(row):
        owner = await owner_of(session, row)
    asked_person = await session.get(User, ask_to(row)) if owner is not None else None
    if owner is not None and asked_person is not None:
        if option == "decline" or owner.id not in (user.id, asked_person.id):
            ask_owner(
                row, owner, asked_person, "returned" if option == "decline" else "asked", text
            )
            human_event(session, row, user, f"accept_{option}", line, detail)
            return result
    if option == OTHER:
        # 平台的选择题里选「其他」：当作写一句话回给对方，问题还留着，之后照样可以选。
        # 换一个新编号、在卡上写明收到了什么：卡片重画，输入框清空，不像还没提交。
        human_event(session, row, user, "answer", line, detail)
        row.ask = {**ask, "id": uuid.uuid4().hex, "noted": clip(f"{who}：{text}", SUMMARY_MAX)}
        if kind == "accept" and row.requester_bot_id is not None and row.parent_id is not None:
            # AI 员工派给他的事：他写了自己的话（例如直接给了要的东西），算有了结果，交回
            # 派活的员工判断解决没有（平台在收尾时交回上级）。问题还留着，他之后照样可以接。
            row.status = "waiting"
            row.waiting_on = {
                "kind": "human",
                "user_id": str(user.id),
                "human_text": clip(f"{who}回复：{text}", SUMMARY_MAX),
            }
        return result
    if kind == "accept":
        if option == "accept":
            row.status, row.ask = "in_progress", None
        else:
            row.assignee_user_id, row.ask, row.status = None, None, "waiting"
            back = row.principal_user_id or row.requester_user_id
            row.waiting_on = {
                "kind": "human",
                "user_id": str(back) if back else None,
                "human_text": clip(f"{name_of(user)}拒绝了：{text}，等重新指派", SUMMARY_MAX),
            }
    elif kind == "review":
        if option == "pass":
            finish(row, "")
        else:
            row.ask, row.closed_at, row.waiting_on = None, None, None
            row.status = "in_progress" if row.assignee_user_id else "todo"
            if row.assignee_bot_id:
                result.rerun_note = text
    human_event(session, row, user, f"{kind}_{option}", line, detail)
    return result


# ---- 其余动作 ------------------------------------------------------------------------------


async def comment(session: AsyncSession, row: WorkTask, user: User, text: str) -> None:
    text = _require(text, "评论", COMMENT_MAX)
    human_event(session, row, user, "comment", f"{name_of(user)}：{text}", {"text": text})


async def complete(session: AsyncSession, row: WorkTask, user: User, result: str) -> None:
    """人类执行人交付：要验收的进待验收，不要的直接完成。"""
    if row.origin_ref:
        raise WorkTaskError(409, "这是自动记下的记录，请在原处处理")
    if row.assignee_user_id != user.id:
        raise WorkTaskError(403, "只有执行人能交付")
    if row.status not in HELD:
        raise WorkTaskError(409, "任务不在进行中")
    result = _require(result, "结果", SUMMARY_MAX)
    if row.review_required:
        to_review(row, result)
    else:
        finish(row, result)
    human_event(
        session, row, user, "delivered", f"{name_of(user)}交付：{result}", {"result": result}
    )


async def cancel(session: AsyncSession, row: WorkTask, user: User, reason: str) -> None:
    _manage(row, user)
    _open(row)
    reason = _require(reason, "取消原因", REASON_MAX)
    from coreman.core.work_tasks import stop  # 它引用本模块

    stop.refuse_shipping(row)
    await stop.refuse_shipping_below(session, row)
    await stop.stop_turns(session, row, f"{row.code} 已取消")
    row.status, row.ask, row.waiting_on, row.closed_at = "cancelled", None, None, now()
    human_event(
        session, row, user, "cancelled", f"{name_of(user)}取消：{reason}", {"reason": reason}
    )


async def reopen(session: AsyncSession, row: WorkTask, user: User, reason: str = "") -> None:
    _manage(row, user)
    if row.status not in ("done", "cancelled"):
        raise WorkTaskError(409, "只有已完成或已取消的任务能重开")
    if following := (row.delivery or {}).get("next"):
        raise WorkTaskError(409, f"{row.code} 没做完的接着在 {following} 里做：要改什么写到那件里")
    reason = _require(reason, "重开原因", REASON_MAX, required=False)
    row.closed_at, row.ask, row.waiting_on = None, None, None
    # 上次催过的不算：重开后快到期、过期了照样提醒。
    row.due_reminded_at, row.overdue_notified_at = None, None
    unsettled.drop(row)
    if row.assignee_bot_id:
        row.status, row.claimed_at = "todo", None
    elif row.assignee_user_id:
        row.status = "in_progress"
    else:
        row.status = "todo"
    text = f"{name_of(user)}重开" + (f"：{reason}" if reason else "")
    human_event(session, row, user, "reopened", text, {"reason": reason})


async def update(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    *,
    fields: dict[str, Any],
) -> None:
    """改标题、一句话、背景、优先级、截止、验收；`fields` 只含要改的键。"""
    _manage(row, user)
    changes: list[str] = []
    if "title" in fields:
        row.title = _require(str(fields["title"] or ""), "标题", TITLE_MAX)
        changes.append("标题")
    if "summary" in fields:
        row.summary = _require(
            str(fields["summary"] or ""), "一句话说明", SUMMARY_MAX, required=False
        )
        changes.append("说明")
    if "brief" in fields:
        row.brief = _require(str(fields["brief"] or ""), "背景与要求", BRIEF_MAX, required=False)
        changes.append("背景与要求")
    if "priority" in fields:
        if fields["priority"] not in WORK_TASK_PRIORITIES:
            raise WorkTaskError(422, "优先级只能是 normal、high、urgent")
        row.priority = fields["priority"]
        changes.append("优先级")
    if "due_at" in fields:
        row.due_at = fields["due_at"]
        row.due_reminded_at = row.overdue_notified_at = None
        changes.append("截止时间")
    if "reviewer_user_id" in fields:
        reviewer = fields["reviewer_user_id"]
        if reviewer is not None:
            await active_user(session, reviewer)
        row.reviewer_user_id = reviewer
        if row.status == "review" and (row.ask or {}).get("kind") == "review":
            # 验收中换人：问题改问新验收人（没指定时问代表人）。
            to = reviewer or row.principal_user_id
            if to is not None:
                row.ask = ask_review(row, to, row.summary)
        changes.append("验收人")
    if "review_required" in fields:
        row.review_required = bool(fields["review_required"])
        changes.append("是否验收")
    if changes:
        human_event(
            session,
            row,
            user,
            "updated",
            f"{name_of(user)}改了{'、'.join(changes)}",
            {"fields": sorted(fields)},
        )


async def watch(session: AsyncSession, row: WorkTask, user: User, on: bool) -> None:
    if on:
        await session.execute(
            pg_insert(WorkTaskWatcher)
            .values(work_task_id=row.id, user_id=user.id)
            .on_conflict_do_nothing()
        )
    else:
        await session.execute(
            delete(WorkTaskWatcher).where(
                WorkTaskWatcher.work_task_id == row.id, WorkTaskWatcher.user_id == user.id
            )
        )


# ---- 查询 ----------------------------------------------------------------------------------


def parent_open() -> Any:
    """顶层的事，或上级还没结束的子任务。上级关了还开着的子任务（级联之前留下的）不再找人、不再催。"""
    parent = aliased(WorkTask)
    return or_(
        WorkTask.parent_id.is_(None),
        exists().where(parent.id == WorkTask.parent_id, parent.status.in_(WORK_TASK_OPEN)),
    )


def needs_me(user_id: uuid.UUID) -> Any:
    """「待我处理」：我手上的、问我的、在等我的，以及我派给 AI 员工还没被领取的。"""
    me = str(user_id)
    return and_(
        parent_open(),
        or_(
            and_(
                WorkTask.assignee_user_id == user_id,
                WorkTask.status.in_(HELD),
                # 我有话要问、在等提出人回复的，现在不用我处理。
                func.coalesce(WorkTask.ask["kind"].astext, "") != "asked",
            ),
            # 先定下、发给我看的（见 is_notice）已经完成，不用我处理。
            and_(WorkTask.status.in_(WORK_TASK_OPEN), WorkTask.ask["to_user_id"].astext == me),
            and_(WorkTask.status == "waiting", WorkTask.waiting_on["user_id"].astext == me),
            and_(
                WorkTask.principal_user_id == user_id,
                WorkTask.assignee_bot_id.is_not(None),
                WorkTask.start_mode == "manual",
                WorkTask.claimed_at.is_(None),
                WorkTask.status == "todo",
            ),
            and_(
                WorkTask.requester_user_id == user_id,
                WorkTask.assignee_bot_id.is_(None),
                WorkTask.assignee_user_id.is_(None),
                WorkTask.status == "todo",
            ),
        ),
    )


def created_by(user_id: uuid.UUID) -> Any:
    return or_(WorkTask.requester_user_id == user_id, WorkTask.principal_user_id == user_id)


def watched_by(user_id: uuid.UUID) -> Any:
    return WorkTask.id.in_(
        select(WorkTaskWatcher.work_task_id).where(WorkTaskWatcher.user_id == user_id)
    )


def not_started(row: WorkTask) -> bool:
    """还没开工过的任务（等人叫它开工）。"""
    return row.status == "todo" and row.claimed_at is None


def start_refusal(row: WorkTask, user: User, bot: Bot) -> str | None:
    """`user` 叫 AI 员工 `bot` 开工或接着做 `row`，不行时返回原因。

    准则（docs/superpowers/specs/2026-11-28-dispatcher-inserted-tasks.md）：谁叫开工就以谁的
    身份做，他成为代表人。创建人叫哪位 AI 员工都行，被叫的那位接手；别人只能叫任务指派给的那位。
    """
    if row.assignee_user_id is not None:
        return f"{row.code} 派给了人，不是 AI 员工"
    if row.assignee_bot_id == bot.id or user.id == row.requester_user_id:
        return None
    return (
        f"{row.code} 没有指派给「{bot.name}」：请直接找被指派的 AI 员工，"
        f"或者请创建人{row.requester_name or ''}来叫开工"
    )


def pin_tech_owner(row: WorkTask) -> bool:
    """开发类任务群：代表人固定为技术负责人，别人补充不换人。返回有没有锁上。"""
    tech = (row.owners or {}).get("tech") or {}
    if row.goal_kind != "development" or not tech.get("id"):
        return False
    row.principal_user_id = uuid.UUID(str(tech["id"]))
    row.principal_pinned = True
    return True


def drive(row: WorkTask, user_id: uuid.UUID) -> bool:
    """人工触发：以触发人的身份做，他成为代表人。返回代表人有没有换。

    代表人锁定的（开发类任务群，固定是技术负责人）不换：别人补充的话照样交给员工。
    """
    if row.principal_pinned and row.principal_user_id is not None:
        return False
    changed = row.principal_user_id != user_id
    row.principal_user_id = user_id
    return changed


def restartable(row: WorkTask) -> bool:
    """AI 员工这一轮停下来等人（卡住、等确认、没交出去）：人补了话或叫它，就再做一次。

    人派的、调度员派的都一样：人回复了就该唤起它，看补的信息能不能让事情接着往下走。
    在等平台自动接着做的（额度、中断重试、等审批到点复查，见 wakeups）人也能先叫它。
    等人批准的（见 holds）除外：只有回答那张卡才交回，别人补一句话不能把批准卡冲掉。
    """
    return (
        row.assignee_bot_id is not None
        and not holds(row)
        and row.status == "waiting"
        # feishu_grant：在等人点「以你的身份操作飞书文档」的卡（见 feishu_access）。
        and (row.waiting_on or {}).get("kind") in ("human", "retry", APPROVAL, "feishu_grant")
    )


def readable(row: WorkTask, bot: Bot, actor_id: uuid.UUID | None) -> bool:
    """AI 员工能不能读这件任务：自己接的、自己发起的随时能读；这一轮有人叫它（`actor_id`）时都能读，
    成员在任务页上本来就看得到所有任务。"""
    return bot.id in (row.assignee_bot_id, row.requester_bot_id) or actor_id is not None


# 在等别人在审批系统里审批：平台定时叫执行员工复查（见 wakeups）。
APPROVAL = "approval"


def waiting_approval(row: WorkTask) -> bool:
    return row.status == "waiting" and (row.waiting_on or {}).get("kind") == APPROVAL


def waiting_for_children(row: WorkTask) -> bool:
    """AI 员工这一轮派了子任务、问了人，停下等结果（`wait_for`）。"""
    return (
        row.assignee_bot_id is not None
        and row.status == "waiting"
        and (row.waiting_on or {}).get("kind") == "task"
    )


def wakeable(row: WorkTask, user: User) -> bool:
    """人补了话或叫开工时能不能交回 AI 员工：停下等人的谁都能叫；在等子任务、等 CI 的，
    只有能管这件事的人能叫（交回后等不等由它决定）。"""
    waiting = waiting_for_children(row) or (
        row.status == "waiting" and (row.waiting_on or {}).get("kind") == "ci"
    )
    return restartable(row) or (waiting and can_manage(row, user))


def needs_drive(row: WorkTask) -> bool:
    """要人去叫 AI 员工开工：还没被领取的，或停下来等代表人的。"""
    unclaimed = (
        row.assignee_bot_id is not None
        and row.start_mode == "manual"
        and row.claimed_at is None
        and row.status == "todo"
    )
    return unclaimed or restartable(row)


def drive_hint(row: WorkTask, bot_name: str) -> str:
    """人派给 AI 员工、还没被领取：告诉人怎么叫它开工（spec §5.1）。"""
    return (
        f"{bot_name}还没开工。点「开工」让它现在做，"
        f"或在飞书里对它说「做 {row.code}」，也可以给它配定时领取。"
    )


def current_line(row: WorkTask, names: dict[str, str]) -> str:
    """详情页顶部「现在」那一行：这件事现在在谁手上、等什么。`names` 是 id → 名字。"""
    who = names.get(str(row.assignee_bot_id or row.assignee_user_id or ""), "")
    if row.status == "shadow":
        return "调度员旁听时的记录，没有真的交出去"
    if row.status == "done":
        return f"已完成：{row.summary}" if row.summary else "已完成"
    if row.status == "cancelled":
        return "已取消"
    if row.ask:
        to = names.get(row.ask.get("to_user_id") or "", "")
        if row.ask.get("kind") == "approve":
            return f"等{to}批准：{clip(row.ask.get('action', ''), STUCK_TEXT_MAX)}"
        if row.ask.get("holds"):
            return f"等{to}自己做完：{clip(row.ask.get('reason', ''), STUCK_TEXT_MAX)}"
        if row.ask.get("kind") == "handle":
            return f"卡住了，等{to}处理：{row.ask.get('reason', '')}"
        if row.ask.get("kind") == "pick":
            return f"卡住了，等{to}指定处理人：{row.ask.get('reason', '')}"
        if row.ask.get("kind") == "returned":
            return f"已退回，等{to}处理。{(row.waiting_on or {}).get('human_text', '')}"
        if row.ask.get("kind") == "asked":
            return f"等{to}回复。{(row.waiting_on or {}).get('human_text', '')}"
        return f"等{to}{awaited(row.ask)}：{row.ask.get('question', '')}"
    if row.status == "review":
        return f"等{names.get(str(row.reviewer_user_id), '')}验收"
    if row.status == "waiting":
        text = str((row.waiting_on or {}).get("human_text") or "等待中")
        if restartable(row):
            text += f"。处理好后点「接着做」，或在飞书里对{who}说「做 {row.code}」让它接着做"
        return text
    if row.status == "todo":
        if row.assignee_bot_id and row.start_mode == "manual" and row.claimed_at is None:
            return drive_hint(row, who)
        return f"待{who}开始" if who else "待指派"
    return f"{who}处理中"
