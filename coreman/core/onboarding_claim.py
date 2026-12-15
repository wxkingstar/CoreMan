"""首次上手：引导管理员扫码建的飞书员工，扫码人第一次私聊它时认领为平台管理员。

引导管理员是本地账号，对不上飞书身份；不认领的话，扫码人自己和员工聊天时是「未知发言者」，
只发给创建者的提醒也到不了他。只在引导未完成时生效；企业微信没有扫码人身份，不认领。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.audit import record_audit
from coreman.core.chat.identity import verify_feishu_event_sender
from coreman.core.contacts.feishu_source import fetch_feishu_user
from coreman.core.contacts.sync import ContactSyncService, SyncAborted
from coreman.core.contacts.types import DirectoryUser
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, FeishuAppRegistration, InboundEvent, User, UserIdentity
from coreman.core.logging import failure_fields, get_logger
from coreman.core.onboarding import is_completed
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)
Fetch = Callable[[Bot, str], Awaitable[DirectoryUser | None]]
LOOKUP_TIMEOUT = 10


async def _fetch_with_bot(cipher: Cipher, bot: Bot, user_id: str) -> DirectoryUser | None:
    """用这个员工自己的应用查通讯录：扫码建出来的应用就是扫码人企业里的应用。"""
    from coreman.core.chat.collaboration_setup import credentials

    config = credentials(bot, cipher)
    client = FeishuClient(config["app_id"], config["app_secret"])
    try:
        async with asyncio.timeout(LOOKUP_TIMEOUT):
            return await fetch_feishu_user(client, user_id)
    finally:
        await client.aclose()


async def _identity(session: AsyncSession, user_id: str) -> UserIdentity | None:
    ident: UserIdentity | None = await session.scalar(
        select(UserIdentity).where(
            UserIdentity.platform == "feishu", UserIdentity.platform_user_id == user_id
        )
    )
    return ident


async def claim_owner(
    session: AsyncSession,
    *,
    bot: Bot,
    inbound: InboundEvent,
    chat_type: str,
    store: SettingsStore,
    cipher: Cipher,
    factory: async_sessionmaker[AsyncSession],
    fetch: Fetch | None = None,
) -> bool:
    """条件都满足时把扫码人建成成员、设为平台管理员、接过这个员工的创建者，返回 True。

    成员由 `merge_one` 在它自己的会话里建好并提交；这里随后改角色与创建者并提交，
    让认领与成员行一起落库，不随本轮后面的处理回滚。调用前本会话没有写入、也不持锁，
    `merge_one` 的咨询锁不会等它。
    """
    if bot.platform != "feishu" or chat_type != "single" or inbound.kind != "message":
        return False
    # 与发言者解析同一套核对：只认当前员工应用的、前后一致的真人消息事件。
    verified = verify_feishu_event_sender(bot=bot, event=inbound, cipher=cipher)
    if verified is None or not verified.user_id:
        return False
    open_id, user_id = verified.open_id, verified.user_id
    if await is_completed(store):
        return False
    creator = await session.get(User, bot.created_by) if bot.created_by else None
    if creator is None or creator.source != "bootstrap":
        return False
    owner = await session.scalar(
        select(FeishuAppRegistration.owner_open_id).where(
            FeishuAppRegistration.bot_id == bot.id,
            FeishuAppRegistration.purpose == "create",
            FeishuAppRegistration.status == "consumed",
        )
    )
    if not owner or owner != open_id:
        return False
    if await _identity(session, user_id) is not None:
        return False
    try:
        if fetch is not None:
            member = await fetch(bot, user_id)
        else:
            member = await _fetch_with_bot(cipher, bot, user_id)
        if member is None:
            log.warning("onboarding_claim_member_missing", bot_id=str(bot.id))
            return False
        await ContactSyncService(factory).merge_one("feishu", member)
    except SyncAborted as exc:
        log.warning("onboarding_claim_sync_aborted", bot_id=str(bot.id), reason=str(exc))
        return False
    except Exception as exc:  # noqa: BLE001 - 认领失败不能拦住这轮对话
        log.warning("onboarding_claim_lookup_failed", bot_id=str(bot.id), **failure_fields(exc))
        return False
    ident = await _identity(session, user_id)
    if ident is None:
        return False
    user = await session.get(User, ident.user_id, populate_existing=True)
    if user is None:
        return False
    old_role = user.role
    user.role = "platform_admin"
    bot.created_by = user.id
    await record_audit(
        session,
        action="user.onboarding_claim",
        actor_id=user.id,
        actor_login=user.login_name or f"user:{user.id}",
        target_type="bot",
        target_id=str(bot.id),
        diff={
            "role": [old_role, "platform_admin"],
            "created_by": [str(creator.id), str(user.id)],
        },
    )
    await session.commit()
    log.info("onboarding_owner_claimed", bot_id=str(bot.id), user_id=str(user.id))
    return True
