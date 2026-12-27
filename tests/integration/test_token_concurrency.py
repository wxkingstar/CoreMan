"""两个数据库会话同时签发或续期：一方做到一半没提交，另一方必须等它提交后再按新状态办。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.auth.tokens import active_key, public_keys
from coreman.core.crypto import Cipher
from coreman.core.db.models import JwtKey, OAuthClient, OAuthGrant, User
from coreman.core.db.session import make_session_factory
from coreman.core.oauth import server
from coreman.core.timeutils import utcnow

CIPHER = Cipher(b"\x01" * 32)
Step = Callable[[AsyncSession], Awaitable[Any]]


async def overlap(engine: AsyncEngine, step: Step) -> tuple[Any, Any]:
    """先到的会话做完 `step` 不提交，后到的做同一步并确认在等锁；再提交先到的，返回两边结果。"""
    factory = make_session_factory(engine)
    async with factory() as first, factory() as second, factory() as observer:
        ahead = await step(first)
        pid = await second.scalar(text("SELECT pg_backend_pid()"))
        behind = asyncio.create_task(step(second))
        try:
            async with asyncio.timeout(10):
                while not await observer.scalar(
                    text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
                ):
                    assert not behind.done(), "后到的没有等先到的提交"
                await first.commit()
                late = await behind
                await second.commit()
        finally:
            behind.cancel()
            await asyncio.gather(behind, return_exceptions=True)
    return ahead, late


async def test_first_signing_key_is_created_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    async def first_use(session: AsyncSession) -> str:
        return (await active_key(session, CIPHER)).kid

    ahead, late = await overlap(db_engine, first_use)
    assert ahead == late
    assert [key["kid"] for key in await public_keys(db_session)] == [ahead]


async def test_simultaneous_rotations_leave_one_active_key(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    original = (await active_key(db_session, CIPHER)).kid
    await db_session.commit()

    async def rotate(session: AsyncSession) -> str:
        return (await active_key(session, CIPHER, rotate=True)).kid

    ahead, late = await overlap(db_engine, rotate)
    active = list(await db_session.scalars(select(JwtKey.kid).where(JwtKey.is_active)))
    assert active == [late]
    # 换下来的两把还在公钥列表里，用它们签过的令牌到期前仍能验。
    assert {key["kid"] for key in await public_keys(db_session)} == {original, ahead, late}


async def test_refresh_token_used_twice_at_once_revokes_the_grant(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    user = User(login_name="alice", display_name="Alice", source="sync")
    client = OAuthClient(client_id="cmc_demo", client_name="Test Agent", redirect_uris=[])
    db_session.add_all([user, client])
    await db_session.flush()
    grant = OAuthGrant(
        id=uuid.uuid4(),
        client_id=client.client_id,
        user_id=user.id,
        scope="mcp",
        refresh_hash=server.digest("cmr_demo"),
        refresh_expires_at=utcnow() + timedelta(days=1),
    )
    db_session.add(grant)
    await db_session.commit()

    async def refresh(session: AsyncSession) -> server.Issued | str:
        try:
            issued, _ = await server.refresh_grant(
                session, refresh_token="cmr_demo", client_id="cmc_demo", scope=None
            )
        except server.OAuthError as exc:
            # 与接口一样回滚：吊销必须已经自己落库，不能跟着这次失败一起撤掉。
            await session.rollback()
            return exc.error
        return issued

    winner, loser = await overlap(db_engine, refresh)
    assert isinstance(winner, server.Issued)
    assert loser == "invalid_grant"
    # 同一枚出现两次说明泄露了：先换出去的那一对也跟着作废。
    await db_session.refresh(grant)
    assert grant.revoked_at is not None
    with pytest.raises(server.Unauthenticated):
        await server.authenticate(db_session, winner.access_token, "mcp")
