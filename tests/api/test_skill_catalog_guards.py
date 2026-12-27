"""技能目录的把关：谁能改、表单自相矛盾时拒绝、全局技能不能改到装不上、同步途中有变化就作废。"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select, text

from coreman import cli
from coreman.api.routers import skill_catalog
from coreman.core.bots.secrets import decrypt_json, encrypt_json
from coreman.core.db.models import (
    AuditLog,
    BusinessSystem,
    EnvPreset,
    GlobalSkill,
    Skill,
    SkillMcpPool,
    SkillSource,
)
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import catalog_sync
from coreman.core.knowledge.installation import MCP_AAD
from tests.api.conftest import login_as
from tests.api.test_skill_mcp_sso import SSO, setup

REPO = "https://git.example.com/group/skills.git"
REMOTE = {"type": "http", "url": "https://mcp.example.com/mcp"}


async def add_source(session, key: str = "tools", git_url: str | None = REPO) -> SkillSource:
    source = SkillSource(key=key, label=key, git_url=git_url)
    session.add(source)
    await session.commit()
    return source


async def add_skill(session, source: SkillSource, **fields) -> Skill:
    skill = Skill(**{"name": "report", "source_id": source.id, "enabled": True, **fields})
    session.add(skill)
    await session.commit()
    return skill


async def save(client, skill: Skill, **changes):
    """按目录页的做法整份保存，只改 `changes` 里的几项。"""
    body = {
        "name": skill.name,
        "source_id": str(skill.source_id),
        "install_type": skill.install_type,
        "enabled": skill.enabled,
        **changes,
    }
    return await client.put(
        f"/api/admin/skills/{skill.id}", json=body, headers={"If-Match": str(skill.revision)}
    )


@pytest.mark.parametrize("role", ["member", "team_lead"])
async def test_only_managers_can_edit_skills_and_env_presets(client, db_session, app, role):
    cipher = app.state.cipher
    skill = await add_skill(db_session, await add_source(db_session))
    preset = EnvPreset(
        group_key="db_main",
        label="主库",
        vars_enc=encrypt_json(cipher, {"DB_HOST": "db.example.com"}, skill_catalog.PRESET_AAD),
    )
    db_session.add(preset)
    await db_session.commit()
    await login_as(client, db_session, role=role)

    other_repo = "https://other.example.com/group/skills.git"
    assert (await save(client, skill, external_repo_url=other_repo)).status_code == 403
    path = "/api/admin/env-presets/"
    body = {"group_key": "db_main", "label": "主库", "vars": {"DB_HOST": "other.example.com"}}
    changed = await client.put(path + "db_main", json=body, headers={"If-Match": "1"})
    assert changed.status_code == 403
    added = await client.put(
        path + "db_new", json=body | {"group_key": "db_new"}, headers={"If-Match": "0"}
    )
    assert added.status_code == 403

    await db_session.refresh(skill)
    assert (skill.external_repo_url, skill.revision) == (None, 1)
    [stored] = await db_session.scalars(select(EnvPreset).execution_options(populate_existing=True))
    assert decrypt_json(cipher, stored.vars_enc, skill_catalog.PRESET_AAD) == {
        "DB_HOST": "db.example.com"
    }


def mcp(config: object) -> dict[str, object]:
    return {"install_type": "mcp", "mcp_config": config}


# 每一项都是「其余都合规、只有这一处矛盾」的表单。
CONTRADICTIONS = [
    pytest.param({"env_groups": ["oss", "oss"]}, "固定环境组不能重复", id="same-group-twice"),
    pytest.param({"doris_enabled_groups": ["db_other"]}, "Doris 环境组不在可选", id="doris-group"),
    pytest.param(
        {"data_sources": {"mysql": "MySQL", "oracle": "Oracle"}},
        "数据源仅支持",
        id="unknown-data-source",
    ),
    pytest.param({"default_data_source": "doris"}, "默认数据源不在选项中", id="default-source"),
    pytest.param({"data_sources": None}, "默认数据源不在选项中", id="default-without-sources"),
    pytest.param({"install_type": "mcp"}, "MCP 技能需要配置", id="mcp-without-config"),
    pytest.param(
        mcp({"command": "demo", "args": ["x" * 65536]}), "MCP 配置过大", id="mcp-too-large"
    ),
    pytest.param(mcp({"type": "stdio"}), "缺少 command", id="mcp-without-command"),
    pytest.param(mcp({"command": "demo", "args": "--all"}), "args 必须是", id="mcp-args-text"),
    pytest.param(mcp({"command": "demo", "args": ["-n", 1]}), "args 必须是", id="mcp-args-number"),
    pytest.param(mcp({"type": "http", "url": "http://mcp.example.com"}), "HTTPS", id="mcp-http"),
    pytest.param(
        mcp({"type": "http", "url": "https://demo:pw@mcp.example.com"}), "HTTPS", id="mcp-userinfo"
    ),
    pytest.param(mcp({"type": "sse", "url": "https:///mcp"}), "HTTPS", id="mcp-without-host"),
    pytest.param(mcp({"type": "ws", "url": "https://mcp.example.com"}), "类型无效", id="mcp-type"),
    pytest.param(mcp({"command": "demo", "env": ["A"]}), "env 必须是", id="mcp-env-list"),
    pytest.param(mcp({"command": "demo", "env": {"A": 1}}), "env 必须是", id="mcp-env-number"),
]


@pytest.mark.parametrize(("change", "reason"), CONTRADICTIONS)
async def test_contradictory_skill_form_is_refused_with_the_reason(
    client, db_session, change, reason
):
    source = await add_source(db_session)
    await login_as(client, db_session, role="ai_committee")
    body = {
        "name": "report",
        "source_id": str(source.id),
        "env_groups": ["oss"],
        "selectable_env_groups": {"db_orders": "订单库"},
        "doris_enabled_groups": ["db_orders"],
        "data_sources": {"mysql": "MySQL"},
        "default_data_source": "mysql",
    }
    refused = await client.post("/api/admin/skills", json=body | change)
    assert refused.status_code == 422, refused.text
    assert reason in refused.text
    assert await db_session.scalar(select(Skill)) is None
    # 去掉那处矛盾就能存，说明拒绝的正是它。
    assert (await client.post("/api/admin/skills", json=body)).status_code == 200


async def test_well_formed_mcp_configs_are_accepted(client, db_session):
    source = await add_source(db_session)
    await login_as(client, db_session, role="ai_committee")
    for name, config in {
        "local": {"command": "demo", "args": ["-n", "1"], "env": {"LEVEL": "1"}},
        "remote": REMOTE,
        "stream": REMOTE | {"type": "sse"},
    }.items():
        body = {"name": name, "source_id": str(source.id), **mcp(config)}
        saved = await client.post("/api/admin/skills", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["has_mcp_config"] is True


async def test_git_skill_needs_a_repository_from_the_source_or_its_own(client, db_session):
    source = await add_source(db_session, git_url=None)
    await login_as(client, db_session, role="ai_committee")
    body = {"name": "report", "source_id": str(source.id)}
    refused = await client.post("/api/admin/skills", json=body)
    assert refused.status_code == 422 and "没有 Git 来源" in refused.json()["message"]
    assert await db_session.scalar(select(Skill)) is None
    saved = await client.post("/api/admin/skills", json=body | {"external_repo_url": REPO})
    assert saved.status_code == 200, saved.text


async def test_switching_a_skill_to_sso_names_what_must_be_undone_first(app, client, db_session):
    _, cipher, admin, source = await setup(app, client, db_session)
    skill = await add_skill(
        db_session,
        source,
        name="lookup",
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=cipher.encrypt(json.dumps(REMOTE), MCP_AAD),
    )
    pool = SkillMcpPool(skill_id=skill.id, set_by=admin.id)
    system = BusinessSystem(key="lookup", name="Lookup", companion_skill_id=skill.id)
    db_session.add_all([pool, system])
    await db_session.commit()

    async def refused(status: int, reason: str) -> None:
        response = await save(client, skill, mcp_sso=SSO)
        assert response.status_code == status, response.text
        assert reason in response.json()["message"]
        await db_session.refresh(skill)
        assert skill.mcp_sso is None and skill.mcp_config_enc and skill.revision == 1

    # 一项一项解除，每次提示的都是当下挡着的那一项。
    await refused(409, "请先关闭 MCP 账号池")
    await db_session.delete(pool)
    await db_session.commit()
    await refused(409, "业务系统的配套技能")
    system.companion_skill_id = None
    await db_session.commit()
    providers = app.state.settings.business_token_providers
    app.state.settings.business_token_providers = {}
    await refused(422, "未配置 sso 令牌签发方")
    app.state.settings.business_token_providers = providers
    saved = await save(client, skill, mcp_sso=SSO)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["mcp_sso"] == SSO


async def make_global(session, skill: Skill, actor) -> None:
    session.add(GlobalSkill(skill_id=skill.id, set_by=actor.id))
    await session.commit()


async def test_global_skill_cannot_be_saved_into_a_form_new_employees_cannot_install(
    client, db_session
):
    skill = await add_skill(db_session, await add_source(db_session))
    actor = await login_as(client, db_session, role="ai_committee")
    await make_global(db_session, skill, actor)
    required = {"API_KEY": {"label": "个人密钥", "required": True}}
    per_employee_login = {"install_type": "mcp", "mcp_config": REMOTE, "mcp_oauth": True}
    for change, reason in (
        ({"security_level": "internal"}, "内部技能需要按员工审批"),
        ({"user_env_vars": required}, "按员工填写安装参数"),
        (per_employee_login, "请先打开账号池"),
    ):
        refused = await save(client, skill, **change)
        assert refused.status_code == 409, refused.text
        message = refused.json()["message"]
        assert reason in message and "请先取消全局再修改" in message
    await db_session.refresh(skill)
    assert (skill.security_level, skill.user_env_vars, skill.revision) == ("public", {}, 1)
    assert (skill.install_type, skill.mcp_oauth) == ("git", False)

    # 不影响自动安装的改动照常存；停用是紧急止损，任何时候都放行。
    saved = await save(client, skill, description="新的说明")
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["is_global"] is True
    await db_session.refresh(skill)
    stopped = await save(client, skill, enabled=False)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["data"]["enabled"] is False


async def test_pooled_global_mcp_skill_stays_editable(client, db_session, app):
    """逐员工授权的 MCP 技能不能设为全局；开着账号池的可以，改说明时也不能被误拦。"""
    skill = await add_skill(
        db_session,
        await add_source(db_session),
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=app.state.cipher.encrypt(json.dumps(REMOTE), MCP_AAD),
    )
    actor = await login_as(client, db_session, role="ai_committee")
    db_session.add(SkillMcpPool(skill_id=skill.id, set_by=actor.id))
    await make_global(db_session, skill, actor)
    saved = await save(client, skill, description="新的说明")
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["description"] == "新的说明"


def entry(name: str) -> dict[str, object]:
    return {"name": name, "description": "Query", "version": "1.0"}


def fetched_after(monkeypatch, change) -> None:
    """拉仓库在线程里跑；拉完之前先执行 `change`，相当于这几分钟里别人改了数据。"""
    loop = asyncio.get_running_loop()

    def fetch(*_args):
        asyncio.run_coroutine_threadsafe(change(), loop).result(timeout=20)
        return [entry("fetched")]

    monkeypatch.setattr(skill_catalog, "fetch_catalog", fetch)


async def sync(client, source: SkillSource):
    return await client.post(
        f"/api/admin/skill-sources/{source.id}/sync", headers={"If-Match": str(source.version)}
    )


async def nothing_imported(session) -> bool:
    imported = await session.scalar(select(Skill).where(Skill.name == "fetched"))
    log = await session.scalar(select(AuditLog).where(AuditLog.action == "skill.catalog_sync"))
    return imported is None and log is None


@pytest.mark.parametrize(
    ("field", "value"), [("status", "disabled"), ("role", "member"), ("role", "team_lead")]
)
async def test_sync_is_dropped_when_the_operator_loses_access_meanwhile(
    client, db_session, monkeypatch, field, value
):
    source = await add_source(db_session)
    actor = await login_as(client, db_session, role="ai_committee")

    async def change():
        setattr(actor, field, value)
        await db_session.commit()

    fetched_after(monkeypatch, change)
    response = await sync(client, source)
    assert response.status_code == 403, response.text
    assert await nothing_imported(db_session)


@pytest.mark.parametrize(
    ("field", "value"),
    [("git_url", "https://git.example.com/group/other.git"), ("git_username", "demo-user")],
)
async def test_sync_is_dropped_when_the_source_was_edited_meanwhile(
    client, db_session, monkeypatch, field, value
):
    source = await add_source(db_session)
    await login_as(client, db_session, role="ai_committee")

    async def change():
        setattr(source, field, value)
        await db_session.commit()

    fetched_after(monkeypatch, change)
    response = await sync(client, source)
    assert response.status_code == 409, response.text
    assert await nothing_imported(db_session)


async def test_sync_waits_for_an_edit_in_progress_and_then_gives_up(
    client, db_session, db_engine, monkeypatch
):
    """拉完时有人正在保存来源：等他存完再核对，不能抢在前面用旧地址导入。"""
    source = await add_source(db_session)
    await login_as(client, db_session, role="ai_committee")
    async with make_session_factory(db_engine)() as editor:

        async def change():
            row = await editor.get(SkillSource, source.id)
            row.git_url = "https://git.example.com/group/other.git"
            await editor.flush()

        fetched_after(monkeypatch, change)
        request = asyncio.create_task(sync(client, source))
        try:
            async with asyncio.timeout(20):
                async with db_engine.connect() as raw:
                    watcher = await raw.execution_options(isolation_level="AUTOCOMMIT")
                    pid = None
                    while pid is None:
                        assert not request.done(), "没等正在保存的人就同步完了"
                        pid = await watcher.scalar(
                            text(
                                "SELECT pid FROM pg_stat_activity"
                                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                            )
                        )
                await editor.commit()
                response = await request
        finally:
            request.cancel()
    assert response.status_code == 409, response.text
    assert await nothing_imported(db_session)


async def test_sync_name_conflict_is_explained_and_imports_nothing(client, db_session, monkeypatch):
    source = await add_source(db_session)
    other = await add_source(db_session, key="other", git_url="https://git.example.com/b.git")
    taken = await add_skill(db_session, other, description="原来的说明")
    await login_as(client, db_session, role="ai_committee")
    monkeypatch.setattr(
        skill_catalog, "fetch_catalog", lambda *_args: [entry("fetched"), entry("report")]
    )
    response = await sync(client, source)
    assert response.status_code == 409, response.text
    assert "技能名称属于其他来源" in response.json()["message"]
    assert await nothing_imported(db_session)
    await db_session.refresh(taken)
    assert (taken.source_id, taken.description) == (other.id, "原来的说明")


@pytest.mark.parametrize(
    ("source", "url"),
    [
        pytest.param("tools", "https://git.example.com/group/other.git", id="another-repository"),
        pytest.param("missing", REPO, id="unregistered-source"),
    ],
)
async def test_command_line_sync_only_accepts_the_registered_repository(
    api_settings, db_session, monkeypatch, capsys, source, url
):
    """命令行直接给仓库地址：和登记的来源对不上就不导入，也不替人登记。"""
    await add_source(db_session)
    monkeypatch.setattr(catalog_sync, "fetch_catalog", lambda *_args: [entry("fetched")])
    assert await cli._skills_sync(url, source) == 1
    assert "请先在管理台登记来源" in capsys.readouterr().err
    assert await nothing_imported(db_session)

    assert await cli._skills_sync(REPO, "tools") == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["created"] == 1
