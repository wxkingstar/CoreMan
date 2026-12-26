"""定时任务的结果：同一次运行再投一遍，每个渠道都不会多出一份；换一次运行、换一个收件方照常发。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.cron.delivery import enqueue_result
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, OutboxItem, PlatformApp, User, UserIdentity, UserReached
from tests.integration.worker_helpers import MASTER, seed_bot

LONG = "报表数据" * 2000  # 24000 字节：每个分片的渠道都要分成几条


async def _people(session: AsyncSession, bot: Bot, *, reached: bool) -> list[str]:
    """两位能收结果的同事；`reached` 为假时还没私聊过，要经通知应用转达。"""
    if not reached:
        session.add(
            PlatformApp(
                name="通知应用",
                platform=bot.platform,
                capabilities=["notify"],
                secret_enc="unused",
                enabled=True,
            )
        )
    ids = []
    for name in ("receiver-a", "receiver-b"):
        user = User(login_name=name, display_name=name)
        session.add(user)
        await session.flush()
        session.add(UserIdentity(user_id=user.id, platform=bot.platform, platform_user_id=name))
        if reached:
            session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=name))
        ids.append(str(user.id))
    await session.commit()
    return ids


async def _config(session: AsyncSession, bot: Bot, cipher: Cipher, channel: str) -> dict[str, Any]:
    if channel in ("dm", "fallback"):
        return {"target_users": await _people(session, bot, reached=channel == "dm")}
    if channel == "group":
        return {"target_chats": ["group-a", "group-b"]}
    if channel == "email":
        return {"notify_emails": ["a@example.com", "b@example.com"]}
    url = cipher.encrypt("https://hooks.example.com/demo", "notifications.webhook_url")
    return {"notify_webhook": True, "notify_webhook_url_enc": url}


def _receiver(item: OutboxItem) -> str:
    keys = ("recipient_user_id", "user_id", "chat_id", "email", "channel")
    return str(next(item.target[key] for key in keys if key in item.target))


@pytest.mark.parametrize(
    ("channel", "receivers", "split"),
    [
        ("dm", 2, True),
        ("fallback", 2, True),
        ("group", 2, True),
        ("webhook", 1, True),
        ("email", 2, False),
    ],
)
async def test_a_result_delivered_again_is_not_sent_twice(
    db_session: AsyncSession, channel: str, receivers: int, split: bool
) -> None:
    bot, _, _ = await seed_bot(db_session)
    cipher = Cipher(MASTER)
    config = await _config(db_session, bot, cipher, channel)

    async def deliver(run_id: int, content: str = LONG) -> dict[str, Any]:
        result = await enqueue_result(
            db_session, bot=bot, config=config, run_id=run_id, content=content, cipher=cipher
        )
        await db_session.commit()
        return result

    async def queued() -> list[OutboxItem]:
        rows = select(OutboxItem).order_by(OutboxItem.id)
        # 会话不会自动刷新已读过的行，要看库里的真实内容。
        return list(await db_session.scalars(rows.execution_options(populate_existing=True)))

    first = await deliver(1)
    sent = await queued()
    assert first == {"outbox_ids": [item.id for item in sent], "errors": {}}
    counts: dict[str, int] = {}
    for item in sent:
        counts[_receiver(item)] = counts.get(_receiver(item), 0) + 1
    # 每个收件方都有一份，长结果的每一段都在。
    assert len(counts) == receivers and len(set(counts.values())) == 1
    assert (min(counts.values()) > 1) is split

    # 重做收尾时正文可能略有不同（每一段都跟着变），仍算同一次运行的同一份结果。
    before = [(item.id, dict(item.payload)) for item in sent]
    assert await deliver(1, "新" + LONG) == {"outbox_ids": [], "errors": {}}
    assert [(item.id, dict(item.payload)) for item in await queued()] == before

    # 下一次运行的结果是另一份。
    again = await deliver(2)
    assert len(again["outbox_ids"]) == len(sent)
    assert len(await queued()) == 2 * len(sent)


async def test_nobody_configured_still_sends_the_creator_one_copy(db_session: AsyncSession) -> None:
    """没配任何收件方时改发给创建者；再投一遍同样只有一份。"""
    bot, _, _ = await seed_bot(db_session)
    creator = (await _people(db_session, bot, reached=True))[0]
    for expected in (1, 0):
        result = await enqueue_result(
            db_session,
            bot=bot,
            config={},
            run_id=1,
            content="日报",
            cipher=Cipher(MASTER),
            fallback_user_id=uuid.UUID(creator),
        )
        assert len(result["outbox_ids"]) == expected
