"""飞书群里「先发附件、再单独 @」：把同一个人 @ 之前刚发的图片、文件带进这一轮。

飞书里文件、图片不能和 @ 写在同一条消息里，大家习惯先把文件丢进群、再单独发一条 @ 员工。
那几条附件消息没有 @，只有开了群聊旁听的员工会把它们落进 `inbound_events`（只记账、不建
对话任务）；@ 的那条自己只有一句话甚至是空的，员工就看不到附件。

这里只在 @ 的这条自己不带附件、也没有引用时才找：同一个员工、同一个群、同一个话题、同一个
发话人，往前 `WINDOW` 以内、上一次 @ 之后的附件消息。没开旁听的员工收不到没 @ 的群消息，
找不到就照旧。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.db.models import InboundEvent

# 发完附件到单独 @ 之间通常就几十秒；放宽到 10 分钟，再久就不像是同一件事了。
WINDOW = timedelta(minutes=10)
# 与合并转发展开的上限一致（见 feishu_quote）。
MAX_IMAGES = 9
MAX_FILES = 5
_SCAN = 30


def wants_lead_in(event: InboundEvent, parts: list[dict[str, Any]]) -> bool:
    """这条 @ 自己不带附件、不是引用：才去找它前面刚发的附件。"""
    payload = event.payload or {}
    context = event.reply_context or {}
    return (
        event.platform == "feishu"
        and event.chat_type == "group"
        and bool(payload.get("mentions_bot"))
        and bool(event.sender_platform_user_id)
        and not context.get("parent_id")
        and not context.get("self_render")
        and not any(p.get("type") in {"image", "file", "audio", "quote"} for p in parts)
    )


async def find(session: AsyncSession, event: InboundEvent) -> list[dict[str, Any]]:
    """按时间先后返回 @ 之前刚发的图片、文件 part（ref 指向各自的消息）。"""
    rows = (
        await session.scalars(
            select(InboundEvent)
            .where(
                InboundEvent.bot_id == event.bot_id,
                InboundEvent.chat_id == event.chat_id,
                InboundEvent.sender_platform_user_id == event.sender_platform_user_id,
                InboundEvent.kind == "message",
                InboundEvent.id < event.id,
                InboundEvent.received_at >= event.received_at - WINDOW,
            )
            .order_by(InboundEvent.id.desc())
            .limit(_SCAN)
        )
    ).all()
    # 个人助理的入站内容在库里是密文：scalars 取整行不会自动还原。
    await sealed.open_rows(session, rows)
    thread = (event.reply_context or {}).get("thread_id")
    picked: list[list[dict[str, Any]]] = []
    images = files = 0
    for row in rows:
        payload = row.payload or {}
        if (row.reply_context or {}).get("thread_id") != thread:
            continue
        if payload.get("mentions_bot"):
            # 上一次 @ 之前的附件属于上一轮。
            break
        found: list[dict[str, Any]] = []
        for part in payload.get("parts") or []:
            if not isinstance(part, dict):
                continue
            ref = part.get("ref")
            if not isinstance(ref, dict) or ref.get("message_id") != row.platform_msg_id:
                continue
            if part.get("type") == "image" and images < MAX_IMAGES:
                images += 1
                found.append({"type": "image", "ref": dict(ref)})
            elif part.get("type") == "file" and files < MAX_FILES:
                files += 1
                found.append({"type": "file", "ref": dict(ref), "filename": part.get("filename")})
        if found:
            picked.append(found)
    return [part for group in reversed(picked) for part in group]
