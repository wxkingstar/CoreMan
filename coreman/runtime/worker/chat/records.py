"""chat_logs 记录的拼装。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from coreman.core.api_tasks import SYNTHETIC_PREFIX, WORK_SYNTHETIC_PREFIX
from coreman.core.assistants.records import is_assistant
from coreman.core.chat import solo_group
from coreman.core.chat.card_replies import is_click
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.chat.content import BuiltContent
from coreman.core.chat.tool_trace import PERSONAL_MARK
from coreman.core.db.models import CHAT_LOG_RUNNING, Task
from coreman.core.relay.sse import UsageEvent
from coreman.runtime.worker.chat.models import Intake, Verdict
from coreman.runtime.worker.context import TaskContext


def log_entry(
    ctx: TaskContext,
    intake: Intake,
    *,
    status: str,
    relay_session_id: uuid.UUID | None = None,
    response_content: str | None = None,
    tools_used: list[str] | None = None,
    tool_trace: list[dict[str, Any]] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    usage: UsageEvent | None = None,
    content: BuiltContent | None = None,
) -> ChatLogEntry:
    """拼一条 chat_logs。耗时从认领时刻起算，`response_at` 只有成功才填；进行中两者都空。

    `content` 非空时消息四列以组装结果为准：入站 parts 只认得出「有张图」，组装完才知道
    真正发给模型的是哪句提示词、引用了什么、附件多大。
    """
    now = datetime.now(UTC)
    request_at = ctx.task.claimed_at or now
    finished = status != CHAT_LOG_RUNNING
    trace = list(tool_trace or [])
    if ctx.personal_tools_turn:
        # 挂了本人的个人工具：一次没调也记上（开流时写的那一行就有，只结掉终态的收尾也留着它）。
        trace = [{"tool": PERSONAL_MARK}, *trace]
    speaker = intake.speaker
    return ChatLogEntry(
        bot_id=intake.bot.id,
        bot_key=intake.bot.bot_key,
        platform=intake.bot.platform,
        chat_type=intake.chat_type,
        message_type=content.message_type if content else intake.message_type,
        status=status,
        request_at=request_at,
        user_id=speaker.user_id,
        platform_user_id=speaker.platform_user_id,
        user_login=speaker.login_name,
        user_name=speaker.display_name,
        chat_id=intake.chat_id,
        session_key=intake.session_key,
        relay_session_id=relay_session_id,
        relay_server_id=intake.relay_id,
        model=getattr(intake, "model", None) or intake.bot.model,
        stream_id=ctx.stream_id,
        task_id=ctx.task.id,
        private=ctx.private_turn or solo_group.kept_private(ctx.task),
        # 没落库的替身（个人助理里平台自己发起的一轮）不是这个人发来的私聊消息，不算触达。
        # 任务平台开工、API 发起的合成消息不算本人私聊过（静默的一轮会话甚至是假的）。
        reach=intake.inbound.id is not None
        and not is_click(intake.inbound.payload or {})
        and not str(intake.inbound.platform_msg_id or "").startswith(
            (SYNTHETIC_PREFIX, WORK_SYNTHETIC_PREFIX)
        ),
        # chat_logs 的可见范围比一次对话大（管理台、统计、体检都读它），所以正文三列也要
        # 过一遍出站闸门：模型复述的凭据不能留在库里。
        message_content=ctx.redact(content.text if content else intake.text),
        quoted_content=ctx.redact(content.quoted_content if content else None),
        file_info=content.file_info if content else None,
        response_content=ctx.redact(response_content),
        tools_used=list(tools_used or []),
        # 个人助理的对话内容是封存的，这一列不在封存范围里：助理的轨迹不记。
        tool_trace=None if is_assistant(intake.bot) else (trace or None),
        error_code=error_code,
        error_message=error_message,
        latency_ms=int((now - request_at).total_seconds() * 1000) if finished else None,
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        cache_read_tokens=usage.cache_read_tokens if usage else None,
        cache_creation_tokens=usage.cache_creation_tokens if usage else None,
        cost_usd=None,
        response_at=now if status == "success" else None,
    )


def recorded(task: Task, verdict: Verdict) -> bool:
    """任务的终态就是这份判定写下的（看护收走、别处叫停的，状态或错误码对不上）。"""
    return (task.status, task.error_code) == (verdict.task_status, verdict.error_code)
