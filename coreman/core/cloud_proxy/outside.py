"""外部系统的写操作确认有了结果：在发起它的那个对话（或定时执行）里叫员工回来接着做。

外部系统（如公司的 MCP 服务）执行写操作前要本人在它那边确认一次，员工等不到就结束了这一轮。结果经
审批结果回调送来（api/routers/approval_callback.py），带着建单那次调用的令牌编号：令牌是平台按轮签的，
由签发记录（business_token_issues）查回是哪一轮。续接与云服务审批同一套（resume.py）：记一行挂起单，
`product` 写 CONFIRM。平台不替它执行：员工用同样的参数再调用一次，由外部系统重新核对。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.chat.background_runs import OWNER_KINDS
from coreman.core.cloud_proxy import resume
from coreman.core.db.models import Bot, BusinessTokenIssue, ChatLog, Task
from coreman.core.db.models.cloud_proxy import CloudPendingApproval

TITLE_LIMIT = 200


async def origin_turn(session: AsyncSession, token_id: str) -> Task | None:
    """这枚令牌是给哪一轮签的；不是平台签的、不是给某一轮签的返回 None。"""
    task_id = await session.scalar(
        select(BusinessTokenIssue.task_id)
        .where(BusinessTokenIssue.token_id == token_id, BusinessTokenIssue.task_id.is_not(None))
        .limit(1)
    )
    return await session.get(Task, task_id) if task_id is not None else None


async def decided(
    session: AsyncSession,
    turn: Task,
    *,
    source: str,
    ref: str,
    title: str,
    status: str,
    now: datetime,
) -> bool:
    """叫回发起确认的那一轮；续不了（会话变了、不是对话或定时执行）返回 False。"""
    if (
        status not in resume.RESUME_STATUSES
        or turn.bot_id is None
        or turn.kind not in OWNER_KINDS | {"cron_run"}
    ):
        return False
    # 人发消息开的轮次，任务行上没有用户（认人在开轮时），以对话记录为准
    relay_session_id, user_id = (
        await session.execute(
            select(ChatLog.relay_session_id, ChatLog.user_id)
            .where(ChatLog.task_id == turn.id)
            .order_by(ChatLog.id.desc())
            .limit(1)
        )
    ).one_or_none() or (None, None)
    bot = await session.get(Bot, turn.bot_id)
    # 个人助理的内容不以明文落库，说明这一列不封存：只留编号，要做什么它的对话里有。
    what = "" if bot is None or is_assistant(bot) else resume.clean_reason(title)[:TITLE_LIMIT]
    number = f"{source}-{ref}"
    row = CloudPendingApproval(
        external_id=number,
        approval_id=number,
        task_id=turn.id,
        bot_id=turn.bot_id,
        user_id=turn.user_id or user_id,
        session_key=turn.session_key or "",
        origin_event_id=turn.inbound_event_id,
        origin_relay_session_id=str(relay_session_id) if relay_session_id else None,
        product=resume.CONFIRM,
        action=f"{what or '写操作'}（确认单 #{ref}）",
        request_hash="",
        status=status,
        decided_at=now,
    )
    session.add(row)
    await session.flush()
    return await resume.start(session, row) is not None
