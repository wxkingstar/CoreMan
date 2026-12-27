import uuid

import pytest
from sqlalchemy import select
from structlog.testing import capture_logs

from coreman.core.db.models import (
    Bot,
    BotSkill,
    EnvPreset,
    RelayServer,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
)
from coreman.core.errors import ApiError
from coreman.core.knowledge import installation as installs
from coreman.core.relay.agent_client import AgentError
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.integration.worker_helpers import build_ctx, seed_bot


async def prepare(client, session, *, internal=False):
    bot, relay, cipher = await seed_bot(session, env={"MANUAL_KEY": "manual"})
    relay.agent_token_enc = cipher.encrypt("synthetic-long-token", "relay_servers.agent_token_enc")
    source = SkillSource(
        key="tools", label="Tools", git_url="https://github.com/example/skills.git"
    )
    session.add(source)
    await session.flush()
    skill = Skill(
        name="query",
        source_id=source.id,
        enabled=True,
        security_level="internal" if internal else "public",
        selectable_env_groups={"erp": "ERP"} if internal else {},
        user_env_vars={"API_KEY": {"required": True}},
        security_prompt_template="Only approved tables" if internal else None,
    )
    session.add_all(
        [
            skill,
            EnvPreset(
                group_key="erp",
                label="ERP",
                vars_enc=cipher.encrypt(
                    '{"DB_PASSWORD":"synthetic-password"}', installs.PRESET_AAD
                ),
            ),
        ]
    )
    await session.commit()
    await login_existing(client, session, await session.get(User, bot.created_by))
    return bot, skill, cipher


async def execute(session, engine, task_id):
    task = await session.get(Task, task_id)
    task.status, task.claimed_at, task.heartbeat_at = "running", utcnow(), utcnow()
    await session.commit()
    await skill_install.SkillInstallHandler().run(build_ctx(engine, task))
    await session.refresh(task)
    return task


async def test_public_install_secret_layer_and_uninstall(
    client, db_session, db_engine, monkeypatch
):
    bot, skill, cipher = await prepare(client, db_session)
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append(payload)
        assert "API_KEY" not in str(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    path = f"/api/admin/bots/{bot.id}/skills/{skill.id}"
    result = await client.post(
        path + "/install", json={"user_env_vars": {"API_KEY": "synthetic-user-secret"}}
    )
    assert result.status_code == 200, result.text
    task_id = result.json()["data"]["task_id"]
    task = await execute(db_session, db_engine, task_id)
    assert task.status == "succeeded", task.error_message
    assert calls[0]["skill_name"] == "query"
    assert "synthetic-user-secret" not in str(task.payload)
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert row.status == "installed"
    assert await installs.effective_env(db_session, cipher, bot) == {
        "API_KEY": "synthetic-user-secret",
        "MANUAL_KEY": "manual",
    }
    result = await client.get(f"/api/admin/bots/{bot.id}/skills")
    assert "synthetic-user-secret" not in result.text
    revision = result.json()["data"]["items"][0]["revision"]
    assert (await client.delete(path, headers={"If-Match": str(revision)})).status_code == 200
    db_session.expire_all()
    from coreman.core.db.models import Bot

    bot = await db_session.get(Bot, uuid.UUID(path.split("/")[4]))
    assert await installs.effective_env(db_session, cipher, bot) == {"MANUAL_KEY": "manual"}


@pytest.mark.parametrize("username", [None, "demo-user"])
async def test_install_forwards_source_token_with_its_git_username(
    client, db_session, db_engine, monkeypatch, username
):
    from coreman.core.knowledge.git_auth import SOURCE_TOKEN_AAD

    bot, skill, cipher = await prepare(client, db_session)
    source = await db_session.get(SkillSource, skill.source_id)
    source.access_token_enc = cipher.encrypt("synthetic-source-token", SOURCE_TOKEN_AAD)
    source.git_username = username
    await db_session.commit()
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    result = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"user_env_vars": {"API_KEY": "synthetic-user-secret"}},
    )
    assert result.status_code == 200, result.text
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    assert calls[0]["git_access_token"] == "synthetic-source-token"
    # 未填用户名时不下发，节点沿用 oauth2，旧节点也不受影响。
    assert calls[0].get("git_username") == username


