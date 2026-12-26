"""图片正要被任务引用时遇上到期清理：要么留下来能用，要么明说已过期，不会建出引用空图的任务。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import uploads
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.db.models import ApiClient, ApiTaskUpload, User
from coreman.core.timeutils import utcnow
from tests.integration.first_writer import meanwhile, uncommitted

PNG = b"\x89PNG\r\n\x1a\n"


async def _uploaded(session: AsyncSession, count: int) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """一位员工传的几张图，都还没被引用。"""
    user = User(login_name="alice", display_name="爱丽丝")
    client = ApiClient(
        app_key="intake", name="资料录入", scopes=["tasks"], bot_ids=[], secret_enc="enc:x"
    )
    session.add_all([user, client])
    await session.flush()
    rows = [
        await uploads.save(session, client_key="intake", user_id=user.id, data=PNG + bytes([n]))
        for n in range(count)
    ]
    await session.commit()
    return user.id, [row.id for row in rows]


async def test_an_image_being_cleaned_up_cannot_be_referenced(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    user_id, ids = await _uploaded(db_session, 1)

    async def claim(session: AsyncSession) -> int:
        with pytest.raises(TokenError) as refused:
            await uploads.claim(session, client_key="intake", user_id=user_id, ids=ids)
        return refused.value.status

    async with uncommitted(db_engine) as first:
        assert await uploads.sweep(first, utcnow() + uploads.UNUSED_TTL) == 1
        status, _ = await meanwhile(db_engine, first, claim)
    assert status == 404


async def test_two_tasks_can_reference_the_same_image_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """后到的等前一个引用完再用同一张图，不会被说成已过期。"""
    user_id, ids = await _uploaded(db_session, 1)

    async def claim(session: AsyncSession) -> list[uuid.UUID]:
        return await uploads.claim(session, client_key="intake", user_id=user_id, ids=ids)

    async with uncommitted(db_engine) as first:
        assert await claim(first) == ids
        claimed, _ = await meanwhile(db_engine, first, claim)
    assert claimed == ids


async def test_cleaning_up_passes_over_an_image_just_referenced(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """清理不等也不删正被引用的那张，另一张到期的照样删。"""
    user_id, (used, _) = await _uploaded(db_session, 2)
    now = utcnow() + uploads.UNUSED_TTL + timedelta(minutes=1)
    async with uncommitted(db_engine) as first:
        await uploads.claim(first, client_key="intake", user_id=user_id, ids=[used])
        removed, waited = await meanwhile(
            db_engine, first, lambda session: uploads.sweep(session, now)
        )
    assert (removed, waited) == (1, False)
    left = list(await db_session.scalars(select(ApiTaskUpload.id)))
    assert left == [used]
