"""私聊里建任务：AI 员工提议，平台暂存参数，在这个私聊里发确认卡，建的人点确认才建。

任务对所有成员可见，私聊里的内容不能随手带出去，所以每次都由建的人在卡上核对（卡片内容取自
实际参数，不用模型写的描述）。必须指定接手人；派给 AI 员工的建好后不开工，要有人叫它开工。
见 docs/superpowers/specs/2026-11-29-private-chat-create-task.md。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import (
    WORK_TASK_PRIORITIES,
    Bot,
    InboundEvent,
    InteractionState,
    Task,
    User,
    WorkTask,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service
from coreman.core.work_tasks.service import (
    BRIEF_MAX,
    SUMMARY_MAX,
    TITLE_MAX,
    Assignee,
    WorkTaskError,
    clip,
    name_of,
)

CARD_EVENT = "work_task_create"
KIND = "work_task_create"
TTL = timedelta(hours=24)
# 每人同一时刻最多这么多张没处理的建任务确认卡。
MAX_OPEN_PER_USER = 5
CARD_BRIEF_MAX = 1500
PRIORITY_LABELS = {"normal": "普通", "high": "高", "urgent": "紧急"}
PENDING = {
    "status": "pending_confirmation",
    "hint": (
        "确认卡会在你这条回复之后单独发到这个私聊（在回复下方），对方核对后点「确认建立」才会建。"
        "说一句请他核对，然后结束本轮；"
        "不要说任务已经建好，也不要给编号。"
    ),
}


@dataclass(frozen=True)
class Draft:
    title: str
    summary: str
    brief: str
    priority: str
    assignee: Assignee

    def as_state(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "summary": self.summary,
            "brief": self.brief,
            "priority": self.priority,
            "assignee_type": self.assignee.kind,
            "assignee_id": str(self.assignee.id),
        }

    @classmethod
    def from_state(cls, data: dict[str, Any]) -> Draft:
        return cls(
            title=str(data["title"]),
            summary=str(data["summary"]),
            brief=str(data["brief"]),
            priority=str(data["priority"]),
            assignee=Assignee(data["assignee_type"], uuid.UUID(str(data["assignee_id"]))),
        )


def _retry(message: str) -> dict[str, Any]:
    return {"error": "invalid_arguments", "stop": False, "message": message}


def parse(args: dict[str, Any]) -> Draft | dict[str, Any]:
    """把工具参数整理成草稿；不合格返回 stop=false 让员工改了再交，不替它截断。"""
    title = " ".join(str(args.get("title") or "").split())
    summary = " ".join(str(args.get("summary") or "").split())
    brief = str(args.get("brief") or "").strip()
    priority = str(args.get("priority") or "normal")
    if not title:
        return _retry("title 不能为空")
    if len(title) > TITLE_MAX:
        return _retry(f"title 最多 {TITLE_MAX} 字，请写得更精炼")
    if len(summary) > SUMMARY_MAX:
        return _retry(f"summary 最多 {SUMMARY_MAX} 字，请写得更精炼")
    if not brief:
        return _retry("brief 不能为空：写清目标、背景、要求和验收标准")
    if len(brief) > BRIEF_MAX:
        return _retry(f"brief 最多 {BRIEF_MAX} 字")
    if priority not in WORK_TASK_PRIORITIES:
        return _retry("priority 只能是 normal、high、urgent")
    raw = args.get("assignee")
    if not isinstance(raw, dict) or raw.get("type") not in ("human", "bot"):
        return _retry("必须指定接手人：assignee 是 find_assignees 返回的 {type, id}")
    try:
        assignee_id = uuid.UUID(str(raw.get("id")))
    except ValueError:
        return _retry("assignee.id 要用 find_assignees 返回的 id")
    return Draft(title, summary, brief, priority, Assignee(raw["type"], assignee_id))


async def assignee_name(session: AsyncSession, draft: Draft, principal: User) -> str:
    """接手人的名字；接不了（停用、不在可用名单里）抛 WorkTaskError。"""
    if draft.assignee.kind == "bot":
        return (await service.usable_bot(session, draft.assignee.id, principal.id)).name
    return name_of(await service.active_user(session, draft.assignee.id))


def _digest(draft: Draft) -> str:
    raw = json.dumps(draft.as_state(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def card(origin_task_id: int, state_id: uuid.UUID, draft: Draft, who: str) -> dict[str, Any]:
    def button(label: str, verb: str, kind: str) -> dict[str, Any]:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": kind,
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": f"personal:{origin_task_id}",
                        "event_key": CARD_EVENT,
                        "level": f"{verb}:{state_id}",
                    },
                }
            ],
        }

    role = "AI 员工" if draft.assignee.kind == "bot" else "同事"
    brief = draft.brief
    if len(brief) > CARD_BRIEF_MAX:
        brief = brief[:CARD_BRIEF_MAX] + f"…（共 {len(draft.brief)} 字，建好后在任务页看全文）"
    lines = [
        f"标题：{draft.title}",
        f"一句话：{draft.summary or '—'}",
        f"接手人：{who}（{role}）",
        f"优先级：{PRIORITY_LABELS[draft.priority]}",
        "",
        "背景与要求：",
        brief,
    ]
    notes = ["所有成员都能在任务页看到这件事，请确认里面没有不该公开的内容。"]
    if draft.assignee.kind == "bot":
        notes.append("派给 AI 员工的任务建好后不会自己开工，要开工时再叫它。")
    notes.append("只有你能操作，24 小时内有效。")
    return {
        "schema": "2.0",
        "task_id": f"personal:{origin_task_id}",
        "header": {
            "template": "orange",
            "title": {"tag": "plain_text", "content": "确认：建任务"},
        },
        "body": {
            "elements": [
                # 参数来自模型、可能受对话内容影响：纯文本展示，不让其中的标记生效。
                {"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
                button("确认建立", "confirm", "primary"),
                button("取消", "cancel", "default"),
                {
                    "tag": "markdown",
                    "content": "<font color='grey'>" + "".join(notes) + "</font>",
                },
            ]
        },
    }


async def propose(
    session: AsyncSession, *, bot: Bot, chat_task: Task, user: User, args: dict[str, Any]
) -> dict[str, Any]:
    """校验、暂存，在这个私聊里发确认卡。同一轮同样的参数只出一张卡。"""
    draft = parse(args)
    if isinstance(draft, dict):
        return draft
    try:
        who = await assignee_name(session, draft, user)
    except WorkTaskError as exc:
        return _retry(f"{exc.message}；换一位接手人")
    event = (
        await session.get(InboundEvent, chat_task.inbound_event_id)
        if chat_task.inbound_event_id
        else None
    )
    if event is None or not event.chat_id:
        return {"error": "no_chat", "stop": True, "message": "找不到这段私聊，发不了确认卡"}
    # 按轮串行：同参数并发提议时只出一张卡。
    await session.scalar(select(Task.id).where(Task.id == chat_task.id).with_for_update())
    now = utcnow()
    live = (
        InteractionState.kind == KIND,
        InteractionState.status == "open",
        InteractionState.expires_at > now,
    )
    prefix = f"{chat_task.id}:{_digest(draft)}:"
    if await session.scalar(
        select(InteractionState.id)
        .where(*live, InteractionState.scope_key.startswith(prefix, autoescape=True))
        .limit(1)
    ):
        return dict(PENDING)
    pending = await session.scalar(
        select(func.count())
        .select_from(InteractionState)
        .where(*live, InteractionState.state["user_id"].astext == str(user.id))
    )
    if (pending or 0) >= MAX_OPEN_PER_USER:
        return {
            "error": "too_many_pending",
            "stop": True,
            "message": f"已有 {MAX_OPEN_PER_USER} 张建任务确认卡没处理，请他先确认或取消那些",
        }
    state = InteractionState(
        bot_id=bot.id,
        kind=KIND,
        # 带 uuid：上一张卡结束后同参数还能再提，不撞 (kind, scope_key) 唯一约束。
        scope_key=f"{prefix}{uuid.uuid4()}",
        state={
            "draft": draft.as_state(),
            "user_id": str(user.id),
            "chat_id": event.chat_id,
            "origin_task_id": chat_task.id,
        },
        status="open",
        expires_at=now + TTL,
    )
    session.add(state)
    await session.flush()
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task-create:{state.id}",
        target={"chat_id": event.chat_id},
        payload={"card": card(chat_task.id, state.id, draft, who)},
    )
    return dict(PENDING)


async def create(session: AsyncSession, state: InteractionState, user: User, bot: Bot) -> WorkTask:
    """确认后按暂存的草稿建任务；接手人这时接不了就抛 WorkTaskError。"""
    draft = Draft.from_state(state.state["draft"])
    return await service.create(
        session,
        user,
        title=draft.title,
        summary=draft.summary,
        brief=draft.brief,
        assignee=draft.assignee,
        priority=draft.priority,
        source="chat",
        origin_bot_id=bot.id,
    )


async def done_line(session: AsyncSession, row: WorkTask) -> str:
    """建好后卡片上的一句：派给 AI 员工的说清怎么开工。"""
    who = await service.assignee_name(session, row)
    if row.assignee_bot_id:
        return clip(
            f"已建好，派给{who}。它不会自己开工：要开工时在任务页点开工，"
            f"或跟{who}说「开工 {row.code}」。",
            200,
        )
    return f"已建好，已请{who}确认接受。"