async def test_internal_approval_binds_scope_actor_and_catalog(
    client, db_session, db_engine, monkeypatch
):
    bot, skill, _ = await prepare(client, db_session, internal=True)
    path = f"/api/admin/bots/{bot.id}/skills/{skill.id}/install"
    result = await client.post(
        path, json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}}
    )
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    approval_id = data["approval"]["id"]
    assert (await db_session.scalar(select(Task))) is None
    assert (
        await client.post(
            f"/api/admin/skill-approvals/{approval_id}/review",
            json={"decision": "approve"},
            headers={"If-Match": "1"},
        )
    ).status_code == 403
    reviewer = await login_as(client, db_session, role="ai_committee")
    review_path = f"/api/admin/skill-approvals/{approval_id}/review"
    assert (
        await client.post(
            review_path,
            json={"decision": "approve", "approved_databases": ["erp", "other"]},
            headers={"If-Match": "1"},
        )
    ).status_code == 422
    result = await client.post(
        review_path,
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert result.status_code == 200, result.text
    task_id = result.json()["data"]["task_id"]
    task = await db_session.get(Task, task_id)
    assert task.user_id == reviewer.id
    skill.description = "catalog changed after approval"
    await db_session.commit()
    calls = []

    async def agent(*args):
        calls.append(args)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, task_id)
    assert task.status == "failed" and not calls
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert row.status == "failed" and row.installed_at is None
    # 校验在下发前失败：说明远端没有执行，而不是笼统的「可能已执行」。
    expected = "安装未执行：技能已停用或修改，或安装记录已变化，请处理后重新提交。"
    assert row.error_message == task.error_message == expected
    approval = await db_session.get(SkillApproval, uuid.UUID(approval_id))
    assert approval.status == "approved"


async def test_internal_install_without_security_policy(client, db_session, db_engine, monkeypatch):
    bot, skill, _ = await prepare(client, db_session, internal=True)
    bot_id, skill_id = bot.id, skill.id
    path = f"/api/admin/bots/{bot_id}/skills/{skill_id}/install"
    # 显式清空覆盖目录模板：技能自身已做约束时申请可不附加安全约束。
    result = await client.post(
        path,
        json={
            "selected_env_groups": ["erp"],
            "user_env_vars": {"API_KEY": "secret"},
            "requested_security_prompt": "  ",
        },
    )
    assert result.status_code == 200, result.text
    approval = result.json()["data"]["approval"]
    assert approval["requested_security_prompt"] == ""
    await login_as(client, db_session, role="ai_committee")
    review_path = f"/api/admin/skill-approvals/{approval['id']}/review"
    assert (
        await client.post(review_path, json={"decision": "approve"}, headers={"If-Match": "1"})
    ).status_code == 422
    result = await client.post(
        review_path,
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert result.status_code == 200, result.text
    row = await db_session.get(SkillApproval, uuid.UUID(approval["id"]))
    assert row.approved_security_prompt is None

    async def agent(*args):
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    db_session.expire_all()
    installed = await db_session.get(BotSkill, (bot_id, skill_id))
    assert installed.status == "installed" and installed.security_prompt is None
    assert "安全约束" not in (await db_session.get(Bot, bot_id)).merged_system_prompt


async def test_install_cancelled_during_agent_cannot_resurrect(
    client, db_session, db_engine, monkeypatch
):
    bot, skill, _ = await prepare(client, db_session)
    path = f"/api/admin/bots/{bot.id}/skills/{skill.id}"
    result = await client.post(path + "/install", json={"user_env_vars": {"API_KEY": "secret"}})
    task_id = result.json()["data"]["task_id"]

    async def agent(*args):
        listing = (await client.get(f"/api/admin/bots/{bot.id}/skills")).json()["data"]
        assert (
            await client.delete(path, headers={"If-Match": str(listing["items"][0]["revision"])})
        ).status_code == 200
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, task_id)
    assert task.status in ("failed", "cancelled")
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert row.status == "uninstalled" and row.installed_at is None


