"""关掉「允许其他 AI 员工求助」的同一刻，平台正给这位员工排消息：两边都要做成。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import BotCollaboration, User
from tests.api.conftest import login_existing
from tests.integration.test_bot_collaboration import setup
from tests.integration.test_collaboration_lock_order import both_finish


async def test_help_is_switched_off_while_the_helper_is_being_messaged(
    client, db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """管理员关掉 B 的「允许其他 AI 员工求助」时，平台正给 B 排一条出站消息。"""
    _, b, *_, row = await setup(db_session)
    owner = await db_session.get(User, b.created_by)
    assert owner is not None
    await login_existing(client, db_session, owner)
    answers = []

    async def switch_off() -> None:
        answers.append(
            await client.patch(f"/api/admin/bots/{b.id}/bot-help", json={"enabled": False})
        )

    async def reply(session: AsyncSession, held: BotCollaboration) -> None:
        await outbox.add(
            session,
            bot_id=b.id,
            platform="feishu",
            kind="send",
            dedupe_key=f"collaboration:{held.id}:reply",
            target={"chat_id": "group"},
            payload={"text": "反馈"},
        )

    await both_finish(db_engine, row, switch_off, reply)
    assert answers[0].status_code == 200, answers[0].text
    await db_session.refresh(row)
    assert row.status == "cancelled"
