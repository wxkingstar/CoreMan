"""在一次对话之外，以某个成员的身份重建业务系统代理上下文。

确认卡执行、个人凭证直接投递这些路径不在模型的一轮里：按当前的授权重新算出员工能用哪些系统、
哪些允许写入，以成员本人的身份签令牌。API 与 worker 都从这里取，不再各写一份。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.system_access import SubjectUnavailable, granted_systems, token_subject
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotSystemGrant, User
from coreman.core.settings_store import SettingsStore
from coreman.core.systems_catalog import service
from coreman.core.systems_catalog.context import Context


async def issuance(
    cipher: Cipher,
    settings_store: SettingsStore,
    *,
    external_key: Any,
    providers: Any,
) -> service.Issuance:
    """业务系统令牌的签发配置：签发方名称取自设置，密钥与外部签发方取自部署配置。"""
    return service.Issuance(
        cipher=cipher,
        issuer=str(await settings_store.get("jwt_issuer", default="coreman")),
        external_key=external_key,
        providers=providers,
    )


async def member_context(
    session: AsyncSession,
    issued: service.Issuance,
    *,
    bot: Bot,
    user: User,
    task_id: int,
    caller_writes: frozenset[str] | None = None,
    owner_absent: bool = False,
) -> Context | None:
    """成员在这位 AI 员工下的代理上下文，按当前的授权重建；成员在业务系统里没有身份时为 None。

    `caller_writes`、`owner_absent` 沿用发起那一轮的限制（业务系统任务列出的写操作、个人助理
    无人在场），由调用方从那一轮带过来。
    """
    try:
        subject = await token_subject(session, user)
    except SubjectUnavailable:
        return None
    writable = await session.scalars(
        select(BotSystemGrant.system_key).where(
            BotSystemGrant.bot_id == bot.id, BotSystemGrant.allow_write
        )
    )
    return Context(
        session=session,
        issuance=issued,
        operator=service.Operator(user=user, subject=subject, task_id=task_id, bot_id=bot.id),
        systems=await granted_systems(session, bot.id),
        writable=frozenset(writable),
        caller_writes=caller_writes,
        owner_absent=owner_absent,
        token_ttl=bot.sse_timeout_seconds,
    )
