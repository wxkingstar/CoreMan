"""技能申请：提醒谁来审、批准前复查什么、留什么痕；手动重装过的技能归员工自己。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotMember,
    BotSkill,
    BusinessSystem,
    OutboxItem,
    PlatformApp,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
    UserIdentity,
)
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute, prepare
from tests.api.test_global_skills import prepare as prepare_global
from tests.api.test_global_skills import toggle
from tests.fakes.runtime_node import add_node_relay

REQUEST = {"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "synthetic-user-secret"}}
APPROVE = {"decision": "approve", "approved_databases": ["erp"]}


async def _login_owner(client: httpx.AsyncClient, session: AsyncSession, bot: Bot) -> User:
    owner = await session.get(User, bot.created_by)
    assert owner is not None
    return await login_existing(client, session, owner)


async def _request(client: httpx.AsyncClient, bot_id: uuid.UUID, skill_id: uuid.UUID) -> dict:
    reply = await client.post(f"/api/admin/bots/{bot_id}/skills/{skill_id}/install", json=REQUEST)
    assert reply.status_code == 200, reply.text
    data = reply.json()["data"]
    assert data["status"] == "pending_approval"
    return data


async def _review(client: httpx.AsyncClient, approval_id: str, body: dict) -> httpx.Response:
    return await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review", json=body, headers={"If-Match": "1"}
    )


def _app(name: str, platform: str, *capabilities: str, enabled: bool = True) -> PlatformApp:
    return PlatformApp(
        name=name,
        platform=platform,
        capabilities=list(capabilities),
        secret_enc="unused",
        enabled=enabled,
    )


async def _person(
    session: AsyncSession, name: str, *, role: str, status: str = "active", **identities: str
) -> User:
    user = User(login_name=name, display_name=name, role=role, status=status)
    session.add(user)
    await session.flush()
    for platform, platform_user_id in identities.items():
        session.add(
            UserIdentity(user_id=user.id, platform=platform, platform_user_id=platform_user_id)
        )
    return user


async def _notices(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).where(OutboxItem.kind == "notify")))


async def test_a_request_reminds_every_serving_committee_member(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    app = _app("通知", "wecom", "notify", "login")
    db_session.add_all(
        [
            app,
            # 这三个都不能拿来发：没有通知能力、已停用、别的平台。
            _app("登录", "wecom", "login"),
            _app("旧通知", "wecom", "notify", enabled=False),
            _app("飞书通知", "feishu", "notify"),
        ]
    )
    first = await _person(db_session, "c1", role="ai_committee", wecom="wx-c1", feishu="fs-c1")
    second = await _person(db_session, "c2", role="ai_committee", wecom="wx-c2")
    await _person(db_session, "c3", role="ai_committee", status="disabled", wecom="wx-c3")
    await _person(db_session, "c4", role="ai_committee", feishu="fs-c4")
    await _person(db_session, "m1", role="member", wecom="wx-m1")
    await db_session.commit()

    data = await _request(client, bot.id, skill.id)
    assert data["notifications_queued"] == 2
    rows = await _notices(db_session)
    assert sorted(row.target["platform_user_id"] for row in rows) == ["wx-c1", "wx-c2"]
    assert {row.target["user_id"] for row in rows} == {str(first.id), str(second.id)}
    for row in rows:
        assert (row.platform, row.bot_id, row.status) == ("wecom", None, "pending")
        assert row.target["platform_app_id"] == str(app.id)
        assert row.target["skill_approval_id"] == data["approval"]["id"]
        # 只说是哪位员工、哪个技能：申请的范围与填的密钥留在审批页看。
        assert row.payload == {
            "msgtype": "text",
            "content": ("技能授权待审核\n机器人：销售\n技能：query\n请在 CoreMan 审批页查看申请。"),
        }


@pytest.mark.parametrize("enabled", [[False], [True, True]], ids=["disabled", "ambiguous"])
async def test_a_request_goes_through_unannounced_unless_one_notice_app_fits(
    client: httpx.AsyncClient, db_session: AsyncSession, enabled: list[bool]
) -> None:
    """没有可用的通知应用，或有两个分不清该用哪个：不发提醒，申请照常提交。"""
    bot, skill, _ = await prepare(client, db_session, internal=True)
    db_session.add_all(
        _app(f"通知{index}", "wecom", "notify", enabled=value)
        for index, value in enumerate(enabled)
    )
    await _person(db_session, "c1", role="ai_committee", wecom="wx-c1")
    await db_session.commit()
    data = await _request(client, bot.id, skill.id)
    assert data["notifications_queued"] == 0 and await _notices(db_session) == []


async def _change_after_request(
    session: AsyncSession, change: str, bot: Bot, skill: Skill, requester: User
) -> None:
    if change == "skill":
        skill.description = "申请之后换了内容"
    elif change == "source":
        source = await session.get(SkillSource, skill.source_id)
        assert source is not None
        source.git_url = "https://github.com/example/other-skills.git"
    elif change == "runtime":
        bot.relay_server_id = (await add_node_relay(session, name="node-2")).id
    elif change == "directory":
        bot.working_dir = "/data/skills/moved"
    elif change == "requester_removed":
        await session.execute(
            delete(BotMember).where(BotMember.bot_id == bot.id, BotMember.user_id == requester.id)
        )
    else:
        requester.status = "disabled"
    await session.commit()


@pytest.mark.parametrize(
    ("change", "status", "message"),
    [
        ("skill", 409, "技能目录已变更"),
        ("source", 409, "技能来源已变更"),
        ("runtime", 409, "实例或工作目录已变更"),
        ("directory", 409, "实例或工作目录已变更"),
        ("requester_removed", 403, "申请人已失去机器人管理权限"),
        ("requester_disabled", 403, "申请人已失去机器人管理权限"),
    ],
    ids=["skill", "source", "runtime", "directory", "requester_removed", "requester_disabled"],
)
async def test_a_request_that_no_longer_matches_cannot_be_approved(
    client: httpx.AsyncClient, db_session: AsyncSession, change: str, status: int, message: str
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    requester = await login_as(client, db_session, login_name="helper")
    db_session.add(BotMember(bot_id=bot.id, user_id=requester.id))
    await db_session.commit()
    approval_id = (await _request(client, bot.id, skill.id))["approval"]["id"]
    await _change_after_request(db_session, change, bot, skill, requester)

    await login_as(client, db_session, role="ai_committee")
    reply = await _review(client, approval_id, APPROVE)
    assert reply.status_code == status, reply.text
    assert message in reply.json()["message"]
    # 单子原样留着，没有排安装，也没记成批准过。
    row = await db_session.get(SkillApproval, uuid.UUID(approval_id), populate_existing=True)
    assert row is not None
    assert (row.status, row.reviewed_by, row.approved_databases) == ("pending", None, None)
    assert await db_session.scalar(select(Task.id)) is None
    installed = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert installed is not None and installed.status == "pending_approval"
    actions = set(await db_session.scalars(select(AuditLog.action)))
    assert "skill.approval_approved" not in actions
    # 审批人仍可驳回，让申请人重新提交。
    assert (await _review(client, approval_id, {"decision": "reject"})).status_code == 200


async def test_skill_requests_decisions_and_removal_are_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    rejected = (await _request(client, bot.id, skill.id))["approval"]["id"]
    reviewer = await login_as(client, db_session, role="ai_committee")
    assert (await _review(client, rejected, {"decision": "reject"})).status_code == 200
    await login_existing(client, db_session, owner)
    approved = (await _request(client, bot.id, skill.id))["approval"]["id"]
    await login_existing(client, db_session, reviewer)
    assert (await _review(client, approved, APPROVE)).status_code == 200
    await login_existing(client, db_session, owner)
    path = f"/api/admin/bots/{bot.id}/skills"
    [item] = (await client.get(path)).json()["data"]["items"]
    removed = await client.delete(f"{path}/{skill.id}", headers={"If-Match": str(item["revision"])})
    assert removed.status_code == 200, removed.text

    rows = list(
        await db_session.scalars(
            select(AuditLog).where(AuditLog.action.like("skill.%")).order_by(AuditLog.id)
        )
    )
    assert [(row.action, row.actor_id, row.actor_login) for row in rows] == [
        ("skill.approval_requested", owner.id, owner.login_name),
        ("skill.approval_rejected", reviewer.id, reviewer.login_name),
        ("skill.approval_requested", owner.id, owner.login_name),
        ("skill.approval_approved", reviewer.id, reviewer.login_name),
        ("skill.uninstalled", owner.id, owner.login_name),
    ]
    for row in rows:
        assert (row.target_type, row.target_id) == ("bot", str(bot.id))
        assert row.diff == {"skill_id": [None, str(skill.id)]}


async def _install_done(session: AsyncSession, engine: AsyncEngine, key: tuple[Any, Any]) -> None:
    row = await session.get(BotSkill, key, populate_existing=True)
    assert row is not None and row.install_task_id is not None
    task = await execute(session, engine, row.install_task_id)
    assert task.status == "succeeded", task.error_message


async def _status(session: AsyncSession, key: tuple[Any, Any]) -> str:
    row = await session.get(BotSkill, key, populate_existing=True)
    assert row is not None
    return row.status


async def test_a_reinstalled_global_skill_stays_when_it_stops_being_global(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, other, skill, _, _ = await prepare_global(client, db_session, monkeypatch)
    other.relay_server_id = bot.relay_server_id
    await db_session.commit()
    mine, theirs = (bot.id, skill.id), (other.id, skill.id)
    committee = await login_as(client, db_session, role="ai_committee")
    assert (await toggle(client, skill.id, is_global=True)).status_code == 200
    await _install_done(db_session, db_engine, mine)
    await _install_done(db_session, db_engine, theirs)

    # 员工的管理员自己又装了一次：从此这个技能归这位员工。
    await _login_owner(client, db_session, bot)
    path = f"/api/admin/bots/{mine[0]}/skills"
    reply = await client.post(f"{path}/{mine[1]}/install", json={})
    assert reply.status_code == 200, reply.text
    await _install_done(db_session, db_engine, mine)
    [item] = (await client.get(path)).json()["data"]["items"]
    assert item["installed_globally"] is False

    await login_existing(client, db_session, committee)
    reply = await toggle(client, mine[1], is_global=False)
    assert [row["bot_id"] for row in reply.json()["data"]["uninstalled"]] == [str(theirs[0])]
    assert await _status(db_session, mine) == "installed"
    assert await _status(db_session, theirs) == "uninstalled"


@pytest.mark.parametrize(
    ("reinstalled", "left"),
    [(True, "installed"), (False, "uninstalled")],
    ids=["reinstalled", "untouched"],
)
async def test_revoking_a_system_keeps_the_companion_skill_that_was_reinstalled(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    reinstalled: bool,
    left: str,
) -> None:
    bot, _, skill, _, _ = await prepare_global(client, db_session, monkeypatch)
    db_session.add(
        BusinessSystem(
            key="lookup",
            name="Lookup",
            token_delivery="mcp",
            mcp_url="https://mcp.example.test/mcp",
            companion_skill_id=skill.id,
            allowed_bot_ids=[bot.id],
        )
    )
    await db_session.commit()
    await _login_owner(client, db_session, bot)
    key = (bot.id, skill.id)
    grants = f"/api/admin/bots/{bot.id}/system-grants"

    async def grant(*systems: str) -> None:
        current = (await client.get(f"/api/admin/bots/{key[0]}")).json()["data"]["version"]
        reply = await client.put(
            grants, json={"system_keys": list(systems)}, headers={"If-Match": str(current)}
        )
        assert reply.status_code == 200, reply.text

    await grant("lookup")
    await _install_done(db_session, db_engine, key)
    if reinstalled:
        reply = await client.post(f"/api/admin/bots/{key[0]}/skills/{key[1]}/install", json={})
        assert reply.status_code == 200, reply.text
        await _install_done(db_session, db_engine, key)
    await grant()
    assert await _status(db_session, key) == left
