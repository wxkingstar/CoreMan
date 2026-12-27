"""技能什么时候不能装：当不了业务系统的配套，或内部技能的批准在装的过程中失效。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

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
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute
from tests.api.test_bot_skills import prepare as requesting
from tests.api.test_system_mcp_admin import MCP_URL, skill_of
from tests.integration.worker_helpers import seed_bot

SSO = {"url": "https://skill.example.com/mcp", "audience": "skill"}
MISSING, DISABLED = "配套技能不存在", "配套技能已停用"
SEPARATE, REVIEWED = "SSO 委托 MCP 需要独立安装", "配套技能需要审批，不能随系统自动安装"
UNFIT = {
    "removed": MISSING,
    "disabled": DISABLED,
    "sso": SEPARATE,
    "internal": REVIEWED,
    "needs_input": "配套技能需要填写安装参数，不能随系统自动安装",
}


def _spoil(skill: Skill, change: str) -> None:
    if change == "removed":
        skill.deleted_at = utcnow()
    elif change == "disabled":
        skill.enabled = False
    elif change == "sso":
        skill.install_type, skill.mcp_sso = "mcp", SSO
    elif change == "internal":
        skill.security_level = "internal"
    else:
        skill.user_env_vars = {"API_KEY": {"required": True}}


# ---- 业务系统的配套技能 -----------------------------------------------------------


@pytest.mark.parametrize("change", ["unknown", "removed", "disabled", "sso"])
async def test_a_system_cannot_be_saved_with_a_companion_that_cannot_be_installed(
    client, db_session, change: str
) -> None:  # type: ignore[no-untyped-def]
    """保存时就说明原因，不等到给员工授权才发现装不上说明。"""
    await login_as(client, db_session, role="platform_admin")
    skill = await skill_of(db_session)
    companion = skill.id
    if change == "unknown":
        companion = uuid.uuid4()
    else:
        _spoil(skill, change)
        await db_session.commit()
    body = {
        "key": "lookup",
        "name": "Lookup",
        "token_delivery": "mcp",
        "mcp_url": MCP_URL,
        "allowed_bot_ids": [],
        "companion_skill_id": str(companion),
    }
    refused = await client.post("/api/admin/systems", json=body)
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == UNFIT.get(change, MISSING)
    assert await db_session.scalar(select(BusinessSystem)) is None


@pytest.mark.parametrize("change", list(UNFIT))
async def test_a_grant_is_refused_when_its_companion_became_unfit(
    client, db_session, change: str
) -> None:  # type: ignore[no-untyped-def]
    """系统配好之后技能才停用、改成要审批等：授权不成立，免得员工拿到系统却没有说明。"""
    bot, _, _ = await seed_bot(db_session)
    skill = await skill_of(db_session)
    system = BusinessSystem(
        key="lookup",
        name="Lookup",
        token_delivery="mcp",
        mcp_url=MCP_URL,
        companion_skill_id=skill.id,
        allowed_bot_ids=[bot.id],
    )
    db_session.add(system)
    _spoil(skill, change)
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    refused = await client.put(
        f"/api/admin/bots/{bot.id}/system-grants",
        json={"system_keys": ["lookup"]},
        headers={"If-Match": str(bot.version)},
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["message"] == UNFIT[change]
    for table in (BotSystemGrant, BotSkill, Task):
        assert await db_session.scalar(select(table)) is None


# ---- 内部技能的批准 ---------------------------------------------------------------

LAPSED = "内部技能审批已失效，或与本次安装的数据库、安全提示不一致"


@pytest.mark.parametrize(
    ("change", "when"),
    [
        ("withdrawn", "queued"),
        ("withdrawn", "installing"),
        ("narrowed", "installing"),
        ("widened", "installing"),
        ("other_policy", "installing"),
        ("reviewer_demoted", "installing"),
    ],
)
async def test_an_internal_skill_is_not_enabled_once_its_approval_lapsed(
    client, db_session, db_engine, monkeypatch: pytest.MonkeyPatch, change: str, when: str
) -> None:  # type: ignore[no-untyped-def]
    """批准后要排队、节点上还要装一会儿，这期间批准变了就不算数：员工拿不到所选数据库的密钥。"""
    bot, skill, cipher = await requesting(client, db_session, internal=True)
    asked = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}},
    )
    assert asked.status_code == 200, asked.text
    approval_id = uuid.UUID(asked.json()["data"]["approval"]["id"])
    reviewer = await login_as(client, db_session, role="ai_committee")
    approved = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert approved.status_code == 200, approved.text
    task_id = approved.json()["data"]["task_id"]

    async def lapse() -> None:
        approval = await db_session.get(SkillApproval, approval_id, populate_existing=True)
        if change == "withdrawn":
            approval.status = "withdrawn"
        elif change == "narrowed":
            approval.approved_databases = []
        elif change == "widened":
            approval.approved_databases = ["erp", "crm"]
        elif change == "other_policy":
            approval.approved_security_prompt = "Only orders table"
        else:
            reviewer.role = "member"
        await db_session.commit()

    sent: list[Any] = []

    async def node(relay, cipher, operation, payload):  # type: ignore[no-untyped-def]
        sent.append(operation)
        if when == "installing":
            await lapse()
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", node)
    if when == "queued":
        await lapse()
    task = await execute(db_session, db_engine, task_id)
    assert task.status == "failed"
    # 说清楚节点上动过没有：没动过的处理好重新提交就行，动过的要先去看看。
    if when == "queued":
        assert sent == [] and task.error_message == f"安装未执行：{LAPSED}，请处理后重新提交。"
    else:
        assert sent == ["install-skill"]
        assert task.error_message.startswith(f"安装未完成：{LAPSED}；远端操作已执行")
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert (row.status, row.installed_at, row.approved_by) == ("failed", None, None)
    current = await db_session.get(Bot, bot.id, populate_existing=True)
    assert "DB_PASSWORD" not in await installs.effective_env(db_session, cipher, current)
