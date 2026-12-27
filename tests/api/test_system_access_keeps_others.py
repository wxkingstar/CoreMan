"""给一位助理开通一个系统：它原有的授权、名单里别的员工都不受影响。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import access_requests
from coreman.core.db.models import Bot, BotSystemGrant, BusinessSystem, User
from tests.api.conftest import login_as
from tests.api.my_assistant_helpers import URL
from tests.api.test_my_assistant_gap_requests import _seed as seed_gap
from tests.api.test_system_access_admin import PATH

pytestmark = pytest.mark.usefixtures("assistant_master")


async def _grants(session: AsyncSession, bot: Bot) -> dict[str, bool]:
    rows = await session.execute(
        select(BotSystemGrant.system_key, BotSystemGrant.allow_write).where(
            BotSystemGrant.bot_id == bot.id
        )
    )
    return {key: write for key, write in rows.all()}


async def _already_granted(session: AsyncSession, bot: Bot, owner: User) -> None:
    """助理本来就能写 crm、只能读 stock。"""
    for key, write in (("crm", True), ("stock", False)):
        session.add(BusinessSystem(key=key, name=key, allowed_bot_ids=[bot.id]))
        await session.flush()
        session.add(
            BotSystemGrant(bot_id=bot.id, system_key=key, allow_write=write, granted_by=owner.id)
        )
    await session.commit()


@pytest.mark.parametrize(("seen_rank", "write"), [(0, False), (1, True)])
async def test_the_owners_one_click_grant_keeps_existing_grants(
    client: httpx.AsyncClient, db_session: AsyncSession, seen_rank: int, write: bool
) -> None:
    bot, owner = await seed_gap(client, db_session, ["self"], seen_rank=seen_rank)
    await _already_granted(db_session, bot, owner)
    r = await client.post(f"{URL}/gaps/G001/grant")
    assert r.status_code == 200, r.text
    # 新开的按缺口要的级别给，原来的两个级别都不变：能写的没降成只读，只读的也没升成能写。
    assert await _grants(db_session, bot) == {"crm": True, "stock": False, "orders": write}


async def _colleague_bot(session: AsyncSession, key: str) -> Bot:
    creator = User(login_name=f"owner-{key}", display_name="同事", source="sync")
    session.add(creator)
    await session.flush()
    bot = Bot(
        bot_key=key,
        platform="feishu",
        name=key,
        created_by=creator.id,
        model="m",
        working_dir=f"/srv/{key}",
        credentials_enc="",
    )
    session.add(bot)
    await session.flush()
    return bot


async def test_approving_an_assistants_request_keeps_the_others_on_the_allowlist(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, owner = await seed_gap(client, db_session, [])
    first = await _colleague_bot(db_session, "first_bot")
    second = await _colleague_bot(db_session, "second_bot")
    system = await db_session.get(BusinessSystem, "orders")
    assert system is not None
    system.allowed_bot_ids = [second.id, first.id]
    db_session.add(BotSystemGrant(bot_id=second.id, system_key="orders", allow_write=True))
    row = await access_requests.open_request(
        db_session, bot, 1, write=False, reason="查客户订单状态", actor=owner
    )
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    r = await client.post(f"{PATH}/{row.id}/decide", json={"decision": "approve", "note": ""})
    assert r.status_code == 200, r.text
    system = await db_session.get(BusinessSystem, "orders", populate_existing=True)
    assert system is not None and system.allowed_bot_ids == [second.id, first.id, bot.id]
    assert await _grants(db_session, second) == {"orders": True}
    assert await _grants(db_session, bot) == {"orders": False}
