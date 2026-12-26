"""可用人名单只管它自己那个机器人：别的机器人设了名单，不影响这个机器人的用户。"""

from __future__ import annotations

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import Bot, BotAllowedUser, ChatLog, User, UserIdentity
from coreman.core.i18n.messages import msg
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import seed_bot


async def _person(session: AsyncSession, login: str) -> User:
    user = User(login_name=login, display_name=login)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id=login))
    await session.commit()
    return user


async def _bot_like(session: AsyncSession, first: Bot, key: str, allowed: list[User]) -> Bot:
    """与 `first` 同一台运行时的另一个机器人，名单各设各的。"""
    bot = Bot(
        bot_key=key,
        platform=first.platform,
        name=key,
        created_by=first.created_by,
        relay_server_id=first.relay_server_id,
        model=first.model,
        working_dir=f"/data/skills/{key}",
        system_prompt=first.system_prompt,
        merged_system_prompt=first.merged_system_prompt,
        credentials_enc=first.credentials_enc,
        env_vars_enc=first.env_vars_enc,
    )
    session.add(bot)
    await session.flush()
    session.add_all(BotAllowedUser(bot_id=bot.id, user_id=user.id) for user in allowed)
    await session.commit()
    return bot


async def test_each_bot_goes_by_its_own_allowlist(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    ann, ben = await _person(db_session, "ann"), await _person(db_session, "ben")
    for_ann, _relay, _cipher = await seed_bot(db_session, allowed_user_ids=[ann.id])
    for_ben = await _bot_like(db_session, for_ann, "ben-bot", [ben])
    for_all = await _bot_like(db_session, for_ann, "open-bot", [])

    async def answered(bot: Bot, sender: str) -> bool:
        relay = FakeRelay("normal")
        task = await chat_task(db_session, bot, "昨天有多少订单", sender=sender)
        await asyncio.wait_for(run(db_engine, task, relay), 20)
        reply = (await stream_of(db_session, task.id)).final_text or ""
        assert (reply == msg("no_permission")) is not bool(relay.requests)
        return bool(relay.requests)

    # 没设名单的谁都能用，设了的只认自己那一份。
    assert await answered(for_all, "ann") and await answered(for_all, "ben")
    assert await answered(for_ann, "ann") and not await answered(for_ann, "ben")
    assert await answered(for_ben, "ben") and not await answered(for_ben, "ann")
    # 认不出是谁的：设了名单就不行，没设的不受影响。
    assert not await answered(for_ann, "unbound") and await answered(for_all, "unbound")
    logged = await db_session.execute(select(ChatLog.bot_id, ChatLog.user_login))
    assert {tuple(row) for row in logged} == {
        (for_all.id, "ann"),
        (for_all.id, "ben"),
        (for_all.id, None),
        (for_ann.id, "ann"),
        (for_ben.id, "ben"),
    }
