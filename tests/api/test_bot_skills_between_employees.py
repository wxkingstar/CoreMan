"""两位 AI 员工各有技能和待审申请：在一位的页面上看不到、也不会被另一位的挡住。"""

from __future__ import annotations

from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotSkill, Skill, SkillApproval, User
from coreman.core.timeutils import utcnow
from tests.api.test_bot_skills import prepare


async def _neighbour_with_skills(session: AsyncSession, bot: Bot, skill: Skill) -> Bot:
    """别人的员工：装了一个自己的技能，另外正在申请同一个 `skill`。"""
    owner = User(login_name="neighbour", display_name="另一位创建者")
    session.add(owner)
    await session.flush()
    other = Bot(
        bot_key="other_bot",
        name="另一位员工",
        platform=bot.platform,
        created_by=owner.id,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/other_bot",
        credentials_enc="unused",
    )
    private = Skill(name="private-notes", source_id=skill.source_id, enabled=True)
    session.add_all([other, private])
    await session.flush()
    session.add_all(
        [
            BotSkill(
                bot_id=other.id,
                skill_id=private.id,
                status="installed",
                installed_at=utcnow(),
                security_prompt="别人的安全要求",
            ),
            SkillApproval(
                bot_id=other.id,
                skill_id=skill.id,
                requested_security_prompt="别人的申请内容",
                skill_revision=skill.revision,
                request_inputs_enc="unused",
                requested_by=owner.id,
            ),
        ]
    )
    await session.commit()
    return other


async def _page(client: httpx.AsyncClient, bot: Bot) -> dict[str, Any]:
    reply = await client.get(f"/api/admin/bots/{bot.id}/skills")
    assert reply.status_code == 200, reply.text
    assert "别人的" not in reply.text
    return reply.json()["data"]


async def test_skill_page_shows_only_this_employees_skills_and_requests(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    await _neighbour_with_skills(db_session, bot, skill)
    assert await _page(client, bot) == {"items": [], "pending_approvals": []}

    # 别人正在申请同一个技能，不耽误自己申请；申请后页面上只有自己的那一份。
    asked = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"user_env_vars": {"API_KEY": "synthetic"}, "selected_env_groups": ["erp"]},
    )
    assert asked.status_code == 200, asked.text
    page = await _page(client, bot)
    assert [item["name"] for item in page["items"]] == ["query"]
    assert [row["bot_id"] for row in page["pending_approvals"]] == [str(bot.id)]
