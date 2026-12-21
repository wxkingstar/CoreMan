"""个人助理千人千面菜单对账与停用清理的集成测试。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import bot_menu, deprovisioning
from coreman.core.assistants.records import new_assistant_bot
from coreman.core.db.models import AssistantSettings, Bot, FeishuPersonalGrant, PlatformApp
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_apps import management
from coreman.core.platforms.feishu import FeishuError
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.lifecycle_helpers import CIPHER, FakeMessenger

BASE = "https://example.com"


async def _attach_settings(
    session: AsyncSession,
    bot: Bot,
    *,
    pid: str = "u_owner",
    watch_enabled: bool = False,
    message_range: str | None = "all",
) -> AssistantSettings:
    prefs = AssistantSettings(
        bot_id=bot.id,
        open_id=f"ou_{pid}",
        tenant_key="tenant-example",
        platform_user_id=pid,
        chat_id=f"oc_{pid}",
        watch_enabled=watch_enabled,
    )
    session.add(prefs)
    if message_range is not None and bot.owner_id is not None:
        session.add(
            FeishuPersonalGrant(
                bot_id=bot.id,
                user_id=bot.owner_id,
                app_id="cli_example",
                platform_user_id=pid,
                open_id=f"ou_{pid}",
                tenant_key="tenant-example",
                status="connected",
                authorization_level="all",
                message_range=message_range,
            )
        )
    await session.commit()
    return prefs


async def test_bot_menu_syncs_by_watch_pause_and_message_range(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, owner = await seed_assistant(db_session)
    await _attach_settings(db_session, bot, pid="u_alpha", watch_enabled=False, message_range="all")
    factory, messenger = make_session_factory(db_engine), FakeMessenger()
    now = utcnow()

    # 1. 被动模式：下发不含「上下班」的菜单；再跑一轮零调用。
    res = await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert res == {"assistant_bot_menus_synced": 1}
    assert len(messenger.menus) == 1
    op, uid, items = messenger.menus[-1]
    assert (op, uid) == ("set", "u_alpha")
    assert items is not None and [i["name"] for i in items] == ["看板", "设置"]

    res2 = await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert res2 == {"assistant_bot_menus_synced": 0}
    assert len(messenger.menus) == 1

    # 2. 打开主动盯消息：补上「上下班」子菜单。
    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None
    prefs.watch_enabled = True
    await db_session.commit()
    res3 = await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert res3 == {"assistant_bot_menus_synced": 1}
    assert [i["name"] for i in messenger.menus[-1][2] or []] == ["看板", "上下班", "设置"]

    # 3. 暂停助理：隐藏「上下班」；恢复后重新显示。
    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None
    prefs.paused_at = now
    await db_session.commit()
    await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert [i["name"] for i in messenger.menus[-1][2] or []] == ["看板", "设置"]

    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None
    prefs.paused_at = None
    await db_session.commit()
    await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert [i["name"] for i in messenger.menus[-1][2] or []] == ["看板", "上下班", "设置"]

    # 4. 授权范围切到「不读消息」：隐藏「上下班」。
    grant = await db_session.get(FeishuPersonalGrant, (bot.id, owner.id), populate_existing=True)
    assert grant is not None
    grant.message_range = "none"
    await db_session.commit()
    await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert [i["name"] for i in messenger.menus[-1][2] or []] == ["看板", "设置"]


async def test_deprovisioned_clears_menu_unless_new_live_assistant_exists(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, owner = await seed_assistant(db_session)
    await _attach_settings(db_session, bot, pid="u_beta", watch_enabled=True, message_range="all")
    factory, messenger = make_session_factory(db_engine), FakeMessenger()
    now = utcnow()

    await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert messenger.menus[-1][0] == "set"

    # 停用后应删除个性化菜单并记为 cleared，不再重复删。
    bot_row = await db_session.get(Bot, bot.id, populate_existing=True)
    assert bot_row is not None
    bot_row.assistant_state = "deprovisioned"
    bot_row.enabled = False
    bot_row.bot_key = deprovisioning.retired_key(bot_row)
    await db_session.commit()

    res = await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert res == {"assistant_bot_menus_synced": 1}
    assert messenger.menus[-1] == ("delete", "u_beta", None)

    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None and prefs.bot_menu_synced == bot_menu.CLEARED
    assert await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE) == {
        "assistant_bot_menus_synced": 0
    }

    # 若同一用户重新开通了新助理，旧停用记录即使还没 cleared 也不能把新助理的菜单删掉。
    app = await db_session.get(PlatformApp, bot_row.platform_app_id)
    assert app is not None
    new_bot = new_assistant_bot(
        owner, app, relay_server_id=None, model="m", working_dir="/w2", credentials_enc=""
    )
    new_bot.assistant_state = "active"
    db_session.add(new_bot)
    prefs.bot_menu_synced = "v1:stale"
    await db_session.commit()

    before = len(messenger.menus)
    await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert len(messenger.menus) == before
    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None and prefs.bot_menu_synced == bot_menu.CLEARED


async def test_failed_sync_backs_off_and_retries_when_due(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _owner = await seed_assistant(db_session)
    await _attach_settings(db_session, bot, pid="u_gamma", watch_enabled=False, message_range="all")
    factory = make_session_factory(db_engine)
    now = utcnow()

    class InvisibleMessenger(FakeMessenger):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def set_bot_menu(
            self,
            session: AsyncSession,
            app_id: uuid.UUID,
            user_id: str,
            items: list[dict[str, Any]],
        ) -> None:
            self.calls += 1
            raise FeishuError(management.BOT_MENU_USER_INVISIBLE)

    messenger = InvisibleMessenger()
    res = await bot_menu.tick(factory, CIPHER, now, messenger=messenger, public_base_url=BASE)
    assert res == {"assistant_bot_menus_synced": 0}
    assert messenger.calls == 1

    prefs = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert prefs is not None and prefs.bot_menu_synced is None
    assert prefs.bot_menu_retry_at == now + bot_menu.RETRY_CONFIG

    # 退避期内不再刷飞书接口。
    await bot_menu.tick(
        factory, CIPHER, now + timedelta(minutes=30), messenger=messenger, public_base_url=BASE
    )
    assert messenger.calls == 1

    # 退避到期后重新尝试。
    await bot_menu.tick(
        factory, CIPHER, now + bot_menu.RETRY_CONFIG, messenger=messenger, public_base_url=BASE
    )
    assert messenger.calls == 2
