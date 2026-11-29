"""换运行时的预检：属于哪一层，各会话换过去之后怎么接上（预计）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat import handoff
from coreman.core.db.models import Bot, ChatSession, RelayServer, User
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import crew

NOW = datetime.now(UTC)


async def talk(
    session: AsyncSession, bot: Bot, key: str, *, backend: str = "claude", ago: timedelta
) -> ChatSession:
    row = ChatSession(
        bot_id=bot.id,
        session_key=key,
        relay_session_id=uuid.uuid4(),
        backend=backend,
        last_active_at=NOW - ago,
    )
    session.add(row)
    await session.flush()
    return row


async def look(  # type: ignore[no-untyped-def]
    session: AsyncSession, bot: Bot, target: RelayServer, directory: str | None = None, **kw
) -> dict:
    # 现导入：模块还不存在时是用例失败，不是整个文件收集出错。
    from coreman.core.bots import switch_outlook

    values = {
        "shared": False,
        "source_online": True,
        "rebind_only": False,
        "summarizing": False,
        "ttl_hours": 72,
        "now": NOW,
        **kw,
    }
    return await switch_outlook.outlook(
        session, bot, target, directory or "/data/other/sales_bot", **values
    )


async def test_tier_follows_backend_and_directory(db_session: AsyncSession) -> None:
    bots, relay, node = await crew(db_session)
    bot = bots[0]
    far = await other_relay(db_session, "node-2")
    far_codex = await other_relay(db_session, "node-3", "codex")
    here_codex = await other_relay(db_session, "node-1", "codex", node=node)

    assert (await look(db_session, bot, far))["tier"] == 3
    # 探测出是共享盘上的同一份目录。
    assert (await look(db_session, bot, far, shared=True))["tier"] == 2
    assert (await look(db_session, bot, far_codex))["tier"] == 5
    assert (await look(db_session, bot, far_codex, shared=True))["tier"] == 4
    # 本机的另一种 AI：还是原来那个目录才算同一份。
    assert (await look(db_session, bot, here_codex, bot.working_dir))["tier"] == 4
    assert (await look(db_session, bot, here_codex))["tier"] == 5
    # 同一个实例（只换模型或只换目录）不属于任何一层。
    assert (await look(db_session, bot, relay, bot.working_dir))["tier"] is None


async def test_same_backend_sessions_continue_natively_when_their_files_can_move(
    db_session: AsyncSession,
) -> None:
    bots, relay, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    await talk(db_session, bot, "group-1", ago=timedelta(hours=30))
    # 过了有效期的会话下次本来就从头开始，不算。
    await talk(db_session, bot, "old", ago=timedelta(hours=80))
    target = await other_relay(db_session, "node-2")

    assert (await look(db_session, bot, target))["sessions"] == {
        "native": 2,
        "summary": 0,
        "text": 0,
    }
    # 原运行时离线：会话文件搬不过去，带对话原文。
    assert (await look(db_session, bot, target, source_online=False))["sessions"] == {
        "native": 0,
        "summary": 0,
        "text": 2,
    }
    # 没换实例：都还在原处。
    assert (await look(db_session, bot, relay, bot.working_dir))["sessions"]["native"] == 2
    # 有效期短一些，就只剩一小时前聊过的那一个。
    assert (await look(db_session, bot, target, ttl_hours=24))["sessions"]["native"] == 1


async def test_rebind_keeps_every_session_but_the_one_with_a_running_background_task(
    db_session: AsyncSession,
) -> None:
    from coreman.core.db.models import BackgroundRun

    bots, relay, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    busy = await talk(db_session, bot, "group-1", ago=timedelta(hours=2))
    db_session.add(
        BackgroundRun(
            bot_id=bot.id,
            session_key="group-1",
            relay_session_id=busy.relay_session_id,
            relay_server_id=relay.id,
            origin_task_id=1,
            owner_platform_user_id="zhangsan",
            platform="wecom",
            chat_id="group-1",
            chat_type="group",
            state="running",
            deadline=NOW + timedelta(hours=1),
        )
    )
    await db_session.flush()
    target = await other_relay(db_session, "node-2")

    seen = await look(db_session, bot, target, shared=True, rebind_only=True, source_online=False)

    # 只改绑定不搬会话文件，原运行时在不在线不影响这个预计；后台任务还在跑的那个换新。
    assert seen == {"tier": 2, "sessions": {"native": 1, "summary": 0, "text": 1}}
    # 不是只改绑定时按搬会话文件算。
    assert (await look(db_session, bot, target, shared=True))["sessions"]["native"] == 2


async def test_another_backend_means_summary_or_text(db_session: AsyncSession) -> None:
    bots, _, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    await talk(db_session, bot, "group-1", ago=timedelta(hours=40))
    # 超过了写摘要的时限（只给最近聊过的会话写），但还在会话有效期内。
    stale = handoff.ACTIVE_WITHIN + timedelta(hours=2)
    await talk(db_session, bot, "quiet", ago=stale)
    target = await other_relay(db_session, "node-2", "codex")

    # 没配摘要模型：都带对话原文。
    assert (await look(db_session, bot, target, ttl_hours=120))["sessions"] == {
        "native": 0,
        "summary": 0,
        "text": 3,
    }
    assert (await look(db_session, bot, target, ttl_hours=120, summarizing=True))["sessions"] == {
        "native": 0,
        "summary": 2,
        "text": 1,
    }
    # 会话有效期比写摘要的时限短时，按有效期算。
    assert (await look(db_session, bot, target, ttl_hours=24, summarizing=True))["sessions"] == {
        "native": 0,
        "summary": 1,
        "text": 0,
    }


async def test_personal_assistant_gets_no_session_outlook(db_session: AsyncSession) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bots, _, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "main", ago=timedelta(hours=1))
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    target = await other_relay(db_session, "node-2")

    # 助理的会话不估（内容是封存的，换运行时也不带目录内容）；层照常给。
    assert await look(db_session, bot, target, summarizing=True) == {"tier": 3, "sessions": None}


async def test_same_backend_that_cannot_move_session_files_means_text(
    db_session: AsyncSession,
) -> None:
    bots, relay, _ = await crew(db_session)
    bot = bots[0]
    # 这种 AI 的节点不支持搬会话文件：同一种 AI 换实例，会话也只能带对话原文。
    relay.model_provider = "antigravity"
    await talk(db_session, bot, "zs", backend="antigravity", ago=timedelta(hours=1))
    await talk(db_session, bot, "group-1", backend="antigravity", ago=timedelta(hours=2))
    target = await other_relay(db_session, "node-2", "antigravity")

    seen = await look(db_session, bot, target)

    assert seen == {"tier": 3, "sessions": {"native": 0, "summary": 0, "text": 2}}


async def test_session_of_another_backend_means_text_in_a_normal_switch(
    db_session: AsyncSession,
) -> None:
    bots, _, _ = await crew(db_session)
    bot = bots[0]
    await talk(db_session, bot, "zs", ago=timedelta(hours=1))
    # 以前在另一种 AI 上聊的会话：搬过去的只有这种 AI 的会话文件。
    await talk(db_session, bot, "group-1", backend="codex", ago=timedelta(hours=2))
    target = await other_relay(db_session, "node-2")

    seen = await look(db_session, bot, target)

    assert seen["sessions"] == {"native": 1, "summary": 0, "text": 1}
