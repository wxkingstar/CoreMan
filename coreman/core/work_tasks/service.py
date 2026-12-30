"""任务平台的操作：建、指派与转交、回答待选择事项、评论、交付、验收、取消、重开。

两条线（spec §3）：每个动作写一条事件，`human_text` 是给人看的一行，`agent_detail` 是给 Agent
看的全部细节。人话线上的字段有长度上限，超了直接拒绝，不替人截断。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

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
# 还没人接的任务，经过里写执行人的地方用它。
UNASSIGNED = "未指派"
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


def check_manage(row: WorkTask, user: User) -> None:
    """要能管这件事、而且还没结束。"""
    _manage(row, user)
    _open(row)


def may_push(row: WorkTask, root: WorkTask | None, user: User) -> bool:
    """他原本就能推进这件事：能管它或整件事的人，或合并之前能拍板的需求、技术负责人。

    别人补充的话照样交给 AI 员工、以他的身份做，但不能借这件事写业务系统
    （见 systems_catalog/work_writes）。
    """
    return can_manage(row, user) or (
        root is not None and (can_manage(root, user) or str(user.id) in gate.deciders(root))
    )


async def borrows(session: AsyncSession, row: WorkTask, user: User) -> dict[str, str]:
    """他没有权限推进这件事，只是补了话或叫它接着做：记在经过里的记号，写业务系统时据此拦下
    （见 systems_catalog/work_writes.refused）。换代表人之前调用：换了之后他当然「能管」这件事。"""
    root = await session.get(WorkTask, row.root_id) if row.root_id else None
    return {} if may_push(row, root, user) else {"borrowed_by": str(user.id)}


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
    if user is None:
        raise WorkTaskError(422, f"找不到这位成员（{user_id}）")
    if user.status != "active":
        raise WorkTaskError(422, f"{name_of(user)}的账号没有启用")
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
    return UNASSIGNED


# ---- 待选择事项 ----------------------------------------------------------------------------

# 每个待选择事项最后都有「其他」：人可以写自己的话（spec §3.4）。
OTHER = "other"
# 派给人的事（ask 的 kind 是 accept）没有「接不接」这一步：卡一直留到他点「已完成」。早先发出去的
# 卡上还有「接受」（ACCEPT），点了等于「我自己做」。
ACCEPT = "accept"
DONE = "done"
TRY_AI = "try_ai"
_DONE = {"key": DONE, "label": "已完成"}
_TRY_AI = {"key": TRY_AI, "label": "交给 AI 试试"}
# 整件事本来由 AI 员工牵头、转交给了人的（见 handover）。
_RESUME_AI = {"key": TRY_AI, "label": "交给 AI 接着做"}
_NOT_MINE = {"key": "decline", "label": "不该我做"}
# 事情本身不用做（不是问题、重复了、已经解决）：由提出人定关不关，自己提的当场关掉。
UNNEEDED = "unneeded"
_NOT_NEEDED = {"key": UNNEEDED, "label": "不用做"}
# 「收到」只是回执：不改状态、不换卡，让派活的人知道他看到了。
RECEIVED = "received"
_RECEIVED = {"key": RECEIVED, "label": "收到"}
# 存进卡里的仍是早先的两个选项，显示什么由 `options_of` 定：退回旧版时它按存的核对，不认识的
# 「已完成」会退回去让他重点，不会当成拒绝。
_STORED = [{"key": ACCEPT, "label": "接受"}, _NOT_MINE]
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
# 线上验收（见 watch）记在任务 `delivery` 的这个键里。
WATCH = "watch"
# 后面有安排给 AI 员工的事时（见 aftercare.offer）：「通过」会带着一起开工，另给这一项。只记在
# `follow` 里、不存进选项（见 `options_of`）：旧版不认识它，会当成退回。
PASS_ONLY = {"key": "pass_only", "label": "通过，后续先不做"}
# AI 员工交付的事请人验收，多久没人回就自动通过（见 review_pass）。
AUTO_PASS_AFTER = timedelta(days=3)
# 问题卡上的「该问别人」：被问的人觉得不该由他定，点一下交回提问的员工按群公告改问别人。
FORWARD = {"key": "forward", "label": "该问别人"}
# 验收卡（ask 里有 acceptance）的选项：点了由平台记验收通过；不通过的写在「有问题」里。
ACCEPTED = {"key": "accepted", "label": "验收通过"}
# 这些选项要写一句理由。
NEEDS_TEXT = {"decline", UNNEEDED, "reject", OTHER, "again"}
# 这些选项要选交给谁：被派的人「转给别人」（只能是同事），提出人「改派」（同事或 AI 员工）。
TRANSFER = {"key": "transfer", "label": "转给别人"}
REASSIGN = {"key": "reassign", "label": "改派"}
NEEDS_ASSIGNEE = {"transfer", "reassign"}
# 被派的人说不该他做（returned）或有话要问（asked）：事情转到提出人手上，由他定下一步。
OWNER_KINDS = ("returned", "asked")
# 说「不用做」的，提出人这么多个工作日没回应就自动关闭（见 unanswered）；到期时间记在这个键里。
CLOSE_AFTER_WORKDAYS = 3
CLOSE_AT = "close_at"
ZONE = ZoneInfo("Asia/Shanghai")
# 一次问好几条待定问题（ask 里有 items）：每条点一个选项、可写备注，一起提交。
ITEMS = "items"
ITEMS_OPTION = {"key": ITEMS, "label": "提交逐条答复"}
ITEMS_MAX = 15
ITEM_OPTIONS_MAX = 4
ITEM_NOTE_MAX = 300


def after_workdays(at: datetime, days: int) -> datetime:
    """`at` 之后第几个工作日的同一时刻（北京时间，只跳过周末）。"""
    local = at.astimezone(ZONE)
    while days:
        local += timedelta(days=1)
        days -= local.weekday() < 5
    return local.astimezone(at.tzinfo)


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
    ask = ask or {}
    if ask.get("kind") == ACCEPT:
        return "批准" if ask.get("proposal") else "做"
    return "验收" if ask.get("acceptance") is not None else "回答"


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

    请人批准、卡住时写的只是其中一步，改派整件事时不带。他自己在做的（见 ask_own）方案存在
    `doing` 里。"""
    ask = row.ask or {}
    if ask.get("kind") not in (ACCEPT, *OWNER_KINDS):
        return {}
    proposal = ask.get("proposal") or ask.get("doing")
    plan = {
        "proposal": proposal,
        "human_only": ask.get("human_only"),
        # 他说过不用做、提出人仍要做的（那个人的 id）。
        "insisted": ask.get("insisted"),
    }
    return {key: value for key, value in plan.items() if value}


