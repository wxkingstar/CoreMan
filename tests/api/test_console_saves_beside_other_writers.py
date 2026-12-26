"""管理台保存时，另一处正好也在改同一项：等它落定，再按最新的样子决定，不覆盖、不重复。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import event, select, update

from coreman.core.db.models import (
    AuditLog,
    BotSkill,
    GlobalSkill,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpAccount,
    SkillMcpPool,
    Task,
)
from coreman.core.knowledge import installation as installs
from coreman.core.relay import seat_switch
from coreman.core.timeutils import utcnow
from tests.api import test_global_skills as global_cases
from tests.api import test_mcp_oauth as mcp_cases
from tests.api import test_skill_mcp_sso as sso_cases
from tests.api.conftest import login_as
from tests.api.test_runtime_seats import SEAT, base, prepare, seats
from tests.integration.overlap import alongside, uncommitted

SKILLS = "/api/admin/skills"


def sent(request: Awaitable[httpx.Response]) -> Callable[[Any], Awaitable[httpx.Response]]:
    async def call(_session: Any) -> httpx.Response:
        return await request

    return call


# 运行时席位 -------------------------------------------------------------------------------------


async def _two_seats(client: Any, session: Any) -> tuple[RuntimeNode, RelayServer]:
    node, relay = await prepare(client, session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    await session.commit()
    return node, relay


async def test_pausing_two_seats_at_once_pauses_both(client, db_session, db_engine) -> None:
    node, relay = await _two_seats(client, db_session)
    async with uncommitted(db_engine) as first:
        row = await first.get(RelayServer, relay.id, with_for_update=True)
        row.paused_seats = ["default"]
        await first.flush()
        response, waited = await alongside(
            db_engine, first, sent(client.post(f"{base(node)}/{SEAT}/pause"))
        )
    assert waited and response.status_code == 200, response.text
    await db_session.refresh(relay)
    assert relay.paused_seats == sorted(["default", SEAT])


async def test_a_seat_removed_meanwhile_cannot_be_paused(client, db_session, db_engine) -> None:
    node, relay = await _two_seats(client, db_session)
    async with uncommitted(db_engine) as first:
        await seat_switch.store_seats(first, node.id, "claude", seats(extra=False))
        await first.flush()
        response, _ = await alongside(
            db_engine, first, sent(client.post(f"{base(node)}/{SEAT}/pause"))
        )
    assert response.status_code == 404 and response.json()["message"] == "席位不存在"
    await db_session.refresh(relay)
    assert not relay.paused_seats


async def test_pausing_waits_without_blocking_the_heartbeat(client, db_session, db_engine) -> None:
    """心跳先改节点再改实例：暂停等节点时不能先占着实例那一行，否则两边互相等。"""
    node, relay = await _two_seats(client, db_session)
    async with uncommitted(db_engine) as first:
        await first.get(RuntimeNode, node.id, with_for_update=True)

        def reach_instance(session: Any) -> None:
            instance = select(RelayServer.id).where(RelayServer.id == relay.id)
            session.execute(instance.with_for_update(nowait=True))

        # 暂停已经在等节点时，心跳接着去改实例。
        event.listen(first.sync_session, "before_commit", reach_instance, once=True)
        response, waited = await alongside(
            db_engine, first, sent(client.post(f"{base(node)}/{SEAT}/pause"))
        )
    assert waited and response.status_code == 200, response.text
    await db_session.refresh(relay)
    assert relay.paused_seats == [SEAT]


# 技能目录 ---------------------------------------------------------------------------------------


@pytest.fixture
async def catalog(client, db_session, monkeypatch):
    bot, _, skill, _, _ = await global_cases.prepare(client, db_session, monkeypatch)
    actor = await login_as(client, db_session, role="ai_committee")
    return bot, skill, actor


async def _hold(session: Any, skill: Skill, *, share: bool = False) -> Skill:
    """和产品里一样拿技能这一行的锁：安装、设全局、账号池是共享锁，删除和保存是独占锁。"""
    row = await session.get(Skill, skill.id, with_for_update={"read": True} if share else True)
    assert row is not None
    return row


async def _delete(session: Any, skill: Skill) -> None:
    row = await _hold(session, skill)
    row.deleted_at, row.enabled = utcnow(), False
    await session.flush()


async def test_a_skill_being_installed_cannot_be_deleted(
    client, db_session, db_engine, catalog
) -> None:
    bot, skill, _ = catalog
    async with uncommitted(db_engine) as first:
        await _hold(first, skill, share=True)
        first.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installing"))
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            sent(client.delete(f"{SKILLS}/{skill.id}", headers={"If-Match": str(skill.revision)})),
        )
    assert response.status_code == 409 and "仍有 1 个 AI 员工在用" in response.json()["message"]
    await db_session.refresh(skill)
    assert skill.deleted_at is None and skill.enabled


async def test_a_skill_getting_an_account_pool_cannot_be_switched_to_sso(
    app, client, db_session, db_engine
) -> None:
    _, cipher, actor, source = await sso_cases.setup(app, client, db_session)
    skill = Skill(
        name="lookup",
        source_id=source.id,
        enabled=True,
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=cipher.encrypt(json.dumps(mcp_cases.REMOTE), installs.MCP_AAD),
    )
    db_session.add(skill)
    await db_session.commit()
    body = {
        "name": skill.name,
        "source_id": str(source.id),
        "install_type": "mcp",
        "enabled": True,
        "mcp_sso": sso_cases.SSO,
    }
    async with uncommitted(db_engine) as first:
        await _hold(first, skill, share=True)
        first.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
        await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            sent(
                client.put(
                    f"{SKILLS}/{skill.id}", json=body, headers={"If-Match": str(skill.revision)}
                )
            ),
        )
    assert response.status_code == 409, response.text
    assert response.json()["message"] == "请先关闭 MCP 账号池"
    await db_session.refresh(skill)
    assert skill.mcp_sso is None and skill.mcp_config_enc


async def test_a_skill_deleted_meanwhile_does_not_become_global(
    client, db_session, db_engine, catalog
) -> None:
    _, skill, _ = catalog
    async with uncommitted(db_engine) as first:
        await _delete(first, skill)
        response, _ = await alongside(
            db_engine, first, sent(global_cases.toggle(client, skill.id, is_global=True))
        )
    assert response.status_code == 404, response.text
    assert await db_session.scalar(select(GlobalSkill)) is None
    assert await db_session.scalar(select(Task).where(Task.kind == "skill_install")) is None


async def test_setting_global_right_after_someone_cancels_it_still_takes_effect(
    client, db_session, db_engine, catalog
) -> None:
    _, skill, actor = catalog
    assert (await global_cases.toggle(client, skill.id, is_global=True)).status_code == 200
    async with uncommitted(db_engine) as first:
        await _hold(first, skill, share=True)
        await first.delete(await first.get(GlobalSkill, skill.id, with_for_update=True))
        await first.flush()
        response, _ = await alongside(
            db_engine, first, sent(global_cases.toggle(client, skill.id, is_global=True))
        )
    assert response.status_code == 200, response.text
    entries = list(await db_session.scalars(select(GlobalSkill.skill_id)))
    assert entries == [skill.id]


@pytest.mark.parametrize("uninstalling", [True, False])
async def test_retiring_a_guide_settles_with_the_install_being_changed(
    app, client, db_session, db_engine, uninstalling: bool
) -> None:
    """去掉说明标记时，员工那条安装记录正好在改：卸掉的不会又被改动，还装着的也不能漏掉。"""
    bot, _, admin, source = await sso_cases.setup(app, client, db_session)
    old = sso_cases.SSO | {"git_guide": True}
    skill = Skill(name="lookup", source_id=source.id, enabled=True, install_type="mcp", mcp_sso=old)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(
        BotSkill(
            bot_id=bot.id,
            skill_id=skill.id,
            status="installed",
            installed_at=utcnow(),
            mcp_sso=old,
        )
    )
    await db_session.commit()
    body = {
        "name": skill.name,
        "source_id": str(source.id),
        "install_type": "mcp",
        "enabled": True,
        "mcp_sso": sso_cases.SSO,
    }
    async with uncommitted(db_engine) as first:
        installed = await first.get(BotSkill, (bot.id, skill.id))
        if uninstalling:
            await installs.uninstall(first, await first.merge(bot), installed, admin)
        else:
            installed.error_message = "上次更新的提示"
            await first.flush()
        response, _ = await alongside(
            db_engine,
            first,
            sent(
                client.put(
                    f"{SKILLS}/{skill.id}", json=body, headers={"If-Match": str(skill.revision)}
                )
            ),
        )
    assert response.status_code == 200, response.text
    row = await db_session.scalar(select(BotSkill).execution_options(populate_existing=True))
    kept = ("uninstalled", None) if uninstalling else ("installed", sso_cases.SSO)
    assert (row.status, row.mcp_sso) == kept
    log = await db_session.scalar(select(AuditLog).where(AuditLog.action == "skill.update"))
    assert log.diff["retired_guide_bot_ids"][0] == ([] if uninstalling else [str(bot.id)])


# 账号池 -----------------------------------------------------------------------------------------


async def _pooled(client: Any, session: Any, *, enabled: bool) -> tuple[Skill, Any, str]:
    _, skill, _ = await mcp_cases.prepare(client, session)
    actor = await login_as(client, session, role="ai_committee")
    if enabled:
        session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
        await session.commit()
    return skill, actor, f"{SKILLS}/{skill.id}/mcp-pool"


async def test_a_skill_deleted_meanwhile_gets_no_account_pool(
    client, db_session, db_engine
) -> None:
    skill, _, path = await _pooled(client, db_session, enabled=False)
    async with uncommitted(db_engine) as first:
        await _delete(first, skill)
        response, _ = await alongside(
            db_engine, first, sent(client.put(path, json={"enabled": True}))
        )
    assert response.status_code == 404, response.text
    assert await db_session.scalar(select(SkillMcpPool)) is None


async def test_closing_a_pool_someone_just_closed_reinstalls_nobody_again(
    client, db_session, db_engine
) -> None:
    skill, _, path = await _pooled(client, db_session, enabled=True)
    async with uncommitted(db_engine) as first:
        await first.delete(await first.get(SkillMcpPool, skill.id, with_for_update=True))
        await first.flush()
        response, _ = await alongside(
            db_engine, first, sent(client.put(path, json={"enabled": False}))
        )
    assert response.status_code == 200 and response.json()["data"]["enabled"] is False
    assert await db_session.scalar(select(Task).where(Task.kind == "skill_install")) is None


async def test_turning_an_account_on_wins_over_a_pause_saved_just_before(
    client, db_session, db_engine
) -> None:
    skill, actor, path = await _pooled(client, db_session, enabled=True)
    account = SkillMcpAccount(
        skill_id=skill.id,
        label="设计",
        credentials_enc="unused",
        authorized_by=actor.id,
        authorized_at=utcnow(),
    )
    db_session.add(account)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        await first.execute(
            update(SkillMcpAccount).where(SkillMcpAccount.id == account.id).values(enabled=False)
        )
        response, _ = await alongside(
            db_engine,
            first,
            sent(client.patch(f"{path}/accounts/{account.id}", json={"enabled": True})),
        )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["accounts"][0]["enabled"] is True
    await db_session.refresh(account)
    assert account.enabled is True
