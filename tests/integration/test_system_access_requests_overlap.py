"""权限申请撞在一起：同一系统只有一张在途，先定的算数，已解决的缺口不会被重新打开；

每张申请给每位能审批的人各发一条通知。
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import access_requests as ar
from coreman.core.assistants import gaps
from coreman.core.db.models import (
    AssistantGap,
    Bot,
    BusinessSystem,
    OutboxItem,
    SystemAccessRequest,
    User,
    UserIdentity,
)
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.test_system_access_requests import _reminders, _setup

pytestmark = pytest.mark.usefixtures("assistant_master")


async def _notified(session: AsyncSession) -> list[str]:
    rows = await session.scalars(select(OutboxItem.target).where(OutboxItem.kind == "notify"))
    return sorted(target["platform_user_id"] for target in rows)


async def _ends(session: AsyncSession) -> tuple[str, str, list[uuid.UUID] | None]:
    """(申请的状态, 缺口的状态, 系统的白名单)。"""
    return (
        (await session.scalars(select(SystemAccessRequest.status))).one(),
        (await session.scalars(select(AssistantGap.status))).one(),
        (await session.scalars(select(BusinessSystem.allowed_bot_ids))).one(),
    )


async def _requested(session: AsyncSession) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """一张在途的申请：(助理, 管理员, 申请)。"""
    bot, owner, manager = await _setup(session, allowed=[])
    row = await ar.open_request(session, bot, 1, write=False, reason="查订单", actor=owner)
    await session.commit()
    return bot.id, manager.id, row.id


async def _code(call: Any) -> str:
    with pytest.raises(ar.RequestError) as caught:
        await call
    return caught.value.code


async def test_a_request_made_elsewhere_just_before_this_one_is_reported(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """查重时还看不见、写入时撞上：说「已有在途」，缺口照旧，这次不通知审批人。"""
    bot, owner, _ = await _setup(db_session, allowed=[])
    bot_id, owner_id = bot.id, owner.id

    async def second(session: AsyncSession) -> tuple[str, str]:
        mine, actor = await session.get(Bot, bot_id), await session.get(User, owner_id)
        assert mine is not None and actor is not None
        code = await _code(
            ar.open_request(session, mine, 1, write=False, reason="查订单", actor=actor)
        )
        # 只回滚了撞上的那一小段：同一个事务里后面的事照样能做。
        return code, (await gaps.get(session, bot_id, 1)).status

    async with uncommitted(db_engine) as first:
        first.add(
            SystemAccessRequest(
                bot_id=bot_id,
                gap_id=None,
                system_key="orders",
                write=False,
                reason="先来的",
                requested_by=owner_id,
            )
        )
        await first.flush()
        out, waited = await meanwhile(db_engine, first, second)
    assert out == ("already_pending", "open") and waited
    assert list(await db_session.scalars(select(SystemAccessRequest.reason))) == ["先来的"]
    assert await _notified(db_session) == []


async def test_withdrawing_while_the_manager_rejects(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot_id, manager_id, row_id = await _requested(db_session)

    async def reject(session: AsyncSession) -> str:
        manager = await session.get(User, manager_id)
        assert manager is not None
        return await _code(ar.reject(session, row_id, actor=manager, note="不批"))

    async with uncommitted(db_engine) as first:
        await ar.withdraw(first, bot_id, 1)
        out, _ = await meanwhile(db_engine, first, reject)
    assert out == "request_decided"
    assert await _ends(db_session) == ("withdrawn", "open", [])
    assert await _reminders(db_session, bot_id) == []


async def test_withdrawing_after_the_manager_already_rejected(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """反过来，拒绝先到：撤回不能盖掉它，拒绝理由照样交回助理。"""
    bot_id, manager_id, row_id = await _requested(db_session)

    async def withdraw(session: AsyncSession) -> str:
        return await _code(ar.withdraw(session, bot_id, 1))

    async with uncommitted(db_engine) as first:
        manager = await first.get(User, manager_id)
        assert manager is not None
        await ar.reject(first, row_id, actor=manager, note="不批")
        out, _ = await meanwhile(db_engine, first, withdraw)
    assert out == "request_not_found"
    assert await _ends(db_session) == ("rejected", "open", [])
    assert [r["reminder"] for r in await _reminders(db_session, bot_id)] == ["gap_rejected"]


async def test_a_gap_solved_while_the_manager_rejects_stays_solved(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """缺口刚被别处解决：拒绝照记，但不把缺口放回，也不叫助理再处理一遍。"""
    bot_id, manager_id, row_id = await _requested(db_session)

    async def reject(session: AsyncSession) -> str:
        manager = await session.get(User, manager_id)
        assert manager is not None
        return (await ar.reject(session, row_id, actor=manager, note="不批")).status

    async with uncommitted(db_engine) as first:
        assert len(await gaps.resolve(first, bot_id, "business_system", {"orders": 1})) == 1
        out, _ = await meanwhile(db_engine, first, reject)
    assert out == "rejected"
    assert await _ends(db_session) == ("rejected", "resolved", [])
    assert "gap_rejected" not in [r["reminder"] for r in await _reminders(db_session, bot_id)]


async def test_each_request_is_announced_once_to_every_manager(db_session: AsyncSession) -> None:
    bot, owner, _ = await _setup(db_session, allowed=[])
    other = User(login_name="admin2", display_name="赵六", role="platform_admin")
    db_session.add(other)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=other.id, platform="feishu", platform_user_id="zhaoliu"))

    async def ask() -> None:
        await ar.open_request(db_session, bot, 1, write=False, reason="查订单", actor=owner)

    await ask()
    assert await _notified(db_session) == ["wangwu", "zhaoliu"]
    # 在途时再提一次：不另建，也不再打扰审批人。
    assert await _code(ask()) == "gap_not_open"
    assert await _notified(db_session) == ["wangwu", "zhaoliu"]
    # 撤回后重新提的是另一张：审批人要再收到。
    await ar.withdraw(db_session, bot.id, 1)
    await ask()
    assert await _notified(db_session) == ["wangwu", "wangwu", "zhaoliu", "zhaoliu"]
