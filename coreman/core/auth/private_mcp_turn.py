"""为指定机器人的真实私聊签发附加证明。原始委托 JWT 仍由接收方验证。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re


def attest_private_turn(
    issued: dict[str, str],
    *,
    bot_id: str,
    single: bool,
    direct: bool,
    confirmation_text: str = "",
) -> dict[str, str]:
    if not single or not direct or not bot_id or bot_id != os.getenv("PRIVATE_MCP_BOT_ID"):
        return issued
    key = os.getenv("PRIVATE_MCP_TURN_KEY", "")
    system = os.getenv("PRIVATE_MCP_SYSTEM_KEY", "")
    if len(key) < 32 or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", system):
        return issued
    # 只包装已挂载的 MCP 系统，避免把同名环境变量系统的令牌改写。
    try:
        mounts = json.loads(issued.get("COREMAN_SYSTEM_MCPS", "[]"))
    except (ValueError, RecursionError):
        return issued
    if not isinstance(mounts, list) or not any(
        isinstance(item, dict) and item.get("key") == system and item.get("url") for item in mounts
    ):
        return issued
    field = f"BOT_TOKEN_{system.upper()}"
    jwt = issued.get(field, "")
    if not jwt or jwt.count(".") != 2:
        return issued
    # 仅签名完整的本人文本回复。附件、引用、提示词和工具参数均不得充当确认。
    match = re.fullmatch(r"确认删除[ ]+([0-9a-fA-F]{12})", confirmation_text.strip())
    if match:
        code = match.group(1).lower()
        signed = f"cm-delete-v1:{code}:{jwt}".encode()
        mac = hmac.new(key.encode(), signed, hashlib.sha256).hexdigest()
        return {**issued, field: f"cmdel1.{code}.{mac}.{jwt}"}
    signature = hmac.new(key.encode(), b"cm-private-v1:" + jwt.encode(), hashlib.sha256)
    return {**issued, field: f"cmpriv1.{signature.hexdigest()}.{jwt}"}


def deletion_reply(payload: dict[str, object]) -> str:
    """只取原始入站消息中的独立文本，任务改写、引用、转发、附件和语音均不作为确认。"""
    match payload:
        case {
            "raw": {
                "header": {"event_type": "im.message.receive_v1"},
                "event": {
                    "sender": {"sender_type": "user"},
                    "message": {
                        "message_type": "text",
                        "chat_type": "p2p",
                        "content": str(raw),
                    } as message,
                },
            }
        }:
            if message.get("parent_id") or message.get("mentions"):
                return ""
            try:
                body = json.loads(raw)
            except (ValueError, RecursionError):
                return ""
            if isinstance(body, dict) and isinstance(body.get("text"), str):
                return str(body["text"])
    return ""