def ask_accept(
    row: WorkTask,
    to_user_id: uuid.UUID,
    by_name: str,
    said: str = "",
    *,
    proposal: dict[str, Any] | None = None,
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
        kind=ACCEPT,
        to_user_id=to_user_id,
        question=clip(
            f"{clip(by_name, 12)}请你批准「{clip(row.title, TITLE_MAX)}」："
            f"同意后由{clip(proposed['bot_name'], 12)}以你的身份去做"
            if proposed
            else f"{by_name}请你做「{row.title}」",
            # 执行人和身份写在句尾，不能被截掉。
            LINE_MAX if proposed else SUMMARY_MAX,
        ),
        options=DELEGATE_OPTIONS if proposed else _STORED,
        why="" if proposed else DONE_WHY,
    )
    ask.update(plan)
    if not proposed:
        # 卡上有「收到」：一个工作日没有响应就告诉派活的人（见 unanswered）。早先的卡没有，不算。
        ask["receipt"] = True
    return {**ask, "said": clip(f"{by_name}：{said}", ANSWER_MAX)} if said else ask


# 没有上级 AI 员工在等的事，做完之后怎样；有的见 `_after_done`。
DONE_WHY = "做完点「已完成」，这件事就交付了；结果说明可以不写"
LEFT_WHY = "；下面还没结束的子任务会一并取消"
LEFT_ON = "；下面还没结束的子任务继续做，验收通过时还没结束的才取消"


def reviewer_of(row: WorkTask) -> uuid.UUID | None:
    """谁来验收：没指定时是创建人，AI 员工建的是代表人。"""
    return row.reviewer_user_id or row.requester_user_id or row.principal_user_id


def others_review(row: WorkTask, user_id: uuid.UUID) -> bool:
    """他点「已完成」之后要不要别人验收；自己验收自己做的不用再点一次「通过」。"""
    return row.review_required and reviewer_of(row) not in (None, user_id)


def left_why(row: WorkTask, user_id: uuid.UUID) -> str:
    """下面还有没结束的，他点「已完成」之后它们怎样。"""
    return LEFT_ON if others_review(row, user_id) else LEFT_WHY


async def _after_done(session: AsyncSession, row: WorkTask, user_id: uuid.UUID) -> str:
    """卡上写明他做完之后怎样：在等它的上级 AI 员工会接着做什么，要不要验收。"""
    if row.parent_id is None:
        return (
            "做完点「已完成」，这件事就交去验收；结果说明可以不写"
            if others_review(row, user_id)
            else DONE_WHY
        )
    # progress 引用本模块。
    from coreman.core.work_tasks import progress

    parent = await session.get(WorkTask, row.parent_id)
    bot = (
        await session.get(Bot, parent.assignee_bot_id)
        if parent and parent.assignee_bot_id
        else None
    )
    if parent is None or bot is None:
        return DONE_WHY
    taken = set(
        await session.scalars(select(WorkTask.title).where(WorkTask.parent_id == parent.id))
    )
    steps = await progress.plan_steps(session, parent, taken)
    then = f"接着做：{plain_line(steps[0])}" if steps else f"接着推进「{plain_line(parent.title)}」"
    return clip(f"做完点「已完成」，{bot.name}会{then}", LINE_MAX)


async def dispatchers(session: AsyncSession) -> list[Bot]:
    """默认调度员，排第一的优先：没有人牵头的事由它发汇总、接「交给 AI 试试」。"""
    return list(
        await session.scalars(
            select(Bot)
            .where(
                Bot.kind == "standard",
                Bot.enabled,
                Bot.platform == "feishu",
                Bot.group_role == "dispatcher",
            )
            .order_by(Bot.created_at, Bot.id)
        )
    )


async def helper_for(session: AsyncSession, row: WorkTask, user_id: uuid.UUID) -> Bot | None:
    """「交给 AI 试试」交给谁：原来建它、拆出它的 AI 员工，没有（或他用不了）就默认调度员；
    都没有返回 None，卡上不出这个按钮。要合并或发布代码的事不给：那只认合并卡、发布卡。"""
    # by_hand 经 approval 引用本模块。
    from coreman.core.work_tasks import by_hand

    if by_hand.ships(f"{row.title}\n{row.summary}\n{row.brief}"):
        return None
    made = [row.origin_bot_id, row.requester_bot_id]
    for bot_id in [*made, *(bot.id for bot in await dispatchers(session))]:
        if bot_id is None:
            continue
        try:
            return await usable_bot(session, bot_id, user_id)
        except WorkTaskError:
            continue
    return None


async def hand_card(
    session: AsyncSession,
    row: WorkTask,
    to_user_id: uuid.UUID,
    by_name: str,
    said: str = "",
    *,
    proposal: dict[str, Any] | None = None,
    human_only: str = "",
    resume_by: Bot | None = None,
) -> dict[str, Any]:
    """派给人的事发给他的那张卡（见 `ask_accept`），带上做完后怎样、能不能交给 AI 试试。
    `resume_by` 见 `assign`。"""
    ask = ask_accept(row, to_user_id, by_name, said, proposal=proposal, human_only=human_only)
    if ask.get("proposal"):
        return ask
    return await _with_helper(session, row, ask, resume_by)


