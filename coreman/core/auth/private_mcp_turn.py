"""为指定机器人的真实私聊签发附加证明。原始委托 JWT 仍由接收方验证。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from typing import TYPE_CHECKING

from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND

if TYPE_CHECKING:
    from coreman.core.feishu_personal.policy import Scope


def files_enabled() -> bool:
    return os.getenv("PRIVATE_MCP_FILES_V2") == "true"


def file_origin(scope: Scope) -> bool:
    """Only after policy.verified_origin_scope has resolved the original speaker."""
    task, bot, event = scope.task, scope.bot, scope.event
    return bool(
        files_enabled()
        and event
        and event.chat_type == "single"
        and event.kind == "message"
        and event.platform == bot.platform == "feishu"
        and event.id == task.inbound_event_id
        and (
            task.kind == "chat"
            or (
                task.kind == APPROVAL_RESULT_KIND
                and bot.kind == "assistant"
                and task.user_id == scope.user_id
                and scope.approved_browser_session is not None
            )
        )
        and event.bot_id == bot.id == task.bot_id
        and event.chat_id == task.session_key == scope.chat_id
        and scope.chat_id
        and not task.cancel_requested_at
        and task.payload.get("work_mode") != "discussion"
        and not any(
            task.payload.get(k)
            for k in (
                "origin",
                "collaboration_id",
                "collaboration_phase",
                "human_collaboration_id",
                "api_client",
                "api_task_id",
                "work_task_id",
            )
        )
        and event.payload.get("raw", {}).get("header", {}).get("event_type")
        in ("im.message.receive_v1", "card.action.trigger")
        and (
            bot.kind != "assistant"
            or (bot.owner_id == scope.user_id and bot.assistant_state == "active")
        )
    )


def file_proof(
    scope: Scope,
    subject: str,
    jwt: str,
    expires_at: int,
    *,
    decision: tuple[str, str, str] | None = None,
) -> str:
    key = os.getenv("PRIVATE_MCP_TURN_KEY", "")
    if (
        len(key) < 32
        or not subject
        or jwt.count(".") != 2
        or not file_origin(scope)
        or scope.event is None
    ):
        raise ValueError("private_origin_required")
    claims: dict[str, str | int] = dict(
        sub=subject,
        employee_id=str(scope.bot.id),
        chat_id=scope.chat_id,
        task_id=str(scope.task.id),
        exp=expires_at,
    )
    if scope.bot.kind == "assistant":
        claims["assistant_owner"] = subject
    else:
        # For the owner's revocation UI only. The stable authorization key is employee_id.
        claims["employee_name"] = "".join(c for c in scope.bot.name if c.isprintable())[:80]
    if str(scope.bot.id) == os.getenv("PRIVATE_MCP_BOT_ID"):
        claims["designated"] = True
        reply = deletion_reply(scope.event.payload)
        match = re.fullmatch(r"确认删除[ ]+([0-9a-fA-F]{12})", reply.strip())
        if (
            match
            and not decision
            and scope.task.kind == "chat"
            and scope.event.payload["raw"]["header"]["event_type"] == "im.message.receive_v1"
        ):
            claims["delete_code"] = match.group(1).lower()
    if decision:
        claims["decision_id"], claims["kind"], claims["decision"] = decision
    raw = json.dumps(claims, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    mac = hmac.digest(key.encode(), f"cm-private-v2:{body}:{jwt}".encode(), "sha256").hex()
    return f"cmpriv2.{body}.{mac}.{jwt}"


def attest_private_turn(
    issued: dict[str, str],
    *,
    bot_id: str,
    single: bool,
    direct: bool,
    confirmation_text: str = "",
) -> dict[str, str]:
    if (
        files_enabled()
        or not single
        or not direct
        or not bot_id
        or bot_id != os.getenv("PRIVATE_MCP_BOT_ID")
    ):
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
