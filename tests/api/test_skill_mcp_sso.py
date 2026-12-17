"""SSO MCP installs are independent from business system grants."""

import json

import pytest
from sqlalchemy import select

from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.auth.system_access import MCP_MOUNTS_ENV, build_system_access, granted_systems
from coreman.core.auth.token_providers import HTTPTokenProvider, IssuedToken
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    PlatformApp,
    Skill,
    SkillSource,
    User,
)
from coreman.core.knowledge.catalog_sync import sync_catalog
from coreman.core.prompting.system_prompt import Speaker
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute
from tests.integration.worker_helpers import seed_bot

SSO = {"url": "https://mcp.example.test/mcp", "audience": "mcp"}


async def setup(app, client, session):
    bot, _, cipher = await seed_bot(session)
    admin = await login_as(client, session, role="platform_admin", login_name="alice")
    app.state.settings.business_token_providers = {
        "sso": HTTPTokenProviderConfig(
            token_url="https://sso.example.test/token", client_id="test", client_secret="test"
        )
    }
    source = SkillSource(key="tools", label="Tools", git_url="https://example.test/skills.git")
    session.add(source)
    await session.commit()
    return bot, cipher, admin, source


async def access(session, cipher, bot, user, providers, supported=True):
    return await build_system_access(
        session,
        cipher,
        bot=bot,
        speaker=Speaker(user.login_name, user.id, user.login_name, user.display_name),
        issuer="coreman",
        external_key=None,
        providers=providers,
        mcp_supported=supported,
    )