async def _with_helper(
    session: AsyncSession, row: WorkTask, ask: dict[str, Any], resume_by: Bot | None = None
) -> dict[str, Any]:
    to = uuid.UUID(ask["to_user_id"])
    found = resume_by or await helper_for(session, row, to)
    ask["why"] = await _after_done(session, row, to)
    if await session.scalar(
        select(WorkTask.id)
        .where(WorkTask.parent_id == row.id, WorkTask.status.in_(WORK_TASK_OPEN))
        .limit(1)
    ):
        ask["why"] += left_why(row, to)
    if found is not None:
        ask["helper"] = {"bot_id": str(found.id), "bot_name": found.name}
        if resume_by is not None:
            ask["helper"]["resume"] = True
    return ask


async def _resumer(session: AsyncSession, row: WorkTask, user_id: uuid.UUID) -> Bot | None:
    """整件事从 AI 员工手上交给人的（见 `assign`）：之后换人、自己做，都还能交回那位接着做。"""
    helper = (row.ask or {}).get("helper") or {}
    if not helper.get("resume"):
        return None
    try:
        return await usable_bot(session, uuid.UUID(helper["bot_id"]), user_id)
    except WorkTaskError:
        return None


async def ask_own(
    session: AsyncSession,
    row: WorkTask,
    user_id: uuid.UUID,
    *,
    said: str = "",
    since: str = "",
    resume_by: Bot | None = None,
    sent_by: uuid.UUID | None = None,
) -> None:
    """他自己做：任务在他手上，留一张带「已完成」的卡，直到他点完。`since`：从什么时候交到他手上
    （接着做同一件事时沿用原来的，汇总里的停留时间从那时算）。`sent_by`：谁把它退回、重开给他的，
    不是他自己就要提醒他（见 `rings`）。"""
    plan = _plan_of(row)
    if resume_by is None:
        resume_by = await _resumer(session, row, user_id)
    ask = make_ask(
        kind=ACCEPT,
        to_user_id=user_id,
        question=clip(f"你自己做「{row.title}」", SUMMARY_MAX),
        options=_STORED,
    )
    ask["own"] = True
    if plan.get("proposal"):
        ask["doing"] = plan["proposal"]
    if plan.get("human_only"):
        ask["human_only"] = plan["human_only"]
    if said:
        ask["said"] = clip(said, ANSWER_MAX)
    if since:
        ask["since"] = since
    if sent_by is not None and sent_by != user_id:
        ask["sent_back"] = True
    row.assignee_user_id, row.assignee_bot_id = user_id, None
    row.status, row.waiting_on, row.closed_at = "in_progress", None, None
    row.ask = await _with_helper(session, row, ask, resume_by)


def rings(ask: dict[str, Any] | None) -> bool:
    """这张卡要不要在群里点他的名：他自己说要做的不用，别人退回、重开给他的要。"""
    return not (ask or {}).get("own") or bool((ask or {}).get("sent_back"))


def held_since(ask: dict[str, Any] | None) -> str:
    """这件事从什么时候起在被问的人手上（ISO 时间）。"""
    return str((ask or {}).get("since") or (ask or {}).get("created_at") or "")