async def test_approved_install_policy_survives_edit_and_lost_task(
    client, db_session, db_engine, monkeypatch
):
    bot, skill, cipher = await prepare(client, db_session, internal=True)
    bot_id, skill_id = bot.id, skill.id
    path = f"/api/admin/bots/{bot_id}/skills/{skill_id}"
    body = {"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}}
    result = await client.post(path + "/install", json=body)
    approval_id = result.json()["data"]["approval"]["id"]
    await login_as(client, db_session, role="ai_committee")
    result = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={
            "decision": "approve",
            "approved_databases": ["erp"],
            "approved_security_prompt": "Only orders table",
        },
        headers={"If-Match": "1"},
    )
    assert result.status_code == 200, result.text

    async def agent(*args):
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    await db_session.refresh(bot)
    assert "Only orders table" in bot.merged_system_prompt
    assert (await installs.effective_env(db_session, cipher, bot))[
        "DB_PASSWORD"
    ] == "synthetic-password"
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.patch(
        f"/api/admin/bots/{bot_id}",
        json={"system_prompt": "updated base"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert (
        bot.merged_system_prompt.startswith("updated base")
        and "Only orders table" in bot.merged_system_prompt
    )
    # 失联旧安装不能把已安装的授权抹掉，也不能自动重放远端操作。
    row = await db_session.get(BotSkill, (bot_id, skill_id))
    row.status, row.install_task_id = "installing", task.id
    task.status = "failed"
    await db_session.commit()
    assert await installs.recover_installations(db_session, utcnow()) == 1
    await db_session.commit()
    assert row.status == "failed" and row.install_task_id is None
    assert "DB_PASSWORD" in await installs.effective_env(db_session, cipher, bot)
    assert await installs.recover_installations(db_session, utcnow()) == 0
    await db_session.rollback()
    bot = await db_session.get(Bot, bot_id)
    await db_session.refresh(row)
    assert (await client.delete(path, headers={"If-Match": str(row.revision)})).status_code == 200
    await db_session.refresh(row)
    await db_session.refresh(bot)
    assert "Only orders table" not in bot.merged_system_prompt
    assert "DB_PASSWORD" not in await installs.effective_env(db_session, cipher, bot)


async def failed_install(client, db_session, db_engine, monkeypatch, agent):
    bot, skill, _ = await prepare(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    monkeypatch.setattr(skill_install, "call_agent", agent)
    path = f"/api/admin/bots/{bot_id}/skills/{skill_id}/install"
    result = await client.post(path, json={"user_env_vars": {"API_KEY": "secret"}})
    assert result.status_code == 200, result.text
    with capture_logs() as logs:
        task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "failed"
    task_id, task_error = task.id, task.error_message
    db_session.expire_all()
    row = await db_session.get(BotSkill, (bot_id, skill_id))
    assert row.status == "failed" and row.install_task_id is None
    assert row.error_message == task_error
    failures = [entry for entry in logs if entry["event"] == "skill_install_failed"]
    assert len(failures) == 1
    assert failures[0]["task_id"] == task_id and failures[0]["bot_id"] == str(bot_id)
    assert failures[0]["skill_id"] == str(skill_id)
    return bot_id, row, failures[0]


async def test_install_failure_shows_the_node_reason(client, db_session, db_engine, monkeypatch):
    async def agent(*args):
        raise AgentError(
            "Agent 未完成操作，请查看该实例状态",
            code="operation_failed",
            detail="Git 来源不在白名单内",
        )

    bot_id, row, log = await failed_install(client, db_session, db_engine, monkeypatch, agent)
    assert row.error_message == (
        "运行时节点报告安装失败：Git 来源不在白名单内。"
        "该节点版本较旧，安装技能仍受 Git 白名单限制：请升级运行时节点，"
        "或在节点 config.json 的 git_hosts 中加入技能仓库域名后重启服务。"
    )
    assert log["error_code"] == "operation_failed" and log["error_type"] == "AgentError"
    assert log["detail"] == "Git 来源不在白名单内" and log["remote"] is True
    listing = (await client.get(f"/api/admin/bots/{bot_id}/skills")).json()["data"]["items"]
    assert listing[0]["error_message"] == row.error_message


@pytest.mark.parametrize(
    ("error", "code", "expected"),
    [
        # 旧版节点只回 execution_failed：提示查看节点日志或升级。
        (
            AgentError("Agent 连接失败（ConnectError）", code="execution_failed"),
            "execution_failed",
            "运行时节点执行安装时出错，未返回具体原因",
        ),
        # 其它 Agent 错误的文本不入库。
        (AgentError("synthetic-private-output"), "agent_error", skill_install.INCOMPLETE),
        (
            AgentError("x", code="operation_failed", detail="操作失败（退出码 128）"),
            "operation_failed",
            "运行时节点报告安装失败：操作失败（退出码 128）。Git 或 npx 命令失败",
        ),
        (RuntimeError("synthetic-private-output"), "RuntimeError", skill_install.INCOMPLETE),
    ],
)
async def test_install_failure_reasons_never_carry_raw_errors(
    client, db_session, db_engine, monkeypatch, error, code, expected
):
    async def agent(*args):
        raise error

    _, row, log = await failed_install(client, db_session, db_engine, monkeypatch, agent)
    assert row.error_message.startswith(expected)
    assert "synthetic-private-output" not in row.error_message
    assert "synthetic-private-output" not in str(log)
    assert log["error_code"] == code


async def test_check_failure_after_the_node_ran_says_so(client, db_session, db_engine, monkeypatch):
    async def agent(relay, *args):
        # 安装期间实例配置被修改（乐观锁版本号变化）。
        stored = await db_session.get(RelayServer, relay.id)
        stored.name = "renamed during install"
        await db_session.commit()
        return {"success": True}

    _, row, log = await failed_install(client, db_session, db_engine, monkeypatch, agent)
    assert row.error_message == (
        "安装未完成：安装期间实例或环境变量配置发生了变化；远端操作已执行，请检查实例状态后重新提交。"
    )
    assert log["error_code"] == "installation_configuration_changed_during_execution"
    assert log["remote"] is True


async def test_upgrade_reinstalls_with_previous_scope_and_fresh_env(
    client, db_session, db_engine, monkeypatch
):
    bot, skill, cipher = await prepare(client, db_session, internal=True)
    bot_id, skill_id = bot.id, skill.id
    result = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}},
    )
    approval_id = result.json()["data"]["approval"]["id"]
    assert (await client.post(f"/api/admin/skills/{skill_id}/upgrade")).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    result = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={
            "decision": "approve",
            "approved_databases": ["erp"],
            "approved_security_prompt": "Only orders table",
        },
        headers={"If-Match": "1"},
    )
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    # 目录与预设都变了：旧审批对应旧修订号，升级要按原范围重新批准并重算环境变量。
    skill.description, skill.version = "new release", "2.0.0"
    preset = await db_session.get(EnvPreset, "erp")
    preset.vars_enc = cipher.encrypt('{"DB_PASSWORD":"rotated"}', installs.PRESET_AAD)
    await db_session.commit()
    # 升级人是委员会成员但不是该机器人的管理员。
    upgrader_id = (await login_as(client, db_session, role="ai_committee")).id
    result = await client.post(f"/api/admin/skills/{skill_id}/upgrade")
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["skipped"] == [] and len(data["queued"]) == 1
    again = (await client.post(f"/api/admin/skills/{skill_id}/upgrade")).json()["data"]
    assert again["queued"] == [] and len(again["skipped"]) == 1
    task = await execute(db_session, db_engine, data["queued"][0]["task_id"])
    assert task.status == "succeeded", task.error_message
    assert len(calls) == 2
    db_session.expire_all()
    row = await db_session.get(BotSkill, (bot_id, skill_id))
    assert row.status == "installed" and row.version == "2.0.0"
    assert row.selected_env_groups == ["erp"] and row.security_prompt == "Only orders table"
    assert row.approved_by == upgrader_id
    bot = await db_session.get(Bot, bot_id)
    env = await installs.effective_env(db_session, cipher, bot)
    assert env["DB_PASSWORD"] == "rotated" and env["API_KEY"] == "secret"
    assert "Only orders table" in bot.merged_system_prompt


