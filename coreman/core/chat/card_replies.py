"""飞书回复按钮在服务端的约定：点击带来的元数据、会话类型判定、轮次开始后的置灰。

网关应答回调时只落库（3 秒窗口），会话类型按真实私聊记录判定；这一轮通过了入站的各道关
（机器人启用、白名单、身份、命令）真正开始时，worker 才排一条出站把按钮行置灰，被拒的点击
不改卡片。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import InboundEvent
from coreman.core.feishu_cards.reply_buttons import UsedRow, parse_form, parse_reply

# 点击产生的入站在 reply_context 里带这一项：被点的卡片消息、按钮行、按钮文字、提问人。
REPLY_BUTTON = "reply_button"
CLICK_EVENT = "card.action.trigger"


def is_click(payload: Mapping[str, Any]) -> bool:
    """这条入站（InboundMessage 的持久化形态）是不是卡片按钮点出来的。"""
    raw = payload.get("raw")
    header = raw.get("header") if isinstance(raw, dict) else None
    return isinstance(header, dict) and header.get("event_type") == CLICK_EVENT


def asker_click(event: InboundEvent) -> bool:
    """原始回调是提问人本人在这条入站所在会话里点的回复按钮（或提交的表单），与落库的列一致。

    回复按钮和表单发出去的话就是点击人本人的下一句话，与打字发来的消息同等对待。回调不带会话
    类型，是不是私聊由调用方另行核验。
    """
    raw = (event.payload or {}).get("raw")
    if not isinstance(raw, dict):
        return False
    header, source = raw.get("header") or {}, raw.get("event") or {}
    if not isinstance(header, dict) or not isinstance(source, dict):
        return False
    operator, context = source.get("operator") or {}, source.get("context") or {}
    action = source.get("action") or {}
    if not isinstance(operator, dict) or not isinstance(context, dict):
        return False
    if not isinstance(action, dict):
        return False
    value = action.get("value")
    click = parse_reply(value) or parse_form(value, action.get("form_value"))
    return bool(
        click is not None
        and header.get("event_type") == CLICK_EVENT
        and header.get("tenant_key")
        and header.get("app_id")
        and event.sender_open_id
        and context.get("open_chat_id") == event.chat_id
        and operator.get("open_id") == event.sender_open_id
        and operator.get("user_id") == event.sender_platform_user_id
        and click.requester == event.sender_platform_user_id
    )


def clicked(reply_context: Mapping[str, Any]) -> dict[str, Any] | None:
    meta = reply_context.get(REPLY_BUTTON)
    return meta if isinstance(meta, dict) else None


async def enqueue_used(session: AsyncSession, bot_id: uuid.UUID, event: InboundEvent) -> None:
    """这一轮开始了：排一条出站，把被点的按钮行置灰并写明谁选了什么（同一行只标一次）。"""
    meta = clicked(event.reply_context or {})
    if meta is None or not is_click(event.payload or {}):
        return
    used = UsedRow.parse({**meta, "chat_type": event.chat_type})
    mid = meta.get("message_id")
    if used is None or not isinstance(mid, str) or not mid:
        return
    await outbox.add(
        session,
        bot_id=bot_id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"feishu-reply-used:{mid}:{used.row}",
        target={"message_id": mid, "chat_id": event.chat_id},
        payload={"_reply_used": used.dump(), "_operator": event.sender_platform_user_id or ""},
    )