def ask_approve(
    row: WorkTask,
    to_user_id: uuid.UUID,
    question: str,
    *,
    proposal: dict[str, Any] | None = None,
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
    from coreman.core.work_tasks import waits  # waits 引用本模块

    left = waits.current(row)
    row.status = "waiting"
    row.waiting_on = waits.aside(
        left,
        {
            "kind": "human",
            "user_id": ask["to_user_id"],
            "human_text": clip(said, STUCK_TEXT_MAX),
        },
    )


def bot_subtask(row: WorkTask) -> bool:
    """AI 员工拆出来派给人的子任务：说不该他做或写了话都交回上级的 AI 员工安排，不找提出人。"""
    return row.requester_bot_id is not None and row.parent_id is not None


def options_of(row: WorkTask, ask: dict[str, Any]) -> list[dict[str, str]]:
    """问题的选项。派给人的事按现在的规则列，不用存着的（早先的卡存的是「接受 / 拒绝」）；
    不是 AI 员工拆出来的多一个「转给别人」。"""
    options: list[dict[str, str]] = ask["options"]
    if ask.get("kind") == "handle":
        # 早先的卡上写的是「处理好了」「做完了」。
        options = [{**o, "label": "已完成"} if o["key"] == HANDLED else o for o in options]
        if ask.get("choices") or ask.get("holds"):
            return options
        return [*options, _NOT_MINE, _NOT_NEEDED]
    if ask.get("kind") == "review" and ask.get("follow"):
        passed, *rest = REVIEW_OPTIONS
        return [{**passed, "label": "通过，后续一起开工"}, PASS_ONLY, *rest]
    if ask.get("kind") != ACCEPT:
        return options
    if ask.get("proposal"):
        head, tail = DELEGATE_OPTIONS[:-1], DELEGATE_OPTIONS[-1:]
    else:
        helper = ask.get("helper") or {}
        ai = [_RESUME_AI if helper.get("resume") else _TRY_AI] if helper else []
        head = [_DONE, *([_RECEIVED] if receivable(ask) else []), *ai]
        tail = [_NOT_MINE, _NOT_NEEDED]
    if bot_subtask(row):
        return [*head, *tail]
    if ask.get("own") and _his_own(row, ask):
        # 他自己提的事自己做：没有人可以退回，要给别人在任务页上转交。
        return [*head, *tail[1:]]
    return [*head, TRANSFER, *tail]


def _his_own(row: WorkTask, ask: dict[str, Any]) -> bool:
    """派给他做的事就是他自己提的。"""
    return str(row.requester_user_id or row.principal_user_id) == ask.get("to_user_id")


def receivable(ask: dict[str, Any]) -> bool:
    """还能不能点「收到」：派给他做的事，他还没有任何响应。"""
    return (
        ask.get("kind") == ACCEPT
        and not ask.get("proposal")
        and not ask.get("own")
        and not ask.get("received_at")
        and not ask.get("noted")
    )


def question_of(ask: dict[str, Any]) -> str:
    """问题显示成什么：早先派给人时问的是「把……交给你，接不接？」。"""
    return str(ask.get("question") or "").removesuffix("，接不接？")


def why_of(ask: dict[str, Any]) -> str:
    """问题下面那句说明：早先写的「处理好了」「做完了」换成现在的按钮名。"""
    why = str(ask.get("why") or "")
    if not why and ask.get("kind") == ACCEPT and not ask.get("proposal"):
        return DONE_WHY
    if left := ask.get("left"):
        shown = "、".join(left[:5]) + (f" 等 {len(left)} 件" if len(left) > 5 else "")
        why += ("；" if why else "") + f"下面 {shown} 还没结束，通过时还没结束的会一并取消"
    return why.replace("「处理好了」", "「已完成」").replace("「做完了」", "「已完成」")


def closing(row: WorkTask, ask: dict[str, Any]) -> list[str]:
    """点了哪几个选项这件事就结束、下面没结束的一并取消：网页上先让他确认。"""
    if ask.get("kind") == "review":
        return ["pass", PASS_ONLY["key"]]
    to = uuid.UUID(ask["to_user_id"]) if ask.get("to_user_id") else None
    if ask.get("kind") != ACCEPT or to is None:
        return []
    ends = [] if others_review(row, to) else [DONE]
    return [*ends, UNNEEDED] if _his_own(row, ask) and not bot_subtask(row) else ends


def watch_lines(ask: dict[str, Any]) -> list[dict[str, str]]:
    """卡上写的线上验收：发布卡写上线后盯什么，或为什么不做。"""
    from coreman.core.work_tasks.watch import SKIPS, enough_in

    plan = ask.get(WATCH)
    if not plan:
        return []
    if skip := plan.get("skip"):
        return [{"label": "上线后不做线上验收", "text": f"{SKIPS[skip]}。{plan['reason']}"}]
    return [
        {
            "label": "上线后盯",
            "text": f"{plan['look']}，看到 {plan['visits']} 次真实访问为止{enough_in(plan)}",
        },
        {"label": "上线前", "text": plan["before"]},
        {"label": "正常", "text": plan["normal"]},
        {"label": "什么情况退回", "text": f"{plan['rollback']}（退回卡会发给放行人点）"},
    ]


def other_label(row: WorkTask, ask: dict[str, Any]) -> str:
    if ask.get("acceptance") is not None:
        return "有问题"
    return "有话要问" if ask.get("kind") == ACCEPT and not bot_subtask(row) else "其他"


def takes_words(row: WorkTask, ask: dict[str, Any]) -> bool:
    """要不要「其他 / 有话要问」这一项。派给他做的事就是他自己提的：没有人可问，不出。"""
    if not ask.get("other"):
        return False
    return not (_his_own(row, ask) and ask.get("kind") == ACCEPT and not bot_subtask(row))


async def owner_of(session: AsyncSession, row: WorkTask) -> User | None:
    """被派的人说不该他做时由谁定下一步：提出人；AI 员工建的、或提出人已停用时是代表人。"""
    for user_id in (row.requester_user_id, row.principal_user_id):
        user = await session.get(User, user_id) if user_id else None
        if user is not None and user.status == "active":
            return user
    return None


def ask_owner(row: WorkTask, owner: User, person: User, kind: str, text: str) -> None:
    """`person` 说不该他做（returned）、不用做（unneeded）或有话要问（asked）：转到提出人手上，
    问他接下来怎么办。不用做的存成 returned 加记号，旧版也认得。"""
    name = name_of(person)
    unneeded = kind == UNNEEDED
    if unneeded:
        kind = "returned"
        question = f"{name}觉得「{row.title}」不用做，要关掉吗？"
        line = f"{name}说不用做：{text}"
        row.assignee_user_id = None
    elif kind == "returned":
        question = f"{name}说「{row.title}」不该他做，接下来怎么办？"
        line = f"{name}说不该他做：{text}"
        row.assignee_user_id = None
    else:
        question, line = f"{name}对「{row.title}」有话要问", f"{name}问：{text}"
    options = [REASSIGN, {"key": SELF, "label": "我自己做"}, {"key": "cancel", "label": "取消任务"}]
    if owner.id != person.id:
        label = "再问一次" if kind == "returned" else "回复"
        options.insert(0, {"key": "again", "label": label})
    if unneeded:
        options = [
            {"key": "cancel", "label": "同意，关掉"},
            {"key": "again", "label": "还是要做"},
            REASSIGN,
        ]
    ask = make_ask(
        kind=kind,
        to_user_id=owner.id,
        question=clip(question, SUMMARY_MAX),
        options=options,
        other=False,
    )
    helper = (row.ask or {}).get("helper") or {}
    closing_soon: dict[str, Any] = {
        UNNEEDED: True,
        CLOSE_AT: after_workdays(now(), CLOSE_AFTER_WORKDAYS).isoformat(),
        # 他点「不用做」的那张卡：关掉以后结果也写回去。
        "person_ask_id": (row.ask or {}).get("id"),
    }
    row.ask = {
        **ask,
        **_plan_of(row),
        "said": f"{name}：{text}",
        "person_id": str(person.id),
        **(closing_soon if unneeded else {}),
        # 原来由 AI 员工牵头的：再问一次、自己做时还能交回它（见 _resumer）。
        **({"helper": helper} if helper.get("resume") else {}),
    }
    row.status = "waiting"
    row.waiting_on = {
        "kind": "human",
        "user_id": str(owner.id),
        "human_text": clip(line, SUMMARY_MAX),
    }


# 哪天自动通过。早先记在 `auto_pass_at` 里：旧版只看那个日期、到点就通过，换个名字，退回旧版时
# 才不会绕过现在的各项检查。
PASS_AT = "pass_at"


def review_times() -> dict[str, Any]:
    """验收卡上记的：到什么时候没人验收就自动通过，前一天提醒过没有。"""
    return {PASS_AT: (now() + AUTO_PASS_AFTER).isoformat(), "reminded": False}


def ask_review(row: WorkTask, to_user_id: uuid.UUID, result: str) -> dict[str, Any]:
    ask = make_ask(
        kind="review",
        to_user_id=to_user_id,
        question=clip(f"「{row.title}」已交付：{result}。通过吗？", SUMMARY_MAX),
        options=REVIEW_OPTIONS,
    )
    # 人交付的一直等人验收，不自动通过。
    return ask | review_times() if row.assignee_bot_id is not None else ask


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
    reviewer = reviewer_of(row)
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

# 处理人点「已完成」；需求方点「我来处理」或选一位建议人选（key 是 user:<id>）。
# 卡住是要人二选一（如发不发布）时，员工给出选项（key 是 choice:<序号>），卡上不出「已完成」。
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
    steps: dict[str, str] | None = None,
) -> dict[str, Any]:
    """`steps`：要他做什么（todo）、去哪做（where），写在卡上。"""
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
        options=[{"key": HANDLED, "label": "已完成"}],
        why="做完点「已完成」，或写一句补充，AI 员工会接着做",
    )
    return {
        **ask,
        "reason": reason,
        **({"human_only": human_only} if human_only else {}),
        **({"steps": steps} if steps else {}),
    }


