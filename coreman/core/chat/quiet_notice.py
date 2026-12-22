"""一轮很久没有新动作时主动发的提醒：停在哪一步、后面还排着几条，让提问人选继续等还是停下。

流式卡片是原地刷新，标了「没有新动作」也不会弹通知；用户切走、或者往下又发了几条消息之后就
看不到。所以满 `liveness.QUIET_NOTIFY_SECONDS` 另发一条，每轮只发一次。
卡片的 task_id 是 `quiet@<没动静的那一轮的任务 id>`，飞书与企微共用。
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import liveness
from coreman.core.db.models import Task
from coreman.core.i18n.messages import msg

CARD_PREFIX = "quiet@"
WAIT = "quiet_wait"
STOP = "quiet_stop"
_TASK_ID = re.compile(r"quiet@([1-9][0-9]{0,18})")
# 不是真人直接发来、等着看回复的轮次：插话、调度、协作、任务平台与业务系统的任务，各有各的进度。
# 写进后台阶段进程的一轮（live_join）停下会连带停掉后台任务，只用流式卡片上带确认的「停止」。
_NOT_FOR = (
    "origin",
    "collaboration_id",
    "human_collaboration_id",
    "work_task_id",
    "api_task_id",
    "live_join",
)


def card_task_id(task_id: int) -> str:
    return f"{CARD_PREFIX}{task_id}"


def parse_card_task_id(value: str) -> int | None:
    match = _TASK_ID.fullmatch(value)
    return int(match.group(1)) if match else None


def applies_to(task: Task) -> bool:
    return (
        task.kind == "chat"
        and bool(task.payload.get("platform_user_id"))
        and not any(task.payload.get(key) for key in _NOT_FOR)
    )


async def waiting_behind(session: AsyncSession, task: Task) -> list[int]:
    """同一个人排在这一轮后面的消息（任务 id，按先后）。"""
    rows = await session.scalars(
        select(Task.id)
        .where(
            Task.bot_id == task.bot_id,
            Task.session_key == task.session_key,
            Task.kind == "chat",
            Task.status == "queued",
            Task.cancel_requested_at.is_(None),
            Task.id > task.id,
            Task.payload["platform_user_id"].astext == str(task.payload.get("platform_user_id")),
        )
        .order_by(Task.id)
    )
    return list(rows)


def notice_card(
    platform: str, task_id: int, *, minutes: int, step: str, waiting: int, locale: str = "zh"
) -> dict[str, Any]:
    tid = card_task_id(task_id)
    title = msg("quiet_title", locale, m=minutes)
    step = liveness.clip(step, liveness.SUMMARY_CHARS)
    shown = liveness.escape_markdown(step) if platform == "feishu" else step
    lines = [msg("quiet_step", locale, step=shown)] if step else []
    if waiting:
        lines.append(msg("quiet_waiting", locale, n=waiting))
    lines.append(msg("quiet_ask", locale))
    body = "\n".join(lines)
    stop = msg("quiet_opt_stop_next" if waiting else "quiet_opt_stop", locale)
    if platform == "wecom":
        return {
            "card_type": "button_interaction",
            "source": {"desc": msg("card_source_ai", locale)},
            "main_title": {"title": title},
            "sub_title_text": body,
            "button_list": [
                {"text": msg("quiet_opt_wait", locale), "style": 1, "key": WAIT},
                {"text": stop, "style": 2, "key": STOP},
            ],
            "task_id": tid,
        }

    def button(key: str, label: str, kind: str) -> dict[str, Any]:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": kind,
            "width": "fill",
            "behaviors": [{"type": "callback", "value": {"task_id": tid, "event_key": key}}],
        }

    return {
        "schema": "2.0",
        "header": {"template": "orange", "title": {"tag": "plain_text", "content": title}},
        "body": {
            "elements": [
                {"tag": "markdown", "content": body},
                button(WAIT, msg("quiet_opt_wait", locale), "primary"),
                button(STOP, stop, "default"),
            ]
        },
        "task_id": tid,
    }
