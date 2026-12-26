"""两位管理员同时处理同一样东西：后到的看到的已经是旧的，要被拒绝，不能盖掉或删掉前一位的改动。"""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotSkill,
    BusinessSystem,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
)
from coreman.core.errors import VERSION_CONFLICT
from tests.api.conftest import login_as
from tests.api.test_bot_skills import prepare
from tests.integration.lockstep import at_once

SEEN = {"If-Match": "1"}


async def _actions(session: AsyncSession) -> set[str]:
    return set(await session.scalars(select(AuditLog.action)))


async def test_a_system_just_edited_is_not_deleted_from_an_older_page(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_as(client, db_session, role="platform_admin")
    url = "/api/admin/systems/stock"
    made = await client.post(
        "/api/admin/systems", json={"key": "stock", "name": "库存", "allowed_bot_ids": []}
    )
    assert made.status_code == 201, made.text
    edited, deleted = await at_once(
        db_engine,
        select(BusinessSystem).where(BusinessSystem.key == "stock"),
        client.put(url, json={"name": "新库存", "allowed_bot_ids": []}, headers=SEEN),
        client.delete(url, headers=SEEN),
    )
    assert edited.status_code == 200, edited.text
    assert (deleted.status_code, deleted.json()["code"]) == (409, VERSION_CONFLICT)
    assert list(await db_session.scalars(select(BusinessSystem.name))) == ["新库存"]
    assert "system.delete" not in await _actions(db_session)


async def test_a_skill_just_edited_is_not_switched_on_from_an_older_page(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    await login_as(client, db_session, role="platform_admin")
    source = SkillSource(key="demo", label="来源", git_url="https://git.example.com/demo.git")
    db_session.add(source)
    await db_session.commit()
    body = {"name": "demo", "source_id": str(source.id), "enabled": False}
    made = await client.post("/api/admin/skills", json=body)
    assert made.status_code == 200, made.text
    url = f"/api/admin/skills/{made.json()['data']['id']}"
    edited, switched = await at_once(
        db_engine,
        select(Skill).where(Skill.name == "demo"),
        client.put(url, json={**body, "description": "改过的说明"}, headers=SEEN),
        client.patch(url, json={"enabled": True}, headers=SEEN),
    )
    assert edited.status_code == 200, edited.text
    assert (switched.status_code, switched.json()["code"]) == (409, VERSION_CONFLICT)
    row = await db_session.scalar(select(Skill))
    assert row is not None and (row.description, row.enabled) == ("改过的说明", False)
    assert "skill.enable" not in await _actions(db_session)


async def test_a_skill_request_decided_twice_at_once_keeps_the_first_decision(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    asked = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "synthetic"}},
    )
    approval = asked.json()["data"]["approval"]["id"]
    await login_as(client, db_session, role="ai_committee")
    url = f"/api/admin/skill-approvals/{approval}/review"
    approved, rejected = await at_once(
        db_engine,
        select(Bot).where(Bot.id == bot.id),
        client.post(url, json={"decision": "approve", "approved_databases": ["erp"]}, headers=SEEN),
        client.post(url, json={"decision": "reject"}, headers=SEEN),
    )
    assert approved.status_code == 200, approved.text
    assert rejected.status_code == 409, rejected.text
    row = await db_session.get(SkillApproval, uuid.UUID(approval), populate_existing=True)
    installed = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert row is not None and row.status == "approved"
    assert installed is not None and installed.status == "installing"
    assert list(await db_session.scalars(select(Task.id))) == [approved.json()["data"]["task_id"]]
    assert "skill.approval_rejected" not in await _actions(db_session)