def ask_self(ask: dict[str, Any], to_user_id: uuid.UUID) -> dict[str, Any]:
    """请他批准的事他要自己做：做完点「已完成」，AI 员工接着做后面的。"""
    action = str(ask["action"])
    mine = make_ask(
        kind="handle",
        to_user_id=to_user_id,
        question=clip(f"你自己做：{action}", ANSWER_MAX),
        options=[{"key": HANDLED, "label": "已完成"}],
        why="做完点「已完成」，AI 员工会接着做后面的",
    )
    kept = {key: ask[key] for key in ("proposal", "context") if ask.get(key)}
    return {**mine, **kept, "reason": action, "holds": True}


def holds(row: WorkTask) -> bool:
    """停在等人批准、或批准的事他在自己做：答复后执行员工自己接着做，不算有了结果，不交回上级。"""
    return bool((row.ask or {}).get("holds"))


def asks_him(row: WorkTask) -> bool:
    """这一件是问人的问题（含验收卡、合并卡、发布卡），不是派给他做的事。"""
    return (row.brief or "").startswith("[问题]\n")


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
    steps: dict[str, str] | None = None,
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
        **({"steps": steps} if steps else {}),
    }


def stuck(
    row: WorkTask,
    reason: str,
    *,
    handler: User | None,
    candidates: list[User],
    choices: list[str] | None = None,
    human_only: str = "",
    steps: dict[str, str] | None = None,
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
        row.ask = ask_pick(owner, reason, candidates[:CANDIDATES_MAX], choices, human_only, steps)
    else:
        row.ask = ask_handle(owner, reason, choices, human_only, steps)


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
    code: str | None = None,
) -> WorkTask:
    """人建任务（网页上，或在 AI 员工私聊里确认建立）：建的人就是发起人和代表人。

    `via`：业务系统以这个人的名义建的，写明是哪个系统。
    `code`：沿用上一次没建成时取到的编号，不给就取新的。"""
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
    if code:
        row.code = code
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


async def shipping_below(session: AsyncSession, row: WorkTask) -> list[str]:
    """下面平台正在合并、发布的（点过同意还没做完，见 ship）。"""
    from coreman.core.work_tasks import cascade, progress

    below = await cascade.open_descendants(session, row)
    return [c.code for c in below if progress.shipping(c)]


async def _drops_shipping(
    session: AsyncSession, row: WorkTask, user: User, ask: dict[str, Any], option: str
) -> bool:
    """这一下会结束整件事、连带取消平台正在做的合并或发布：第一次点只写明后果，再点一次才算。"""
    ends = (
        option in ("pass", PASS_ONLY["key"])
        or (option == DONE and not others_review(row, user.id))
        or (option == UNNEEDED and option in closing(row, ask))
    )
    if ask["kind"] not in (ACCEPT, "review") or not ends or ask.get("ship_warned"):
        return False
    if not (codes := await shipping_below(session, row)):
        return False
    row.ask = {
        **ask,
        "id": uuid.uuid4().hex,
        "ship_warned": True,
        "noted": f"{'、'.join(codes)} 平台还在合并、发布，没有做完：现在结束这件事就不再跟了，"
        "已经触发的发布也停不下来。确定不等就再点一次",
    }
    return True


