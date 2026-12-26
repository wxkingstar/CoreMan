"""个人助理能用哪些业务系统只由所有者定：同团队的负责人、管理角色都改不了。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.system_grants import current_grants
from coreman.core.db.models import Bot, BotSystemGrant, BusinessSystem, Team, User
from tests.api.conftest import login_existing
from tests.integration.assistant_helpers import seed_assistant

pytestmark = pytest.mark.usefixtures("assistant_master")


@pytest.mark.parametrize("role", ["member", "team_lead", "ai_committee", "platform_admin"])
async def test_only_the_owner_changes_what_an_assistant_may_use(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    bot, owner = await seed_assistant(db_session)
    team = Team(slug="team-a", name_zh="甲团队")
    db_session.add_all(
        [team, *(BusinessSystem(key=k, name=k, allowed_bot_ids=None) for k in ("crm", "orders"))]
    )
    await db_session.flush()
    # 与所有者、助理同一个团队：被拒不是因为隔着团队。
    owner.team_id = bot.team_id = team.id
    other = User(
        login_name="colleague", display_name="同事", source="manual", role=role, team_id=team.id
    )
    db_session.add_all([other, BotSystemGrant(bot_id=bot.id, system_key="crm", allow_write=False)])
    await db_session.commit()
    bot_id, version = bot.id, bot.version

    async def put() -> httpx.Response:
        return await client.put(
            f"/api/admin/bots/{bot_id}/system-grants",
            json={"system_keys": ["orders"], "write_keys": ["orders"]},
            headers={"If-Match": str(version)},
        )

    await login_existing(client, db_session, other)
    refused = await put()
    assert refused.status_code in (403, 404), refused.text
    db_session.expire_all()
    assert await current_grants(db_session, bot_id) == (["crm"], [])
    assert (await db_session.get_one(Bot, bot_id)).version == version

    # 同一个请求换成所有者就能改：上面被拒只因为不是本人。
    await db_session.refresh(owner)
    await login_existing(client, db_session, owner)
    accepted = await put()
    assert accepted.status_code == 200, accepted.text
    db_session.expire_all()
    assert await current_grants(db_session, bot_id) == (["orders"], ["orders"])
