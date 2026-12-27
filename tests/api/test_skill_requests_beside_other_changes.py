"""技能的安装、升级、审批、授权登记和转独立 MCP：别人的改动还没提交时进来的，按改完后的样子处理。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.api.routers import bot_skills
from coreman.core.db.models import (
    Bot,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    Skill,
    SkillApproval,
    Task,
    User,
)
from coreman.core.knowledge import installation as installs
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_bot_skills import prepare
from tests.api.test_skill_mcp_sso import SSO, setup
from tests.integration.overlap import alongside, uncommitted


async def _queue_install(session: AsyncSession, cipher: Any, bot_id: Any, skill_id: Any) -> None:
    """另一位管理员的安装：锁住员工、排好任务，还没提交。"""
    bot = await session.get_one(Bot, bot_id, with_for_update=True)
    await installs.queue(
        session,
        cipher,
        bot=bot,
        skill=await session.get_one(Skill, skill_id),
        actor=await session.get_one(User, bot.created_by),
        inputs={},
    )


async def _tasks(session: AsyncSession) -> int:
    return await session.scalar(select(func.count()).select_from(Task)) or 0


async def test_installing_twice_at_once_queues_one_install(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, cipher = await prepare(client, db_session)
    async with uncommitted(db_engine) as first:
        await _queue_install(first, cipher, bot.id, skill.id)
        response, _ = await alongside(
            db_engine,
            first,
            lambda _: client.post(
                f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
                json={"user_env_vars": {"API_KEY": "demo"}},
            ),
        )
    # 后来的人看到的是「还在装」，不是一条笼统的冲突。
    assert response.status_code == 409 and "仍在进行" in response.json()["message"]
    assert await _tasks(db_session) == 1


async def _installed(client: httpx.AsyncClient, session: AsyncSession) -> tuple[Bot, Skill, Any]:
    """已装好的技能；当前登录的是能一键升级的委员会成员。"""
    bot, skill, cipher = await prepare(client, session)
    skill.user_env_vars = {}
    session.add(
        BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed", installed_at=utcnow())
    )
    await session.commit()
    await login_as(client, session, role="ai_committee")
    return bot, skill, cipher


async def test_upgrade_skips_a_bot_being_reinstalled(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, cipher = await _installed(client, db_session)
    async with uncommitted(db_engine) as first:
        await _queue_install(first, cipher, bot.id, skill.id)
        response, _ = await alongside(
            db_engine, first, lambda _: client.post(f"/api/admin/skills/{skill.id}/upgrade")
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["queued"] == []
    assert [(item["bot_id"], "仍在进行" in item["reason"]) for item in data["skipped"]] == [
        (str(bot.id), True)
    ]
    assert await _tasks(db_session) == 1


async def _uninstalling(session: AsyncSession, bot: Bot, skill: Skill) -> None:
    """员工管理员正在卸载：锁住员工、标记已卸载，还没提交。"""
    locked = await session.get_one(Bot, bot.id, with_for_update=True)
    row = await session.get_one(BotSkill, (bot.id, skill.id))
    await installs.uninstall(session, locked, row, await session.get_one(User, bot.created_by))


async def test_upgrade_leaves_a_skill_being_uninstalled_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, _ = await _installed(client, db_session)
    async with uncommitted(db_engine) as first:
        await _uninstalling(first, bot, skill)
        response, waited = await alongside(
            db_engine, first, lambda _: client.post(f"/api/admin/skills/{skill.id}/upgrade")
        )
    assert waited and response.status_code == 200, response.text
    assert response.json()["data"] == {"queued": [], "skipped": []}
    assert await _tasks(db_session) == 0
    assert await db_session.scalar(select(BotSkill.status)) == "uninstalled"


async def test_opening_the_account_pool_leaves_a_skill_being_uninstalled_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """打开账号池要给装着的员工各重装一次：正在卸载的不装回来，也不因此整个打不开。"""
    bot, skill, cipher = await _installed(client, db_session)
    skill.install_type, skill.mcp_oauth = "mcp", True
    skill.mcp_config_enc = cipher.encrypt(
        '{"type": "http", "url": "https://mcp.example.com/mcp"}', installs.MCP_AAD
    )
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await _uninstalling(first, bot, skill)
        response, waited = await alongside(
            db_engine,
            first,
            lambda _: client.put(f"/api/admin/skills/{skill.id}/mcp-pool", json={"enabled": True}),
        )
    assert waited and response.status_code == 200, response.text
    assert response.json()["data"]["enabled"] is True
    assert await _tasks(db_session) == 0
    assert await db_session.scalar(select(BotSkill.status)) == "uninstalled"


async def test_upgrade_stops_when_the_skill_is_being_disabled(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    _, skill, _ = await _installed(client, db_session)
    async with uncommitted(db_engine) as first:
        (await first.get_one(Skill, skill.id)).enabled = False
        await first.flush()
        response, _ = await alongside(
            db_engine, first, lambda _: client.post(f"/api/admin/skills/{skill.id}/upgrade")
        )
    assert response.status_code == 409 and "已停用" in response.json()["message"]
    assert await _tasks(db_session) == 0


async def test_reading_skills_does_not_wait_for_a_change(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """换机要占着员工好几分钟：打开技能页的人不能跟着一直转圈。"""
    bot, _, _ = await prepare(client, db_session)
    async with uncommitted(db_engine) as first:
        await first.get_one(Bot, bot.id, with_for_update=True)
        response, waited = await alongside(
            db_engine, first, lambda _: client.get(f"/api/admin/bots/{bot.id}/skills")
        )
    assert response.status_code == 200, response.text
    assert not waited


async def test_approval_is_refused_when_the_bot_is_moving_directory(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    asked = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "demo"}},
    )
    approval = asked.json()["data"]["approval"]
    await login_as(client, db_session, role="ai_committee")
    async with uncommitted(db_engine) as first:
        (await first.get_one(Bot, bot.id)).working_dir = "/data/skills/moved"
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            lambda _: client.post(
                f"/api/admin/skill-approvals/{approval['id']}/review",
                json={"decision": "approve", "approved_databases": ["erp"]},
                headers={"If-Match": str(approval["version"])},
            ),
        )
    # 申请针对的是旧目录：不能批下去装到已经不用的地方。
    assert response.status_code == 409 and "工作目录已变更" in response.json()["message"]
    assert await db_session.scalar(select(SkillApproval.status)) == "pending"
    assert await _tasks(db_session) == 0


async def test_finished_mcp_login_is_recorded_despite_another_change(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, skill, _ = await prepare(client, db_session)
    skill.install_type, skill.mcp_oauth = "mcp", True
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()

    async def agent(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        return {"success": True, "mcp_oauth": 1}

    monkeypatch.setattr(bot_skills, "call_agent", agent)
    async with uncommitted(db_engine) as first:
        (await first.get_one(BotSkill, (bot.id, skill.id))).version = "2.0"
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            lambda _: client.post(
                f"/api/admin/bots/{bot.id}/skills/{skill.id}/mcp-login/complete",
                json={"session_id": "session-1", "callback_url": "http://localhost/cb?code=x"},
            ),
        )
    # 节点上已经登录成功，授权码也用掉了：不能让人再来一遍。
    assert response.status_code == 200, response.text
    row = (
        await db_session.execute(
            select(BotSkill.version, BotSkill.mcp_authorized_relay_id).where(
                BotSkill.bot_id == bot.id
            )
        )
    ).one()
    assert tuple(row) == ("2.0", bot.relay_server_id)


class Detach:
    """一个有配套说明的 SSO MCP 系统，授权给了一位员工；另有一位没授权的员工。"""

    def __init__(self, client: httpx.AsyncClient, bot: Bot, other: Bot, system: BusinessSystem):
        self.client, self.bot, self.other, self.system = client, bot, other, system

    async def run(self, _: AsyncSession) -> httpx.Response:
        return await self.client.post(
            f"/api/admin/systems/{self.system.key}/detach-mcp",
            json={
                "bot_ids": [str(self.bot.id)],
                "skill_revision": 1,
                "description": "独立安装",
            },
            headers={"If-Match": "1"},
        )


@pytest.fixture
async def detach(app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession) -> Detach:
    bot, _, _, source = await setup(app, client, db_session)
    skill = Skill(name="lookup-mcp", source_id=source.id, enabled=True)
    other = Bot(
        bot_key="demo-bot-2",
        name="演示二号",
        platform=bot.platform,
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/demo-bot-2",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add_all([skill, other])
    await db_session.flush()
    system = _system("lookup_mcp", skill)
    db_session.add(system)
    await db_session.flush()
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key=system.key))
    db_session.add(
        BotSkill(
            bot_id=bot.id,
            skill_id=skill.id,
            status="installed",
            installed_at=utcnow() - timedelta(days=1),
            installed_by_system=system.key,
        )
    )
    await db_session.commit()
    return Detach(client, bot, other, system)


def _system(key: str, skill: Skill) -> BusinessSystem:
    return BusinessSystem(
        key=key,
        name=key,
        token_delivery="mcp",
        token_provider="sso",
        mcp_url=SSO["url"],
        token_audience="mcp",
        companion_skill_id=skill.id,
        allowed_bot_ids=None,
    )


async def _grants(session: AsyncSession) -> set[Any]:
    return set(await session.scalars(select(BotSystemGrant.bot_id)))


async def test_detach_goes_through_after_a_bot_edit(
    detach: Detach, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    async with uncommitted(db_engine) as first:
        (await first.get_one(Bot, detach.bot.id)).name = "新名字"
        await first.flush()
        response, _ = await alongside(db_engine, first, detach.run)
    assert response.status_code == 200, response.text
    assert await _grants(db_session) == set()
    name = select(Bot.name).where(Bot.id == detach.bot.id)
    assert await db_session.scalar(name) == "新名字"


async def test_detach_notices_a_grant_being_added(
    detach: Detach, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """管理员核对名单之后又有人授权给了另一位员工：漏掉他的话，他的系统权限会悄悄失效。"""
    async with uncommitted(db_engine) as first:
        await first.get_one(Bot, detach.other.id, with_for_update=True)
        await first.get_one(BusinessSystem, detach.system.key, with_for_update=True)
        first.add(BotSystemGrant(bot_id=detach.other.id, system_key=detach.system.key))
        await first.flush()
        response, _ = await alongside(db_engine, first, detach.run)
    assert response.status_code == 409 and "名单变化" in response.json()["message"]
    assert await _grants(db_session) == {detach.bot.id, detach.other.id}


async def test_detach_notices_another_system_taking_the_same_guide(
    detach: Detach, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    async with uncommitted(db_engine) as first:
        skill = await first.scalar(select(Skill))
        assert skill is not None
        first.add(_system("second_mcp", skill))
        await first.flush()
        response, _ = await alongside(db_engine, first, detach.run)
    assert response.status_code == 409 and "其他系统的引用" in response.json()["message"]
    assert await _grants(db_session) == {detach.bot.id}
    assert await db_session.scalar(select(Skill.install_type)) == "git"
