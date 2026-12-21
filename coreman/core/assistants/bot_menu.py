"""个人助理千人千面机器人菜单：按助理当前状态为每位所有者同步专属悬浮菜单。

依据飞书 `POST/DELETE /open-apis/bot/v3/bot_menu`（仅支持悬浮样式，优先级高于应用全局默认菜单，
无需发版，需应用已配全局默认菜单作兜底、并开通 `application:bot.menu:write` 与
`contact:user.employee_id:readonly`）：

- 仅当助理处于 `active`、未暂停（`paused_at IS NULL`）、开启了主动盯消息（`watch_enabled`）
  且消息授权范围不是「不读消息（`none`）」时，才展示「上下班」子菜单；
- 其余可用助理只展示「看板」与「设置（授权范围、我的助理）」；
- 助理进入停用或已停用时删除该用户的千人千面菜单（若同应用下该用户已有新的在用助理，则不删除）。

已同步的菜单指纹记在 `assistant_settings.bot_menu_synced`（明文，不含个人内容），失败后按退避
写入 `bot_menu_retry_at`。看护循环（`lifecycle_runner.tick`）每轮对账，变更时清零退避时间，
5 秒内同步到位；旧助理升级后也会在第一轮对账自动补齐。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.assistants.lifecycle import Messenger, StepFailed, StepRetry
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import AssistantSettings, Bot, FeishuPersonalGrant
from coreman.core.feishu_apps import management
from coreman.core.feishu_personal.permissions import NO_MESSAGES
from coreman.core.logging import failure_fields, get_logger
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow

log = get_logger(__name__)

CLEARED = "cleared"
BATCH = 10
RETRY_TRANSIENT = timedelta(minutes=5)
RETRY_CONFIG = timedelta(hours=1)
# 用户不在应用可见范围或应用缺权限：短时间重试不会成功，拉长退避避免刷接口。
_CONFIG_ERRORS = {
    management.BOT_MENU_USER_INVISIBLE,
    99991672,
    99991640,
    210017,
    210007,
    210037,
}


def _message_item(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "i18n_name": {"zh_cn": name},
        "behaviors": [{"type": "send_message", "is_primary": True}],
    }


def _link_item(name: str, url: str) -> dict[str, Any]:
    return {
        "name": name,
        "i18n_name": {"zh_cn": name},
        "behaviors": [
            {
                "type": "target",
                "target": {
                    "common_url": url,
                    "pc_url": url,
                    "web_url": url,
                    "ios_url": url,
                    "android_url": url,
                },
                "is_primary": True,
            }
        ],
    }


def _submenu_item(name: str, children: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": name, "i18n_name": {"zh_cn": name}, "children": children}


def assistant_page_url(public_base_url: str | None) -> str | None:
    base = (public_base_url or "").strip().rstrip("/")
    return f"{base}/my-assistant" if base.startswith("https://") else None


def build_items(*, show_shift: bool, assistant_url: str | None) -> list[dict[str, Any]]:
    """构造飞书千人千面菜单的 `bot_menu_items` 列表。"""
    items: list[dict[str, Any]] = [_message_item("看板")]
    if show_shift:
        items.append(_submenu_item("上下班", [_message_item("上班"), _message_item("下班")]))
    settings_children: list[dict[str, Any]] = [_message_item("授权范围")]
    if assistant_url:
        settings_children.append(_link_item("我的助理", assistant_url))
    items.append(_submenu_item("设置", settings_children))
    return items


def signature(items: list[dict[str, Any]]) -> str:
    raw = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "v1:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def should_show_shift(
    *,
    assistant_state: str | None,
    watch_enabled: bool,
    paused_at: datetime | None,
    message_range: str | None,
) -> bool:
    return (
        assistant_state == "active"
        and watch_enabled
        and paused_at is None
        and (message_range or "all") != NO_MESSAGES
    )


def _retry_delay(exc: Exception) -> timedelta:
    if isinstance(exc, StepFailed):
        return RETRY_CONFIG
    if isinstance(exc, FeishuError) and exc.code in _CONFIG_ERRORS:
        return RETRY_CONFIG
    return RETRY_TRANSIENT


def _base_url(public_base_url: str | None) -> str:
    if public_base_url is not None:
        return public_base_url
    try:
        return get_settings().public_base_url
    except Exception:  # noqa: BLE001 未初始化全局配置时只省去网页链接
        return ""


async def _has_other_live_assistant(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    platform_app_id: uuid.UUID,
    exclude_bot_id: uuid.UUID | None = None,
) -> bool:
    conds = [
        Bot.kind == "assistant",
        Bot.owner_id == owner_id,
        Bot.platform_app_id == platform_app_id,
        Bot.assistant_state.in_(("provisioning", "active")),
    ]
    if exclude_bot_id is not None:
        conds.append(Bot.id != exclude_bot_id)
    found = await session.scalar(select(Bot.id).where(*conds).limit(1))
    return found is not None


async def sync_bot(
    session: AsyncSession,
    messenger: Messenger,
    bot_id: uuid.UUID,
    *,
    public_base_url: str | None = None,
    now: datetime | None = None,
) -> bool:
    """把一位助理的千人千面菜单同步到飞书；确实发起了同步并成功时返回真。

    出错不抛异常：记下 `bot_menu_retry_at` 交给看护循环重试，不影响调用方主流程。
    调用方负责提交事务。
    """
    bot = await session.get(Bot, bot_id, populate_existing=True)
    if (
        bot is None
        or bot.kind != "assistant"
        or bot.platform != "feishu"
        or bot.platform_app_id is None
        or bot.owner_id is None
    ):
        return False
    prefs = await session.get(
        AssistantSettings, bot.id, with_for_update=True, populate_existing=True
    )
    if prefs is None or not prefs.platform_user_id:
        return False

    now = now or utcnow()
    url = assistant_page_url(_base_url(public_base_url))

    if bot.assistant_state == "active":
        grant = await session.get(
            FeishuPersonalGrant, (bot.id, bot.owner_id), populate_existing=True
        )
        show_shift = should_show_shift(
            assistant_state=bot.assistant_state,
            watch_enabled=prefs.watch_enabled,
            paused_at=prefs.paused_at,
            message_range=grant.message_range if grant is not None else None,
        )
        items = build_items(show_shift=show_shift, assistant_url=url)
        target_sig = signature(items)
        if prefs.bot_menu_synced == target_sig:
            prefs.bot_menu_retry_at = None
            return False
        try:
            await messenger.set_bot_menu(
                session, bot.platform_app_id, prefs.platform_user_id, items
            )
        except (FeishuError, StepRetry, StepFailed) as exc:
            prefs.bot_menu_retry_at = now + _retry_delay(exc)
            log.warning(
                "assistant_bot_menu_sync_failed",
                bot_id=str(bot.id),
                code=getattr(exc, "code", None),
            )
            return False
        except Exception as exc:  # noqa: BLE001 菜单同步失败不挡业务
            prefs.bot_menu_retry_at = now + RETRY_TRANSIENT
            log.warning("assistant_bot_menu_sync_failed", bot_id=str(bot.id), **failure_fields(exc))
            return False
        prefs.bot_menu_synced = target_sig
        prefs.bot_menu_retry_at = None
        return True

    if bot.assistant_state in ("deprovisioning", "deprovisioned"):
        if prefs.bot_menu_synced is None or prefs.bot_menu_synced == CLEARED:
            prefs.bot_menu_retry_at = None
            return False
        if await _has_other_live_assistant(
            session,
            owner_id=bot.owner_id,
            platform_app_id=bot.platform_app_id,
            exclude_bot_id=bot.id,
        ):
            prefs.bot_menu_synced = CLEARED
            prefs.bot_menu_retry_at = None
            return False
        try:
            await messenger.delete_bot_menu(session, bot.platform_app_id, prefs.platform_user_id)
        except (FeishuError, StepRetry, StepFailed) as exc:
            prefs.bot_menu_retry_at = now + _retry_delay(exc)
            log.warning(
                "assistant_bot_menu_clear_failed",
                bot_id=str(bot.id),
                code=getattr(exc, "code", None),
            )
            return False
        except Exception as exc:  # noqa: BLE001 清理失败交给下一轮重试
            prefs.bot_menu_retry_at = now + RETRY_TRANSIENT
            log.warning(
                "assistant_bot_menu_clear_failed", bot_id=str(bot.id), **failure_fields(exc)
            )
            return False
        prefs.bot_menu_synced = CLEARED
        prefs.bot_menu_retry_at = None
        return True

    return False


async def clear_user_menu(
    session: AsyncSession,
    messenger: Messenger,
    *,
    owner_id: uuid.UUID,
    platform_app_id: uuid.UUID,
    platform_user_id: str,
    exclude_bot_id: uuid.UUID | None = None,
) -> None:
    """停用并彻底清空（purge）前尽力删除该用户的千人千面菜单；失败只记日志，不挡停用。"""
    if not platform_user_id:
        return
    if await _has_other_live_assistant(
        session,
        owner_id=owner_id,
        platform_app_id=platform_app_id,
        exclude_bot_id=exclude_bot_id,
    ):
        return
    try:
        await messenger.delete_bot_menu(session, platform_app_id, platform_user_id)
    except (FeishuError, StepRetry, StepFailed) as exc:
        log.warning("assistant_bot_menu_clear_failed", code=getattr(exc, "code", None))
    except Exception as exc:  # noqa: BLE001
        log.warning("assistant_bot_menu_clear_failed", **failure_fields(exc))


async def tick(
    factory: async_sessionmaker[AsyncSession],
    cipher: Cipher,
    now: datetime,
    *,
    messenger: Messenger | None = None,
    public_base_url: str | None = None,
) -> dict[str, int]:
    """扫描菜单与当前状态不一致的个人助理，逐位同步到飞书。

    只在数据库层挑出真正需要更新或清理的行；所有助理都一致时零飞书调用。
    """
    url = assistant_page_url(_base_url(public_base_url))
    sig_shift = signature(build_items(show_shift=True, assistant_url=url))
    sig_plain = signature(build_items(show_shift=False, assistant_url=url))

    active_wants_shift = and_(
        Bot.assistant_state == "active",
        AssistantSettings.watch_enabled.is_(True),
        AssistantSettings.paused_at.is_(None),
        or_(
            FeishuPersonalGrant.message_range.is_(None),
            FeishuPersonalGrant.message_range != NO_MESSAGES,
        ),
        AssistantSettings.bot_menu_synced.is_distinct_from(sig_shift),
    )
    active_wants_plain = and_(
        Bot.assistant_state == "active",
        or_(
            AssistantSettings.watch_enabled.is_(False),
            AssistantSettings.paused_at.is_not(None),
            FeishuPersonalGrant.message_range == NO_MESSAGES,
        ),
        AssistantSettings.bot_menu_synced.is_distinct_from(sig_plain),
    )
    needs_clear = and_(
        Bot.assistant_state.in_(("deprovisioning", "deprovisioned")),
        AssistantSettings.bot_menu_synced.is_not(None),
        AssistantSettings.bot_menu_synced != CLEARED,
    )

    async with factory() as session:
        due = list(
            await session.scalars(
                select(Bot.id)
                .join(AssistantSettings, AssistantSettings.bot_id == Bot.id)
                .outerjoin(
                    FeishuPersonalGrant,
                    and_(
                        FeishuPersonalGrant.bot_id == Bot.id,
                        FeishuPersonalGrant.user_id == Bot.owner_id,
                    ),
                )
                .where(
                    Bot.kind == "assistant",
                    Bot.platform == "feishu",
                    Bot.platform_app_id.is_not(None),
                    Bot.owner_id.is_not(None),
                    AssistantSettings.platform_user_id != "",
                    or_(
                        AssistantSettings.bot_menu_retry_at.is_(None),
                        AssistantSettings.bot_menu_retry_at <= now,
                    ),
                    or_(active_wants_shift, active_wants_plain, needs_clear),
                )
                .order_by(AssistantSettings.updated_at)
                .limit(BATCH)
            )
        )

    if not due:
        return {"assistant_bot_menus_synced": 0}

    owned = messenger is None
    messenger = messenger or Messenger(cipher)
    synced = 0
    try:
        for bot_id in due:
            try:
                async with factory() as session:
                    if await sync_bot(
                        session,
                        messenger,
                        bot_id,
                        public_base_url=public_base_url,
                        now=now,
                    ):
                        synced += 1
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 一位失败不挡别人
                log.warning(
                    "assistant_bot_menu_sync_failed", bot_id=str(bot_id), **failure_fields(exc)
                )
    finally:
        if owned:
            await messenger.aclose()
    return {"assistant_bot_menus_synced": synced}