async def test_upgrade_skips_disabled_skill_and_uninstalled_bots(client, db_session):
    bot, skill, _ = await prepare(client, db_session)
    await login_as(client, db_session, role="platform_admin")
    result = await client.post(f"/api/admin/skills/{skill.id}/upgrade")
    assert result.status_code == 200, result.text
    assert result.json()["data"] == {"queued": [], "skipped": []}
    skill.enabled = False
    await db_session.commit()
    assert (await client.post(f"/api/admin/skills/{skill.id}/upgrade")).status_code == 409


async def test_switch_reinstalls_with_current_approval(client, db_session, db_engine, monkeypatch):
    from tests.fakes.runtime_node import add_node_relay

    bot, skill, cipher = await prepare(client, db_session, internal=True)
    bot_id, skill_id, owner_id = bot.id, skill.id, bot.created_by
    result = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}},
    )
    approval_id = result.json()["data"]["approval"]["id"]
    reviewer_id = (await login_as(client, db_session, role="ai_committee")).id
    result = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    calls = []

    async def agent(relay, cipher, operation, payload):
        calls.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    # 模拟换机：绑定已换到新实例和新目录，技能被标为失败，由换机的员工管理员发起重装。
    db_session.expire_all()
    target = await add_node_relay(db_session, name="target")
    bot = await db_session.get(Bot, bot_id, populate_existing=True)
    bot.relay_server_id, bot.working_dir = target.id, "/home/ai/moved"
    row = await db_session.get(BotSkill, (bot_id, skill_id), populate_existing=True)
    row.status = "failed"
    owner = await db_session.get(User, owner_id)
    await installs.reinstall_after_switch(db_session, cipher, bot=bot, rows=[row], actor=owner)
    await db_session.commit()
    assert row.status == "installing"
    task = await execute(db_session, db_engine, row.install_task_id)
    assert task.status == "succeeded", task.error_message
    assert task.user_id == owner_id and calls[-1]["project_dir"] == "/home/ai/moved"
    db_session.expire_all()
    row = await db_session.get(BotSkill, (bot_id, skill_id))
    assert row.status == "installed" and row.approved_by == reviewer_id
    assert row.selected_env_groups == ["erp"]
    assert (
        await db_session.scalar(
            select(SkillApproval.id).where(SkillApproval.id != uuid.UUID(approval_id))
        )
        is None
    )