async def assign(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    target: Assignee,
    *,
    note: str = "",
    review_required: bool | None = None,
    via: str = "",
    resume_by: Bot | None = None,
    managed: bool = False,
    stopping: bool = False,
) -> WorkTask:
    """指派或转交（AI 员工牵头的转给人见 `handover`）。交给 AI 员工时等人叫它开工
    （叫开工的人成为代表人，见 `start_refusal`）；先记转交人为代表人。要验收时默认由创建人验收：
    创建人是提需求的人。`via` 见 `create`。
    `resume_by`：整件事刚从这位 AI 员工手上交给人，卡上留着「交给 AI 接着做」。
    `managed`：调用方核对过他能管整件事，下面这件不用再看。
    `stopping`：下面没结束的调用方接着就停掉，点过同意、还没做完的合并和发布不会自己接着做。"""
    by = f"{via}（{name_of(user)}）" if via else name_of(user)
    if not managed:
        _manage(row, user)
    _open(row)
    from coreman.core.work_tasks import stop  # 它引用本模块

    stop.refuse_shipping(row)
    if asks_him(row):
        # 当成一件事派出去，问题（可能是合并卡、发布卡）就没了。
        raise WorkTaskError(409, "这是在问人的问题：只能换个人来答，不能当任务派")
    unsettled.drop(row)
    note = _require(note, "交接说明", BRIEF_MAX, required=False)
    paused = (row.waiting_on or {}).get("kind") == "paused"
    if paused and not stopping and await shipping_below(session, row):
        # 改派会清掉暂停，点过同意、停在半路的合并和发布就自己接着做了。
        raise WorkTaskError(
            409,
            f"{row.code} 暂停着，下面还有点过同意没做完的合并、发布："
            "先在进展卡或任务页上点「继续推进」，或取消",
        )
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
        if resume_by is None:
            resume_by = await _resumer(session, row, target.id)
        person = await active_user(session, target.id)
        if row.assignee_user_id == person.id:
            raise WorkTaskError(409, f"任务已经在{name_of(person)}手上")
        await stop.stop_turns(session, row, f"{row.code} 转交给了{name_of(person)}")
        row.assignee_user_id, row.assignee_bot_id = person.id, None
        row.claimed_at, row.waiting_on, row.closed_at = None, None, None
        if review_required is not None:
            row.review_required = review_required
        if person.id == user.id and not via:
            # 指派给自己就是他自己做。业务系统建的不算：他本人还不知道，照发给他的卡写。
            await ask_own(session, row, person.id, resume_by=resume_by)
        else:
            row.status = "todo"
            row.ask = await hand_card(session, row, person.id, by, note, resume_by=resume_by)
            if held_by == user.id:
                # 被派的人转给了别人：告诉提出人一声（见 cards.sync）。
                row.ask["passed_by"] = str(user.id)
        after = name_of(person)
    # 两种写法都写明是谁做的：「张三把这件事交给 X」「张三：甲 → 乙」。
    text = f"{by}：{before} → {after}" if before != UNASSIGNED else f"{by}交给{after}"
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
    # 点了「交给 AI 试试」：交给它的说明。
    try_note: str | None = None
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
    if ask["kind"] == ACCEPT:
        # 早先发出去的卡、命令行和接口上的「接受」一直有效。
        keys.add(ACCEPT)
    if option not in keys:
        raise WorkTaskError(422, "没有这个选项")
    text = _require(text, "补充说明", ANSWER_MAX, required=option in NEEDS_TEXT)
    if option in NEEDS_ASSIGNEE:
        if assignee is None:
            raise WorkTaskError(422, "请选交给谁")
        if option == TRANSFER["key"] and assignee.kind != "human":
            raise WorkTaskError(422, "只能转给同事；要交给 AI 员工，点「不该我做」并写明建议交给谁")
        await assign(session, row, user, assignee, note=text, review_required=row.review_required)
        return Answered()
    if option == RECEIVED:
        if user.id != ask_to(row):
            raise WorkTaskError(403, "只有他本人能点「收到」")
        row.ask = {**ask, "received_at": now().isoformat()}
        said = f"{name_of(user)}收到了" + (f"：{text}" if text else "")
        about = {"by": str(user.id), "text": text, "channel": channel}
        human_event(session, row, user, RECEIVED, said, about)
        return Answered()
    if option == ACCEPT and ask.get("own"):
        return Answered()  # 已经是他自己在做，卡还在他手上
    fallback = "我自己做" if option == ACCEPT else other_label(row, ask)
    label = next((o["label"] for o in options if o["key"] == option), fallback)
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
    if await _drops_shipping(session, row, user, ask, option):
        return Answered()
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
    paused = row.status == "waiting" and (row.waiting_on or {}).get("kind") == "paused"
    if paused and (holds(row) or (row.assignee_bot_id is None and option != DONE)):
        # 暂停中不推进，回答不生效：问题留着、写明怎么办。换一个新编号，卡片重画。
        # 由人负责的那件一样，别的回答会改掉状态、等于解除了暂停；他说做完了的照常收尾。
        row.ask = {
            **ask,
            "id": uuid.uuid4().hex,
            "noted": "刚才任务在暂停，回答没有生效：先在进展卡或任务页上点「继续推进」，再回答",
        }
        return result
    if kind == "question":
        # AI 员工问的问题：选项和「其他」都是答复，这件小事就此完成，答复原文交回问的员工。
        # 代答时结果里带上实际回答的人（子任务的承接人仍是被问的人）。
        # 合并卡、发布卡上点了同意：配了平台去做时先不交回，平台做完带上结果再交回（见 ship）。
        action, manual = None, ""
        if ask.get("merge") or ask.get("release"):
            from coreman.core.chat.dispatch import is_lead
            from coreman.core.work_tasks import delivery, ship

            how = text if channel == "github" else ""
            action = await ship.hold(session, row, user, option, how=how, channel=channel)
            if action is None:
                led = is_lead(await delivery.root_of(session, row))
                manual = ship.manual_note(ask, option, led=led)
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
    if kind == ACCEPT and option == DONE:
        await _deliver(session, row, user, who, text, detail)
        return result
    if kind == ACCEPT and option == TRY_AI:
        result.try_note = await _try_ai(session, row, user, who, text, detail)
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
        elif option == "decline":
            said = f"{who}说这一步不该他做，换合适的人或别的办法，不要原样再找他"
        elif option == UNNEEDED:
            said = (
                f"{who}说这一步不用做。认同就跳过它接着做；不认同先问需求负责人要不要做，"
                "不要原样再找他"
            )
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
            person.id,
            reason,
            ask.get("choices"),
            str(ask.get("human_only") or ""),
            ask.get("steps"),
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
            resumer = await _resumer(session, row, person.id)
            row.ask = await hand_card(
                session, row, person.id, name_of(user), text, resume_by=resumer
            )
            if ask.get(UNNEEDED):
                row.ask["insisted"] = str(person.id)
        elif option == SELF:
            await ask_own(session, row, user.id, said=str(ask.get("said") or ""))
        else:
            row.status, row.closed_at = "cancelled", now()
            row.ask, row.waiting_on = None, None
        human_event(session, row, user, f"{kind}_{option}", line, detail)
        return result
    owner = None
    if kind == ACCEPT and option in ("decline", UNNEEDED, OTHER) and not bot_subtask(row):
        owner = await owner_of(session, row)
    asked_person = await session.get(User, ask_to(row)) if owner is not None else None
    if owner is not None and asked_person is not None:
        if option == UNNEEDED:
            if owner.id == asked_person.id:
                row.status, row.closed_at = "cancelled", now()
                row.ask, row.waiting_on = None, None
            elif ask.get("insisted") == str(asked_person.id):
                # 来回过一次了：不再退回，请两个人直接说。
                row.ask = {
                    **ask,
                    "id": uuid.uuid4().hex,
                    "noted": clip(
                        f"{name_of(owner)}说过还是要做，不再来回退：请直接找他商量，"
                        f"说好不做由他取消。你写的理由：{text}",
                        200,
                    ),
                }
            else:
                ask_owner(row, owner, asked_person, UNNEEDED, text)
            human_event(session, row, user, f"accept_{option}", line, detail)
            return result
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
        if kind == ACCEPT and bot_subtask(row):
            # AI 员工派给他的事：他写了自己的话（例如直接给了要的东西），算有了结果，交回
            # 派活的员工判断解决没有（平台在收尾时交回上级）。卡还留着，他之后照样可以点「已完成」。
            row.status = "waiting"
            row.waiting_on = {
                "kind": "human",
                "user_id": str(user.id),
                "human_text": clip(f"{who}回复：{text}", SUMMARY_MAX),
            }
        return result
    if kind == ACCEPT:
        if option == ACCEPT:
            holder, said = ask_to(row), str(ask.get("said") or "")
            await ask_own(session, row, holder or user.id, said=said, since=held_since(ask))
        else:
            row.assignee_user_id, row.ask, row.status = None, None, "waiting"
            back = row.principal_user_id or row.requester_user_id
            row.waiting_on = {
                "kind": "human",
                "user_id": str(back) if back else None,
                "human_text": clip(
                    f"{name_of(user)}说不用做：{text}"
                    if option == UNNEEDED
                    else f"{name_of(user)}说不该他做：{text}，等重新指派",
                    SUMMARY_MAX,
                ),
                **({UNNEEDED: True} if option == UNNEEDED else {}),
            }
    elif kind == "review":
        if option in ("pass", PASS_ONLY["key"]):
            finish(row, "")
        else:
            row.ask, row.closed_at, row.waiting_on = None, None, None
            if row.assignee_user_id:
                await ask_own(
                    session,
                    row,
                    row.assignee_user_id,
                    said=f"{who}退回：{text}",
                    sent_by=user.id,
                )
            else:
                row.status = "todo"
            if row.assignee_bot_id:
                result.rerun_note = text
    if option == PASS_ONLY["key"]:
        option = "pass"  # 也是通过：后续做不做看这条里选的是哪一项（见 aftercare.offered）
    human_event(session, row, user, f"{kind}_{option}", line, detail)
    return result


