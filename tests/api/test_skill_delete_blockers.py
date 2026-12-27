"""目录删除技能：还没装完的、设成全局的都不能删，并说清楚先去处理什么。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import BotSkill, GlobalSkill, Skill
from tests.api.conftest import login_as
from tests.api.test_bot_skills import prepare


async def _delete(client: httpx.AsyncClient, skill: Skill) -> tuple[int, str]:
    answer = await client.delete(f"/api/admin/skills/{skill.id}", headers={"If-Match": "1"})
    return answer.status_code, str(answer.json().get("message"))


@pytest.mark.parametrize("status", ["installing", "failed", "pending_approval"])
async def test_a_skill_not_fully_installed_yet_cannot_be_deleted(
    client: httpx.AsyncClient, db_session: AsyncSession, status: str
) -> None:
    """有员工正在装、装失败等着重装：先在那位员工处停用，否则他会一直停在装了一半的样子。"""
    bot, skill, _ = await prepare(client, db_session)
    row = BotSkill(bot_id=bot.id, skill_id=skill.id, status=status)
    db_session.add(row)
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    code, message = await _delete(client, skill)
    assert code == 409 and "仍有 1 个 AI 员工" in message and bot.name in message
    await db_session.refresh(skill)
    assert skill.deleted_at is None and skill.enabled

    row.status = "uninstalled"
    await db_session.commit()
    assert (await _delete(client, skill))[0] == 200


async def test_a_global_skill_cannot_be_deleted_even_before_anyone_has_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """刚设成全局、还没给任何员工装上：先取消全局再删。"""
    bot, skill, _ = await prepare(client, db_session)
    db_session.add(GlobalSkill(skill_id=skill.id, set_by=bot.created_by))
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    code, message = await _delete(client, skill)
    assert code == 409 and "先取消全局" in message
    await db_session.refresh(skill)
    assert skill.deleted_at is None and skill.enabled

    await db_session.execute(delete(GlobalSkill))
    await db_session.commit()
    assert (await _delete(client, skill))[0] == 200