ASSISTANT_REFUSED = "个人助理暂不支持安装技能"


async def as_assistant(session, bot):
    """把夹具里的员工改成创建者本人的个人助理（助理只能是飞书）。"""
    from tests.integration.assistant_helpers import into_assistant

    owner = await session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(session, bot, owner)
    return owner


@pytest.mark.parametrize("internal", [False, True])
async def test_assistant_install_is_refused_before_anything_is_queued(client, db_session, internal):
    """技能安装在助理工作目录里、沙箱外跑 npx：入口直接拒绝，不排任务也不提交审批。"""
    bot, skill, _ = await prepare(client, db_session, internal=internal)
    bot_id, skill_id = bot.id, skill.id
    await as_assistant(db_session, bot)
    result = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={
            "selected_env_groups": ["erp"] if internal else [],
            "user_env_vars": {"API_KEY": "secret"},
        },
    )
    assert result.status_code == 422 and ASSISTANT_REFUSED in result.text, result.text
    assert await db_session.scalar(select(Task.id)) is None
    assert await db_session.scalar(select(SkillApproval.id)) is None
    assert await db_session.get(BotSkill, (bot_id, skill_id)) is None


async def test_assistant_install_task_never_reaches_the_node(
    client, db_session, db_engine, monkeypatch
):
    """排队之后才成了助理（或别的路径插进来的任务）：执行时拒绝，不向节点下发安装。"""
    bot, skill, _ = await prepare(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    calls = []

    async def agent(*args):
        calls.append(args[2])
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    result = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"user_env_vars": {"API_KEY": "secret"}},
    )
    assert result.status_code == 200, result.text
    await as_assistant(db_session, bot)
    with capture_logs() as logs:
        task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert calls == []
    assert task.status == "failed"
    assert task.error_message == f"安装未执行：{ASSISTANT_REFUSED}，请处理后重新提交。"
    (failure,) = [entry for entry in logs if entry["event"] == "skill_install_failed"]
    assert failure["error_code"] == "installation_assistant_unsupported"
    assert failure["remote"] is False
    db_session.expire_all()
    row = await db_session.get(BotSkill, (bot_id, skill_id))
    assert row.status == "failed" and row.install_task_id is None


