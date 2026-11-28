"""额度按账号记：上报写账号行，再投到当前席位是这个账号的实例上。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeAccount


async def account(session: AsyncSession, name: str) -> RuntimeAccount | None:
    return await session.get(RuntimeAccount, ("codex", name), populate_existing=True)


async def account_keys(session: AsyncSession) -> set[tuple[str, str]]:
    return {(r.provider, r.account) for r in await session.scalars(select(RuntimeAccount))}


async def test_account_row_is_keyed_by_provider_and_account(db_session):
    db_session.add(RuntimeAccount(provider="codex", account="a@example.com"))
    db_session.add(RuntimeAccount(provider="claude", account="a@example.com"))
    await db_session.flush()
    row = await account(db_session, "a@example.com")
    assert row is not None and row.updated_at is not None
    assert row.observation is None and row.exhausted_until is None
    assert await account_keys(db_session) == {
        ("codex", "a@example.com"),
        ("claude", "a@example.com"),
    }