# 「交给 AI 试试」交过去时一起带上的话。
TRY_NOTE = (
    "这件事原来派给人做，他想让你先试。先核对现状再动手：说明写了有一阵子，背景可能过期，"
    "也可能已经有人做过一部分。能做的就做完、核对过再交付；要合并代码、把代码发布到测试以外的环境，"
    "仍要走合并卡、发布卡，他点的这一下不算同意；"
    "试过确实做不了，写明试了什么、报什么错，再交回给他。"
)


RESUME_NOTE = (
    "这件事中间由他自己负责了一段。先看「经过」、各个子任务和没答的问题现在怎样，再从现在的状态接着推，"
    "不要重做他已经做完的；要合并代码、把代码发布到测试以外的环境，仍要走合并卡、发布卡，"
    "他点的这一下不算同意。"
)


def _try_text(who: str, text: str, human_only: str, resume: bool) -> str:
    if resume:
        return (
            f"{who}点了「交给 AI 接着做」"
            + (f"，补充：{text}" if text else "")
            + f"。\n{RESUME_NOTE}"
        )
    lines = [f"{who}点了「交给 AI 试试」" + (f"，补充：{text}" if text else "") + "。", TRY_NOTE]
    if human_only:
        lines.append(f"当时写的只能由人做的原因：{human_only}")
    return "\n".join(lines)


async def _try_ai(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    who: str,
    text: str,
    detail: dict[str, Any],
) -> str | None:
    """「交给 AI 试试」：以点的人的身份交给卡上写的那位 AI 员工。调度员自己不动手，拆给人的事交回
    它在推的上级任务，由它派给合适的员工；这时返回 None，收尾时照子任务有了结果交回。"""
    ask = row.ask or {}
    bot = await session.get(Bot, uuid.UUID(ask["helper"]["bot_id"]))
    if bot is None:
        raise WorkTaskError(422, "AI 员工不存在")
    resume = bool(ask["helper"].get("resume"))
    note = _try_text(who, text, str(ask.get("human_only") or ""), resume)
    parent = await session.get(WorkTask, row.parent_id) if row.parent_id else None
    up = parent is not None and parent.assignee_bot_id == bot.id and bot.group_role == "dispatcher"
    if up:
        note += (
            "\n你自己不动手：用 create_task 派给合适的 AI 员工，"
            f"on_behalf_of 填 {user.id}（以他的身份做），派出去后用 cancel_task 收掉这一件；"
            "没有合适的，用 ask_human 告诉他为什么。"
        )
        try:
            await usable_bot(session, bot.id, user.id)
        except WorkTaskError as exc:
            noted = clip(f"没能交给 AI 员工：{exc.message}", 200)
            row.ask = {**ask, "id": uuid.uuid4().hex, "noted": noted}
            return None
    human_event(
        session,
        row,
        user,
        "accept_try_ai",
        f"{who}：交给{bot.name}{'接着做' if resume else '试试'}" + (f"，{text}" if text else ""),
        {**detail, "bot_id": str(bot.id), "note": note},
    )
    row.ask, row.waiting_on = None, None
    if up:
        row.status = "waiting"
        row.waiting_on = {
            "kind": "human",
            "user_id": str(user.id),
            "human_text": clip(f"{who}想让 AI 先试，等{bot.name}安排", SUMMARY_MAX),
            # 轮到 AI 员工安排，不算还在等他（见 needs_me）。
            "trying": True,
        }
        return None
    row.assignee_user_id, row.assignee_bot_id = None, bot.id
    drive(row, user.id)
    row.status, row.claimed_at, row.start_mode = "todo", None, "auto"
    return note