async def test_every_queue_path_refuses_an_assistant(client, db_session):
    """一键升级、审批通过、系统授权的配套技能、换机重装都经 `installation.queue`，助理一律不排。"""
    bot, skill, cipher = await prepare(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    owner = await as_assistant(db_session, bot)
    with pytest.raises(ApiError) as caught:
        await installs.queue(db_session, cipher, bot=bot, skill=skill, actor=owner, inputs={})
    assert caught.value.status_code == 422 and ASSISTANT_REFUSED in caught.value.message
    # 授权业务系统时随系统自动装的配套技能：不需要输入的技能本来会直接排队。
    skill.user_env_vars = {}
    with pytest.raises(ApiError) as caught:
        await installs.install_companion(
            db_session, cipher, bot=bot, skill=skill, actor=owner, system_key="crm"
        )
    assert ASSISTANT_REFUSED in caught.value.message
    await db_session.rollback()
    # 目录页一键升级：助理被跳过并写明原因，没有排出任务。
    skill = await db_session.get(Skill, skill_id)
    skill.user_env_vars = {}
    db_session.add(
        BotSkill(bot_id=bot_id, skill_id=skill_id, status="installed", installed_at=utcnow())
    )
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    result = await client.post(f"/api/admin/skills/{skill_id}/upgrade")
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    assert data["queued"] == [] and ASSISTANT_REFUSED in data["skipped"][0]["reason"]
    assert await db_session.scalar(select(Task.id)) is None


async def test_partial_mask_is_refused(client, db_session):
    bot, _skill, _cipher = await prepare(client, db_session)
    url = f"/api/admin/bots/{bot.id}"
    shown = (await client.get(url)).json()["data"]
    masked = shown["env_vars"]["MANUAL_KEY"]
    r = await client.patch(
        url,
        json={"env_vars": {"MANUAL_KEY": "newvalue" + masked[2:]}},
        headers={"If-Match": f'"{shown["version"]}"'},
    )
    assert r.status_code == 422
    assert "MANUAL_KEY" in r.json()["message"]


async def test_installed_skill_reports_its_data_source(client, db_session, db_engine, monkeypatch):
    bot, skill, _cipher = await prepare(client, db_session)
    skill.data_sources = {"mysql": "MySQL", "doris": "Doris"}
    skill.default_data_source = "mysql"
    skill.user_env_vars = {}
    await db_session.commit()

    async def agent(relay, cipher, operation, payload):
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    url = f"/api/admin/bots/{bot.id}/skills"
    r = await client.post(f"{url}/{skill.id}/install", json={"data_source": "doris"})
    task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    item = (await client.get(url)).json()["data"]["items"][0]
    assert item["data_source"] == "doris"


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_rotated_preset_reaches_every_skill_sharing_it(
    client, db_session, db_engine, monkeypatch, order
):
    """两个技能共用一套预设：改了预设的值，点哪个的升级都能换上新值，员工随时能取到环境变量。"""
    bot, first, cipher = await prepare(client, db_session)
    first.user_env_vars, first.env_groups = {}, ["erp"]
    second = Skill(name="report", source_id=first.source_id, enabled=True, env_groups=["erp"])
    db_session.add(second)
    await db_session.commit()
    bot_id, skills = bot.id, (first.id, second.id)

    async def agent(*args):
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    for skill_id in skills:
        r = await client.post(f"/api/admin/bots/{bot_id}/skills/{skill_id}/install", json={})
        task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
        assert task.status == "succeeded", task.error_message
    await login_as(client, db_session, role="ai_committee")
    r = await client.put(
        "/api/admin/env-presets/erp",
        json={"group_key": "erp", "label": "ERP", "vars": {"DB_PASSWORD": "rotated-value"}},
        headers={"If-Match": "1"},
    )
    assert r.status_code == 200, r.text
    for index in order:
        data = (await client.post(f"/api/admin/skills/{skills[index]}/upgrade")).json()["data"]
        task = await execute(db_session, db_engine, data["queued"][0]["task_id"])
        assert task.status == "succeeded", task.error_message
        db_session.expire_all()
        bot = await db_session.get(Bot, bot_id)
        env = await installs.effective_env(db_session, cipher, bot)
        assert env["DB_PASSWORD"] == "rotated-value"


@pytest.mark.parametrize("origin", ["user_input", "other_preset"])
async def test_same_variable_from_another_origin_still_conflicts(
    client, db_session, db_engine, monkeypatch, origin
):
    """同名变量一个来自预设、另一个来自人填的值或别的预设：取值不同仍报冲突，不改对方的值。"""
    bot, first, cipher = await prepare(client, db_session)
    first.user_env_vars, first.env_groups = {}, ["erp"]
    second = Skill(name="report", source_id=first.source_id, enabled=True)
    body = {}
    if origin == "user_input":
        # 预设里也有这个变量，但人填的值优先，它的来源就是人填的。
        second.env_groups, second.user_env_vars = ["erp"], {"DB_PASSWORD": {}}
        body = {"user_env_vars": {"DB_PASSWORD": "typed-value"}}
    else:
        second.env_groups = ["crm"]
        db_session.add(
            EnvPreset(
                group_key="crm",
                label="CRM",
                vars_enc=cipher.encrypt('{"DB_PASSWORD":"crm-value"}', installs.PRESET_AAD),
            )
        )
    db_session.add(second)
    await db_session.commit()
    bot_id, first_id, second_id = bot.id, first.id, second.id

    async def agent(*args):
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    outcome = []
    for skill_id, payload in ((second_id, body), (first_id, {})):
        r = await client.post(f"/api/admin/bots/{bot_id}/skills/{skill_id}/install", json=payload)
        task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
        outcome.append(task.status)
    assert outcome == ["succeeded", "failed"]
    assert "同名但取值不同" in task.error_message
    db_session.expire_all()
    env = await installs.effective_env(db_session, cipher, await db_session.get(Bot, bot_id))
    assert env["DB_PASSWORD"] in ("typed-value", "crm-value")