@pytest.mark.parametrize("legacy", [False, True])
async def test_install_per_speaker_and_uninstall(
    app, client, db_session, db_engine, monkeypatch, legacy
):
    bot, cipher, admin, source = await setup(app, client, db_session)
    config = SSO
    body = dict(
        name="lookup-mcp",
        source_id=str(source.id),
        enabled=True,
        install_type="mcp",
        mcp_sso=config | {"git_guide": True} if legacy else config,
    )
    r = await client.post("/api/admin/skills", json=body)
    assert r.status_code == 200, r.text
    skill = r.json()["data"]
    assert skill["mcp_sso"] == config and not skill["mcp_oauth"]
    calls, issued = [], []

    async def agent(relay, cipher, operation, payload):
        calls.append(payload)

    async def issue(self, request):
        issued.append((request.subject, request.audience))
        return IssuedToken("test-" + request.subject, 60, 123456789, "bearer", None)

    monkeypatch.setattr(skill_install, "call_agent", agent)
    monkeypatch.setattr(HTTPTokenProvider, "issue", issue)
    creator = await db_session.get(User, bot.created_by)
    await login_existing(client, db_session, creator)
    path = f"/api/admin/bots/{bot.id}/skills/{skill['id']}"
    r = await client.post(path + "/install", json={})
    assert r.status_code == 200, r.text
    task = await execute(db_session, db_engine, r.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    assert not calls
    assert not await granted_systems(db_session, bot.id)
    providers = app.state.settings.business_token_providers
    for user in [creator, admin]:
        result = await access(db_session, cipher, bot, user, providers)
        assert json.loads(result.env[MCP_MOUNTS_ENV]) == [{"key": "lookup_mcp", "url": SSO["url"]}]
        assert result.env["BOT_TOKEN_LOOKUP_MCP"] == "test-" + user.login_name
        assert "system_lookup_mcp" in result.prompt
        assert result.issued[0].provider == "sso"
    failed = await access(db_session, cipher, bot, creator, {})
    assert json.loads(failed.env[MCP_MOUNTS_ENV]) == [{"key": "lookup_mcp", "url": ""}]
    assert not failed.issued and "BOT_TOKEN_LOOKUP_MCP" not in failed.env
    old = await access(db_session, cipher, bot, creator, providers, False)
    assert not old.issued and MCP_MOUNTS_ENV not in old.env
    await sync_catalog(
        db_session,
        source_key=source.key,
        url=source.git_url,
        cipher=cipher,
        entries=[
            dict(
                name="lookup-mcp",
                description="from git",
                version="2",
                mcp_config={"type": "http", "url": "https://other.example.test/mcp"},
            )
        ],
    )
    stored = await db_session.scalar(select(Skill))
    assert stored.mcp_sso == config and not stored.mcp_oauth and not stored.mcp_config_enc
    assert stored.version is None
    stored.mcp_sso = config | {"url": "https://changed.example.test/mcp"}
    await db_session.flush()
    assert not (await access(db_session, cipher, bot, creator, providers)).issued
    stored.mcp_sso = config
    await db_session.commit()
    r = await client.get(f"/api/admin/bots/{bot.id}/skills")
    installed = r.json()["data"]["items"][0]
    assert installed["mcp_sso"] and not installed["installed_by_system"]
    r = await client.delete(path, headers={"If-Match": str(installed["revision"])})
    assert r.status_code == 200
    assert not (await access(db_session, cipher, bot, creator, providers)).issued
    assert issued == [("creator", "mcp"), ("alice", "mcp")]


async def test_sso_config_validation_and_old_clients(app, client, db_session):
    _, _, _, source = await setup(app, client, db_session)
    body = dict(name="lookup", source_id=str(source.id), install_type="mcp", mcp_sso=SSO)
    for bad in (
        {"mcp_sso": SSO | {"url": "http://example.test"}},
        {"mcp_sso": SSO | {"url": "https://example.test/?token=a"}},
        {"mcp_sso": SSO | {"audience": "coreman"}},
        {"mcp_sso": SSO | {"headers": {}}},
        {"mcp_config": {"type": "stdio", "command": "demo"}},
        {"mcp_oauth": True},
        {"install_type": "git"},
    ):
        assert (await client.post("/api/admin/skills", json=body | bad)).status_code == 422
    r = await client.post("/api/admin/skills", json=body)
    row = r.json()["data"]
    body.pop("mcp_sso")
    r = await client.put(
        f"/api/admin/skills/{row['id']}",
        json=body | {"description": "new"},
        headers={"If-Match": str(row["revision"])},
    )
    assert r.json()["data"]["mcp_sso"] == SSO


@pytest.mark.parametrize("excluded", [None, "disabled", "other_assistant"])
async def test_detach_only_migrates_granted_bots(app, client, db_session, excluded):
    bot, cipher, admin, source = await setup(app, client, db_session)
    skill = Skill(name="lookup-mcp", source_id=source.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    system = BusinessSystem(
        key="lookup_mcp",
        name="Lookup MCP",
        token_delivery="mcp",
        token_provider="sso",
        mcp_url=SSO["url"],
        token_audience="mcp",
        companion_skill_id=skill.id,
        allowed_bot_ids=None,
    )
    db_session.add(system)
    bots = [bot]
    for i in range(24):
        bots.append(
            Bot(
                bot_key=f"bot{i}",
                name=f"bot{i}",
                platform=bot.platform,
                created_by=bot.created_by,
                relay_server_id=bot.relay_server_id,
                model=bot.model,
                working_dir=f"/tmp/bot{i}",
                credentials_enc=bot.credentials_enc,
            )
        )
    db_session.add_all(bots)
    await db_session.flush()
    for b in bots[:-1]:
        db_session.add(BotSystemGrant(bot_id=b.id, system_key=system.key))
    other = bots[-1]
    if excluded:
        if excluded == "disabled":
            other.enabled = False
        else:
            platform_app = PlatformApp(
                platform="feishu",
                name="Assistant",
                app_id="cli_example",
                secret_enc="x",
                capabilities=["assistant"],
            )
            db_session.add(platform_app)
            await db_session.flush()
            other.platform, other.platform_app_id = "feishu", platform_app.id
            other.kind, other.owner_id = "assistant", bot.created_by
        db_session.add(BotSystemGrant(bot_id=other.id, system_key=system.key, allow_write=True))
    for b in bots[1:]:
        db_session.add(
            BotSkill(
                bot_id=b.id,
                skill_id=skill.id,
                status="installed",
                installed_at=utcnow(),
                installed_by_system=system.key if b != other or excluded else None,
            )
        )
    await db_session.commit()
    path = f"/api/admin/systems/{system.key}/detach-mcp"
    body = {
        "bot_ids": [str(b.id) for b in bots[:-1]],
        "skill_revision": skill.revision,
        "description": "Standalone MCP",
    }
    headers = {"If-Match": str(system.version)}
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    assert (await client.post(path, json=body, headers=headers)).status_code == 403
    await login_existing(client, db_session, admin)
    changed = await client.post(path, json=body | {"bot_ids": body["bot_ids"][1:]}, headers=headers)
    assert changed.status_code == 409
    if excluded:
        extra = body | {"bot_ids": [*body["bot_ids"], str(other.id)]}
        assert (await client.post(path, json=extra, headers=headers)).status_code == 409
    stale = await client.post(path, json=body | {"skill_revision": 99}, headers=headers)
    assert stale.status_code == 409
    r = await client.post(path, json=body, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {
        "bot_ids": sorted(body["bot_ids"]),
        "migrated": 24,
        "missing_guides": [str(bot.id)],
    }
    assert (await client.post(path, json=body, headers=headers)).status_code == 409
    await db_session.refresh(system)
    await db_session.refresh(skill)
    assert system.enabled and not system.companion_skill_id
    assert (
        system.mcp_url == SSO["url"]
        and system.token_delivery == "mcp"
        and system.allowed_bot_ids == ([other.id] if excluded else [])
    )
    assert skill.install_type == "mcp" and skill.mcp_sso == SSO
    assert not await granted_systems(db_session, bot.id)
    remaining = list(await db_session.scalars(select(BotSystemGrant)))
    assert [(r.bot_id, r.allow_write) for r in remaining] == (
        [(other.id, True)] if excluded else []
    )
    from coreman.core.auth.system_access import managed_mcps

    assert await managed_mcps(db_session, bot.id) == [system]
    assert await managed_mcps(db_session, other.id) == ([system] if excluded else [])
    rows = list(
        await db_session.scalars(select(BotSkill).execution_options(populate_existing=True))
    )
    assert {r.bot_id for r in rows if r.installed_by_system} == ({other.id} if excluded else set())
    assert {r.bot_id for r in rows if r.mcp_sso} == {b.id for b in bots[:-1]}
    assert await db_session.scalar(select(AuditLog).where(AuditLog.action == "system.detach_mcp"))
    assert MCP_MOUNTS_ENV in (await access(db_session, cipher, bot, admin, {})).env
    if not excluded:
        assert MCP_MOUNTS_ENV not in (await access(db_session, cipher, other, admin, {})).env
    upgrade = await client.post(f"/api/admin/skills/{skill.id}/upgrade")
    assert upgrade.status_code == 200, upgrade.text
    skipped = upgrade.json()["data"]["skipped"]
    assert [item["bot_id"] for item in skipped] == [str(bots[-1].id)]


async def test_retire_git_guide_preserves_only_accepted_installations(app, client, db_session):
    bot, _, _, source = await setup(app, client, db_session)
    old = SSO | {"git_guide": True}
    skill = Skill(
        name="lookup",
        source_id=source.id,
        enabled=True,
        install_type="mcp",
        mcp_sso=old,
        version="1.0",
    )
    db_session.add(skill)
    await db_session.flush()
    ids = []
    for n in range(26):
        other = Bot(
            bot_key=f"reader{n}",
            name=f"Reader{n}",
            platform=bot.platform,
            created_by=bot.created_by,
            relay_server_id=bot.relay_server_id,
            model=bot.model,
            working_dir=f"/tmp/reader{n}",
            credentials_enc=bot.credentials_enc,
        )
        db_session.add(other)
        await db_session.flush()
        ids.append(other.id)
        snapshot = old if n < 24 else (None if n == 24 else old | {"audience": "other"})
        db_session.add(
            BotSkill(
                bot_id=other.id,
                skill_id=skill.id,
                status="installed",
                installed_at=utcnow(),
                mcp_sso=snapshot,
            )
        )
    await db_session.commit()
    path = f"/api/admin/skills/{skill.id}"
    body = dict(
        name=skill.name, source_id=str(source.id), install_type="mcp", enabled=True, mcp_sso=SSO
    )
    headers = {"If-Match": str(skill.revision)}
    result = await client.put(path, json=body, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["data"]["mcp_sso"] == SSO
    assert (await client.put(path, json=body, headers=headers)).status_code == 409
    rows = list(
        await db_session.scalars(select(BotSkill).execution_options(populate_existing=True))
    )
    assert {r.bot_id for r in rows if r.mcp_sso == SSO} == set(ids[:24])
    log = await db_session.scalar(select(AuditLog).where(AuditLog.action == "skill.update"))
    assert set(log.diff["retired_guide_bot_ids"][0]) == {str(i) for i in ids[:24]}
    assert all(r.status == "installed" for r in rows)
    assert next(r for r in rows if r.bot_id == ids[24]).mcp_sso is None
    assert next(r for r in rows if r.bot_id == ids[25]).mcp_sso["audience"] == "other"
    assert not await db_session.scalar(select(BotSystemGrant))
    from coreman.core.auth.system_access import installed_mcps

    assert len(await installed_mcps(db_session, ids[0], set())) == 1
    assert not await installed_mcps(db_session, ids[24], set())
    assert not await installed_mcps(db_session, ids[25], set())