# ---- 其余动作 ------------------------------------------------------------------------------


async def comment(session: AsyncSession, row: WorkTask, user: User, text: str) -> None:
    text = _require(text, "评论", COMMENT_MAX)
    human_event(session, row, user, "comment", f"{name_of(user)}：{text}", {"text": text})


async def _deliver(
    session: AsyncSession, row: WorkTask, user: User, who: str, text: str, detail: dict[str, Any]
) -> None:
    """他点了「已完成」：要别人验收的进待验收，不要的直接完成。没写结果说明的写明没写，
    在等它的 AI 员工才知道要自己核对。"""
    from coreman.core.work_tasks import cascade

    result = text or f"{who}点了「已完成」，没写结果说明"
    line = f"{who}已完成" + (f"：{text}" if text else "")
    if others_review(row, user.id):
        to_review(row, result)
        if row.ask and (left := [c.code for c in await cascade.open_descendants(session, row)]):
            row.ask = {**row.ask, "left": left}
    else:
        if row.review_required:
            line += "（验收人就是他自己，不再另外验收）"
        finish(row, result)
    human_event(session, row, user, "delivered", line, {**detail, "result": text})


async def complete(session: AsyncSession, row: WorkTask, user: User, result: str) -> None:
    """人类执行人点「已完成」：要验收的进待验收，不要的直接完成。结果说明可以不写。"""
    if row.origin_ref:
        raise WorkTaskError(409, "这是自动记下的记录，请在原处处理")
    if row.assignee_user_id != user.id:
        raise WorkTaskError(403, "只有执行人能点「已完成」")
    if row.status not in HELD:
        raise WorkTaskError(409, "任务不在进行中")
    if asks_him(row):
        # 问他的问题、合并卡、发布卡都要在卡上答：点「已完成」绕不过去。
        raise WorkTaskError(409, "这是在问你的问题：在卡片或任务页上选一项回答，不能点「已完成」")
    result = _require(result, "结果", SUMMARY_MAX, required=False)
    await _deliver(session, row, user, name_of(user), result, {})


async def cancel(
    session: AsyncSession, row: WorkTask, user: User, reason: str, base_url: str = ""
) -> None:
    _manage(row, user)
    _open(row)
    reason = _require(reason, "取消原因", REASON_MAX)
    from coreman.core.work_tasks import progress, ship, stop  # 它们引用本模块

    stop.refuse_shipping(row)
    await stop.refuse_shipping_below(session, row)
    await stop.stop_turns(session, row, f"{row.code} 已取消")
    was, line = row.waiting_on or {}, f"{name_of(user)}取消：{reason}"
    # 取消的就是点过同意、平台还没做完的那件：写明做到哪，告诉点过同意的人。
    halfway = ship.dropped(row) if progress.shipping(row) else ""
    row.status, row.ask, row.waiting_on, row.closed_at = "cancelled", None, None, now()
    detail = {"reason": reason, **({"platform": halfway} if halfway else {})}
    human_event(session, row, user, "cancelled", line, detail)
    if halfway:
        await ship.tell_dropped(session, row, was, f"{line}；{halfway}", str(user.id), base_url)


async def reopen(session: AsyncSession, row: WorkTask, user: User, reason: str = "") -> None:
    _manage(row, user)
    if row.status not in ("done", "cancelled"):
        raise WorkTaskError(409, "只有已完成或已取消的任务能重开")
    if asks_him(row):
        # 问题的选项已经没了，重开只会留一件点不掉的事。
        raise WorkTaskError(409, "这是问人的问题，不能重开：在原来那件事里评论，让 AI 员工再问一次")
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
        said = f"{name_of(user)}重开" + (f"：{reason}" if reason else "")
        await ask_own(session, row, row.assignee_user_id, said=said, sent_by=user.id)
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
                before = row.ask or {}
                row.ask = ask_review(row, to, row.summary)
                row.ask |= {k: before[k] for k in ("follow", "left") if before.get(k)}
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


def _ship_stuck() -> Any:
    """点过同意的合并、发布又停下来等人的（见 ship_wait.waits）；平台正在做的不算。"""
    waiting = WorkTask.waiting_on
    return and_(
        ~waiting.has_key("paused"),
        or_(
            waiting["state"].astext == "token",
            waiting["memo"]["confirm_at"].astext.is_not(None),
            waiting["memo"]["blocked"].astext.is_not(None),
        ),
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
                # 我点过了、停在等平台或等 AI 员工安排的，也不用我处理。
                or_(WorkTask.status != "waiting", WorkTask.ask["id"].astext.is_not(None)),
            ),
            # 先定下、发给我看的（见 is_notice）已经完成，不用我处理。
            and_(WorkTask.status.in_(WORK_TASK_OPEN), WorkTask.ask["to_user_id"].astext == me),
            and_(
                WorkTask.status == "waiting",
                WorkTask.waiting_on["user_id"].astext == me,
                ~WorkTask.waiting_on.has_key("trying"),
                or_(WorkTask.waiting_on["kind"].astext != "ship", _ship_stuck()),
            ),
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
# 停在等平台把测试系统的一批写操作执行完：球不在人手里，也不在 AI 员工手里。
WRITING = "writes"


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
    if row.status == "waiting" and (row.waiting_on or {}).get("kind") == "paused":
        # 暂停前没答的卡还在，但这时回答不生效：先写暂停。
        return f"{(row.waiting_on or {}).get('human_text')}，要接着做点「继续推进」"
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
        if row.ask.get("own"):
            return f"{to}在做，做完点「已完成」"
        if row.ask.get("received_at"):
            return f"{to}已收到，做完点「已完成」"
        if row.ask.get("kind") == ACCEPT:
            return f"等{to}批准" if row.ask.get("proposal") else f"等{to}做，做完点「已完成」"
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
