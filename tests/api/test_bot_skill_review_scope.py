"""内部技能的申请与审批：必须选范围、拒绝后的状态、只批准一部分时按批准范围安装。"""

import json
import uuid

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import AuditLog, BotSkill, EnvPreset, SkillApproval, Task, User
from coreman.core.knowledge import installation as installs
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute, prepare


@pytest.fixture
def node_installs(monkeypatch):
    """节点一端：记下平台下发过的安装。"""
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append((operation, payload["skill_name"]))
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    return calls


async def prepare_two_scopes(client, session):
    """技能可选 erp、crm 两组数据库，各配一份预设。"""
    bot, skill, cipher = await prepare(client, session, internal=True)
    skill.selectable_env_groups = {"erp": "ERP", "crm": "CRM"}
    session.add(
        EnvPreset(
            group_key="crm",
            label="CRM",
            vars_enc=cipher.encrypt('{"CRM_PASSWORD":"synthetic-crm"}', installs.PRESET_AAD),
        )
    )
    await session.commit()
    return bot, skill, cipher


async def apply(client, bot_id, skill_id, groups):
    return await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"selected_env_groups": groups, "user_env_vars": {"API_KEY": "secret"}},
    )


async def review(client, approval_id, **body):
    return await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review", json=body, headers={"If-Match": "1"}
    )


async def test_internal_skill_needs_a_database_scope(client, db_session):
    bot, skill, _ = await prepare(client, db_session, internal=True)
    bot_id, skill_id = bot.id, skill.id
    r = await apply(client, bot_id, skill_id, [])
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "请选择申请的数据库范围"
    assert await db_session.scalar(select(func.count()).select_from(SkillApproval)) == 0
    assert await db_session.get(BotSkill, (bot_id, skill_id)) is None

    # 技能本身没有可选范围时，不该逼着人选。
    skill.selectable_env_groups = {}
    await db_session.commit()
    r = await apply(client, bot_id, skill_id, [])
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] == "pending_approval"


async def test_rejected_request_is_closed_and_can_be_submitted_again(client, db_session):
    bot, skill, _ = await prepare(client, db_session, internal=True)
    bot_id, skill_id = bot.id, skill.id
    applicant = await db_session.get(User, bot.created_by)
    approval_id = (await apply(client, bot_id, skill_id, ["erp"])).json()["data"]["approval"]["id"]
    reviewer_id = (await login_as(client, db_session, role="ai_committee")).id
    r = await review(client, approval_id, decision="reject", comment="范围太大")
    assert r.status_code == 200, r.text
    assert r.json()["data"]["task_id"] is None

    approval = await db_session.get(SkillApproval, uuid.UUID(approval_id), populate_existing=True)
    assert (approval.status, approval.reviewed_by) == ("rejected", reviewer_id)
    assert approval.review_comment == "范围太大" and approval.reviewed_at is not None
    assert approval.approved_databases is None
    assert await db_session.scalar(select(func.count()).select_from(Task)) == 0
    actions = await db_session.scalars(select(AuditLog.action).order_by(AuditLog.id))
    assert list(actions) == ["skill.approval_requested", "skill.approval_rejected"]
    # 已经处理过的单子不能再批。
    r = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": str(approval.version)},
    )
    assert r.status_code == 409, r.text

    # 员工的技能列表不再显示待审批，申请人可以重新申请。
    await login_existing(client, db_session, applicant)
    listing = (await client.get(f"/api/admin/bots/{bot_id}/skills")).json()["data"]
    assert [item["status"] for item in listing["items"]] == ["uninstalled"]
    assert listing["pending_approvals"] == []
    r = await apply(client, bot_id, skill_id, ["erp"])
    assert r.status_code == 200, r.text
    listing = (await client.get(f"/api/admin/bots/{bot_id}/skills")).json()["data"]
    assert [item["status"] for item in listing["items"]] == ["pending_approval"]
    assert [row["id"] for row in listing["pending_approvals"]] == [
        r.json()["data"]["approval"]["id"]
    ]


async def test_rejecting_a_scope_change_keeps_the_installed_skill(
    client, db_session, db_engine, node_installs
):
    bot, skill, cipher = await prepare_two_scopes(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    applicant = await db_session.get(User, bot.created_by)
    first = (await apply(client, bot_id, skill_id, ["erp"])).json()["data"]["approval"]["id"]
    reviewer = await login_as(client, db_session, role="ai_committee")
    r = await review(client, first, decision="approve", approved_databases=["erp"])
    task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message

    await login_existing(client, db_session, applicant)
    second = (await apply(client, bot_id, skill_id, ["erp", "crm"])).json()["data"]["approval"]
    await login_existing(client, db_session, reviewer)
    r = await review(client, second["id"], decision="reject")
    assert r.status_code == 200, r.text
    # 被拒的是这次改动，原来装好的那份照常能用。
    row = await db_session.get(BotSkill, (bot_id, skill_id), populate_existing=True)
    assert (row.status, row.selected_env_groups) == ("installed", ["erp"])
    await db_session.refresh(bot)
    env = await installs.effective_env(db_session, cipher, bot)
    assert env["DB_PASSWORD"] == "synthetic-password" and "CRM_PASSWORD" not in env


async def test_partial_approval_installs_only_the_approved_databases(
    client, db_session, db_engine, node_installs
):
    bot, skill, cipher = await prepare_two_scopes(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    r = await apply(client, bot_id, skill_id, ["erp", "crm"])
    approval_id = r.json()["data"]["approval"]["id"]
    await login_as(client, db_session, role="ai_committee")
    r = await review(client, approval_id, decision="approve", approved_databases=["erp"])
    assert r.status_code == 200, r.text
    task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    assert node_installs == [("install-skill", "query")]

    row = await db_session.get(BotSkill, (bot_id, skill_id), populate_existing=True)
    assert (row.status, row.selected_env_groups) == ("installed", ["erp"])
    assert row.approved_databases == ["erp"]
    await db_session.refresh(bot)
    assert await installs.effective_env(db_session, cipher, bot) == {
        "MANUAL_KEY": "manual",
        "API_KEY": "secret",
        "DB_PASSWORD": "synthetic-password",
    }


async def test_install_beyond_the_approved_databases_is_refused(
    client, db_session, db_engine, node_installs
):
    bot, skill, cipher = await prepare_two_scopes(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    r = await apply(client, bot_id, skill_id, ["erp", "crm"])
    approval_id = r.json()["data"]["approval"]["id"]
    await login_as(client, db_session, role="ai_committee")
    r = await review(client, approval_id, decision="approve", approved_databases=["erp"])
    assert r.status_code == 200, r.text
    # 安装任务里带的范围比批准的多：安装前的核对是最后一道，不能靠排队那一步没写错。
    task = await db_session.get(Task, r.json()["data"]["task_id"])
    inputs = json.loads(cipher.decrypt(task.payload["inputs_enc"], installs.INPUTS_AAD))
    inputs["selected_env_groups"] = ["erp", "crm"]
    task.payload = {
        **task.payload,
        "inputs_enc": cipher.encrypt(json.dumps(inputs), installs.INPUTS_AAD),
    }
    await db_session.commit()

    task = await execute(db_session, db_engine, task.id)
    assert task.status == "failed" and node_installs == []
    expected = "内部技能审批已失效，或与本次安装的数据库、安全提示不一致"
    assert expected in task.error_message
    row = await db_session.get(BotSkill, (bot_id, skill_id), populate_existing=True)
    assert row.status == "failed" and row.installed_at is None
    await db_session.refresh(bot)
    assert await installs.effective_env(db_session, cipher, bot) == {"MANUAL_KEY": "manual"}
