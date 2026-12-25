"""管理命令：以指定成员身份经管理 API 执行，权限、审计与管理后台一致。"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.routers import feishu_apps as feishu_routes
from coreman.cli import main
from coreman.core.bots.secrets import CREDENTIALS_AAD, ENV_AAD, decrypt_json, encrypt_json
from coreman.core.db.models import (
    AdminSession,
    AuditLog,
    Bot,
    BotAllowedUser,
    BotMember,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    Department,
    EnvPreset,
    InteractionState,
    Skill,
    SkillApproval,
    SkillSource,
    SystemBatchItem,
    Team,
    User,
    UserIdentity,
)
from coreman.core.feishu_apps import management, manifest
from coreman.core.knowledge import installation as installs
from coreman.core.systems_catalog import batch
from tests.api.test_feishu_app_management import CIPHER, Feishu
from tests.integration.worker_helpers import seed_bot


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """在另一个线程里跑 `python -m coreman.cli …`（它自己 asyncio.run），返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def add_user(session: AsyncSession, login: str, role: str = "member", **kw: object) -> User:
    user = User(
        login_name=login,
        display_name=kw.pop("display_name", login),
        email=f"{login}@example.test",
        role=role,
        source="sync",
        **kw,
    )
    session.add(user)
    await session.commit()
    return user


async def test_requires_an_active_actor_and_revokes_its_session(cli, db_session):
    code, _, err = await cli("teams", "list")
    assert code == 1 and "--as" in err
    await add_user(db_session, "gone", status="disabled")
    code, _, err = await cli("teams", "list", "--as", "gone")
    assert code == 1 and "不存在或已停用" in err
    await add_user(db_session, "ops", "platform_admin")
    code, out, err = await cli("teams", "list", "--as", "ops")
    assert code == 0, err
    # stdout 只有结果，服务日志不混进来
    assert '"event"' not in out
    sessions = list(await db_session.scalars(select(AdminSession)))
    assert [s.auth_method for s in sessions] == ["cli"]
    assert sessions[0].revoked_at is not None


async def test_bot_commands_keep_permissions_audit_and_masked_secrets(cli, db_session):
    bot, _, cipher = await seed_bot(db_session, env={"API_TOKEN": "keep-me-secret"})
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "alice", display_name="爱丽丝")
    await add_user(db_session, "bob")

    code, out, _ = await cli("bots", "list", "--as", "ops")
    assert code == 0 and "sales_bot" in out and "启用" in out
    # 普通成员不能停用别人的 AI 员工：和管理后台同一条权限判定
    code, _, err = await cli("bots", "disable", "sales_bot", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, _ = await cli("bots", "disable", "销售", "--as", "ops")
    assert code == 0 and "已停用" in out
    code, out, _ = await cli("bots", "disable", "sales_bot", "--as", "ops")
    assert code == 0 and "已经是停用状态" in out

    # 改配置只有创建者和协作者能做（平台管理员也不行），命令行沿用同一规则
    code, _, err = await cli("bots", "set", "sales_bot", "--name", "x", "--as", "ops")
    assert code == 1 and "没有权限" in err
    code, _, err = await cli(
        "bots", "set", "sales_bot", "--name", "销售助手", "--verbosity", "2", "--as", "creator"
    )
    assert code == 0, err
    code, _, err = await cli("bots", "env-set", "sales_bot", "NEW_KEY=a=b", "--as", "creator")
    assert code == 0, err
    await db_session.refresh(bot)
    assert (bot.name, bot.verbosity_level, bot.enabled) == ("销售助手", 2, False)
    # 自动切换的范围：默认开，可以改成只换席位或关。
    code, out, _ = await cli("bots", "show", "sales_bot", "--as", "creator")
    assert code == 0 and "自动切换" in out and "只换席位" not in out
    code, _, err = await cli(
        "bots", "set", "sales_bot", "--auto-switch", "seat_only", "--as", "creator"
    )
    assert code == 0, err
    await db_session.refresh(bot)
    assert bot.auto_switch == "seat_only"
    code, out, _ = await cli("bots", "show", "sales_bot", "--as", "creator")
    assert "只换席位" in out
    code, _, err = await cli(
        "bots", "set", "sales_bot", "--auto-switch", "same_model", "--as", "creator"
    )
    assert code == 0, err
    code, out, _ = await cli("bots", "show", "sales_bot", "--as", "creator")
    assert "只换同模型" in out
    # 未改动的变量靠脱敏值回传保留原值
    assert decrypt_json(cipher, bot.env_vars_enc, ENV_AAD) == {
        "API_TOKEN": "keep-me-secret",
        "NEW_KEY": "a=b",
    }
    code, out, _ = await cli("bots", "env", "sales_bot", "--as", "creator")
    assert "NEW_KEY" in out and "keep-me-secret" not in out
    code, _, _ = await cli("bots", "env-unset", "sales_bot", "API_TOKEN", "--as", "creator")
    await db_session.refresh(bot)
    assert code == 0 and decrypt_json(cipher, bot.env_vars_enc, ENV_AAD) == {"NEW_KEY": "a=b"}

    assert (await cli("bots", "member-add", "sales_bot", "爱丽丝", "--as", "ops"))[0] == 0
    assert [m.user_id for m in await db_session.scalars(select(BotMember))] == [
        (await db_session.scalar(select(User.id).where(User.login_name == "alice")))
    ]
    assert (await cli("bots", "allowed-add", "sales_bot", "alice", "bob", "--as", "creator"))[
        0
    ] == 0
    assert len(list(await db_session.scalars(select(BotAllowedUser)))) == 2
    code, _, err = await cli(
        "bots", "allowed-remove", "sales_bot", "alice", "bob", "--as", "creator"
    )
    assert code == 1 and "allowed-clear" in err
    assert (await cli("bots", "allowed-remove", "sales_bot", "bob", "--as", "creator"))[0] == 0
    assert len(list(await db_session.scalars(select(BotAllowedUser)))) == 1

    code, _, err = await cli("bots", "delete", "sales_bot", "--as", "ops")
    assert code == 1 and "--yes" in err
    assert await db_session.get(Bot, bot.id) is not None

    actions = {
        (a.action, a.actor_login)
        for a in await db_session.scalars(select(AuditLog).where(AuditLog.target_type == "bot"))
    }
    assert {("bot.toggle", "ops"), ("bot.update", "creator"), ("bot.member_add", "ops")} <= actions


async def test_internal_skill_install_goes_through_approval(cli, db_session):
    bot, _, cipher = await seed_bot(db_session)
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source)
    await db_session.flush()
    db_session.add_all(
        [
            Skill(
                name="query",
                source_id=source.id,
                enabled=True,
                security_level="internal",
                selectable_env_groups={"erp": "ERP", "crm": "CRM"},
            ),
            EnvPreset(
                group_key="erp",
                label="ERP",
                vars_enc=cipher.encrypt('{"DB_PASSWORD":"synthetic"}', installs.PRESET_AAD),
            ),
        ]
    )
    await db_session.commit()
    await add_user(db_session, "reviewer", "ai_committee")

    code, out, err = await cli(
        "bots", "skill-install", "sales_bot", "query", "--env-group", "erp", "--as", "creator"
    )
    assert code == 0 and "已提交审批" in out, err
    approval = await db_session.scalar(select(SkillApproval))
    # 申请人不是审批角色：看不到审批列表
    code, _, err = await cli("approvals", "list", "--as", "creator")
    assert code == 1
    code, out, _ = await cli("approvals", "list", "--as", "reviewer")
    assert str(approval.id)[:8] in out and "销售" in out and "创建者" in out
    code, out, err = await cli("approvals", "approve", str(approval.id)[:8], "--as", "reviewer")
    assert code == 0 and "已批准" in out, err
    await db_session.refresh(approval)
    assert approval.status == "approved" and approval.approved_databases == ["erp"]
    code, _, err = await cli("approvals", "reject", str(approval.id), "--as", "reviewer")
    assert code == 1 and "approved" in err
    row = await db_session.get(BotSkill, (bot.id, approval.skill_id))
    assert row is not None and row.status != "uninstalled"


async def test_create_delegated_mcp_skill(cli, db_session, monkeypatch):
    from coreman.core.config import reset_settings_cache

    monkeypatch.setenv(
        "BUSINESS_TOKEN_PROVIDERS",
        json.dumps(
            {
                "sso": {
                    "token_url": "https://sso.example/token",
                    "client_id": "t",
                    "client_secret": "t",
                }
            }
        ),
    )
    reset_settings_cache()
    db_session.add(SkillSource(key="tools", label="Tools"))
    await add_user(db_session, "ops", "platform_admin")
    code, _, err = await cli(
        "skills",
        "create",
        "lookup",
        "--source",
        "tools",
        "--mcp-sso-url",
        "https://mcp.example/mcp",
        "--mcp-audience",
        "mcp",
        "--as",
        "ops",
    )
    assert code == 0, err
    skill = await db_session.scalar(select(Skill))
    assert skill.install_type == "mcp" and skill.mcp_sso["audience"] == "mcp"
    assert not skill.mcp_oauth and not skill.mcp_config_enc


async def test_skill_catalog_and_preset_keep_unchanged_secrets(cli, db_session):
    _, _, cipher = await seed_bot(db_session)
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="report", source_id=source.id, enabled=True, description="旧描述")
    db_session.add_all(
        [
            skill,
            EnvPreset(
                group_key="erp",
                label="ERP",
                vars_enc=cipher.encrypt('{"DB_PASSWORD":"synthetic"}', installs.PRESET_AAD),
            ),
        ]
    )
    await db_session.commit()
    await add_user(db_session, "ops", "ai_committee")

    assert (await cli("skills", "disable", "report", "--as", "ops"))[0] == 0
    code, _, err = await cli("skills", "set", "report", "--category", "数据", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(skill)
    assert (skill.enabled, skill.category, skill.description) == (False, "数据", "旧描述")
    code, out, _ = await cli("skills", "list", "--status", "disabled", "--as", "ops")
    assert "report" in out and "tools" in out

    code, _, err = await cli("skills", "preset-set", "erp", "--var", "DB_HOST=db", "--as", "ops")
    assert code == 0, err
    preset = await db_session.get(EnvPreset, "erp")
    await db_session.refresh(preset)
    values = decrypt_json(cipher, preset.vars_enc, installs.PRESET_AAD)
    assert values == {"DB_PASSWORD": "synthetic", "DB_HOST": "db"}


async def test_system_scope_and_grants(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")

    code, out, err = await cli("systems", "create", "crm", "--name", "CRM", "--as", "ops")
    assert code == 0 and "不开放" in out, err
    code, _, err = await cli("bots", "system-grant", "sales_bot", "crm", "--as", "creator")
    assert code == 1  # 尚未开放给这个员工
    assert (await cli("systems", "allow", "crm", "sales_bot", "--as", "ops"))[0] == 0
    code, out, err = await cli(
        "bots", "system-grant", "sales_bot", "crm", "--write", "--as", "creator"
    )
    assert code == 0 and "crm（可写）" in out, err
    grant = await db_session.scalar(select(BotSystemGrant))
    assert grant.allow_write and grant.bot_id == bot.id

    code, _, err = await cli("systems", "set", "crm", "--description", "客户", "--as", "ops")
    assert code == 0, err
    system = await db_session.get(BusinessSystem, "crm")
    await db_session.refresh(system)
    # 整份替换只改了给出的字段，白名单原样保留
    assert system.description == "客户" and system.allowed_bot_ids == [bot.id]
    # 不再开放 = 同时收回授权（服务端规则）
    assert (await cli("systems", "set", "crm", "--own-approval", "on", "--as", "ops"))[0] == 0
    _, out, _ = await cli("systems", "show", "crm", "--json", "--as", "ops")
    assert json.loads(out)["own_approval"] is True
    assert json.loads(out)["test_write_confirm"] is False
    assert (await cli("systems", "set", "crm", "--test-write-confirm", "on", "--as", "ops"))[0] == 0
    _, out, _ = await cli("systems", "show", "crm", "--json", "--as", "ops")
    assert json.loads(out)["test_write_confirm"] is True
    assert (await cli("systems", "disallow", "crm", "销售", "--as", "ops"))[0] == 0
    assert await db_session.scalar(select(BotSystemGrant)) is None
    code, _, err = await cli("systems", "allow-all", "crm", "--as", "ops")
    assert code == 1 and "--yes" in err


async def test_system_detach_mcp_requires_explicit_inventory(cli, db_session, monkeypatch):
    from coreman.admin_cli.client import AdminClient

    await add_user(db_session, "ops", "platform_admin")
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    calls = []

    async def request(self, method, path, *, body, version):
        calls.append((method, path, body, version))
        return {"migrated": 2, "bot_ids": ids, "missing_guides": []}

    monkeypatch.setattr(AdminClient, "request", request)
    args = (
        "systems",
        "detach-mcp",
        "crm",
        "--bot-id",
        ids[0],
        "--bot-id",
        ids[1],
        "--if-match",
        "3",
        "--skill-revision",
        "4",
        "--description",
        "查询",
        "--as",
        "ops",
    )
    code, _, err = await cli(*args)
    assert code == 1 and "--yes" in err and not calls
    code, out, err = await cli(*args, "--yes", "--json")
    assert code == 0, err
    assert json.loads(out)["bot_ids"] == ids
    body = {"bot_ids": ids, "skill_revision": 4, "description": "查询"}
    assert calls == [("POST", "/api/admin/systems/crm/detach-mcp", body, 3)]


async def test_system_browser_secret_settings(cli, db_session, tmp_path):
    await add_user(db_session, "ops", "platform_admin")
    key_file = tmp_path / "redeem.key"
    key_file.write_text("redeem-key-0123456789abcdef\n", encoding="utf-8")
    code, _, err = await cli(
        "systems", "create", "bridge", "--name", "Bridge", "--delivery", "mcp",
        "--mcp-url", "https://bridge.example.com/mcp",
        "--secrets-url", "http://browser-bridge.demo.svc",
        "--secrets-key", str(key_file), "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    system = await db_session.get(BusinessSystem, "bridge")
    assert system.browser_secrets_url == "http://browser-bridge.demo.svc"
    assert system.browser_secrets_key_enc and "redeem-key" not in system.browser_secrets_key_enc
    code, out, err = await cli("systems", "show", "bridge", "--as", "ops")
    assert code == 0 and "已设置" in out and "redeem-key" not in out, err
    # 改别的字段不动密钥；空文件清除。
    code, _, err = await cli("systems", "set", "bridge", "--description", "x", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(system)
    assert system.browser_secrets_key_enc
    key_file.write_text("", encoding="utf-8")
    code, _, err = await cli(
        "systems", "set", "bridge", "--secrets-key", str(key_file), "--as", "ops"
    )
    assert code == 0, err
    await db_session.refresh(system)
    assert system.browser_secrets_key_enc is None


async def test_system_batches_list_and_stop(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    code, out, err = await cli("systems", "batches", "--as", "ops")
    assert code == 0 and "没有批量写操作" in out and "共 0 批" in out, err

    creator = await db_session.scalar(select(User).where(User.login_name == "creator"))
    # 直接落一批「执行中」的数据：已确认、已排过第一段，五项里做完三项。
    state = InteractionState(
        bot_id=bot.id,
        kind=batch.KIND,
        scope_key="cli-batch",
        status="submitted",
        state={
            "user_id": str(creator.id),
            "system": "stock",
            "system_name": "Stock",
            "operation_id": "createDraft",
            "summary": "新建草稿",
            "risk": "write",
            "count": 5,
            "chunk": 0,
        },
    )
    db_session.add(state)
    await db_session.flush()
    for seq, status in enumerate(["ok", "ok", "http_error", "pending", "pending"]):
        db_session.add(
            SystemBatchItem(
                batch_id=state.id,
                seq=seq,
                request_enc="x",
                idempotency_key=f"k{seq}",
                status=status,
            )
        )
    await db_session.commit()
    short = str(state.id)[:8]

    # 和这一批、这个员工都无关的成员看不到：和管理后台同一条权限判定
    code, out, err = await cli("systems", "batches", "--as", "bob")
    assert code == 0 and short not in out, err
    code, out, err = await cli("systems", "batches", "--as", "ops")
    assert code == 0, err
    for expected in (
        short,
        "销售",
        "创建者",
        "Stock · 新建草稿",
        "执行中",
        "3 / 5",
        "成功 2、失败 1",
    ):
        assert expected in out, expected
    assert "结果未知" not in out and "未执行" not in out
    code, out, _ = await cli("systems", "batches", "--json", "--as", "ops")
    assert code == 0 and json.loads(out)[0]["id"] == str(state.id)

    code, _, err = await cli("systems", "batch-stop", "ffffffff", "--yes", "--as", "ops")
    assert code == 1 and "找不到批量写操作" in err
    code, _, err = await cli("systems", "batch-stop", short, "--as", "ops")
    assert code == 1 and "--yes" in err and "2 项未执行" in err
    await db_session.refresh(state)
    assert batch.STOP not in state.state

    code, out, err = await cli("systems", "batch-stop", short, "--yes", "--as", "ops")
    assert code == 0 and "已请求停止" in out, err
    await db_session.refresh(state)
    assert state.state[batch.STOP] is True
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "system_batch.stop"))
    assert audit is not None and audit.target_id == str(state.id)
    code, out, _ = await cli("systems", "batches", "--as", "ops")
    assert code == 0 and "正在停止" in out
    # 已经在停止的批次不能再停一次（服务端规则）
    code, _, err = await cli("systems", "batch-stop", str(state.id), "--yes", "--as", "ops")
    assert code == 1 and "已经在停止" in err


async def test_teams_and_users(cli, db_session):
    await add_user(db_session, "ops", "ai_committee")
    target = await add_user(db_session, "dave")

    code, _, err = await cli("teams", "create", "sales", "--name", "销售部", "--as", "ops")
    assert code == 0, err
    code, _, err = await cli("teams", "rule-add", "销售部", "/公司/销售", "--as", "ops")
    assert code == 0, err
    assert (await cli("teams", "rule-add", "sales", "/公司/销售", "--as", "ops"))[0] == 1
    code, _, err = await cli("teams", "set", "sales", "--default", "on", "--as", "ops")
    assert code == 0, err
    code, _, err = await cli("teams", "set", "sales", "--name-en", "Sales", "--as", "ops")
    assert code == 0, err
    team = await db_session.scalar(select(Team).where(Team.slug == "sales"))
    # 只改英文名时不会把默认团队标记清掉
    assert (team.name_zh, team.name_en, team.is_default) == ("销售部", "Sales", True)

    code, _, err = await cli("users", "set", "dave", "--team", "sales", "--as", "ops")
    assert code == 0, err
    code, _, err = await cli("users", "set", "dave", "--github-login", "dave-gh", "--as", "ops")
    assert code == 0, err
    code, out, _ = await cli("users", "show", "dave", "--as", "ops")
    assert "dave-gh" in out
    code, out, _ = await cli("teams", "members", "sales", "--as", "ops")
    assert "dave" in out
    assert (await cli("users", "disable", "dave@example.test", "--as", "ops"))[0] == 0
    await db_session.refresh(target)
    assert (target.team_id, target.status) == (team.id, "disabled")
    assert "team_id" in target.manual_fields

    code, _, err = await cli("teams", "delete", "sales", "--yes", "--as", "ops")
    assert code == 1 and "仍有用户" in err
    assert (await cli("teams", "rule-remove", "sales", "/公司/销售", "--as", "ops"))[0] == 0


async def test_raw_api_reaches_other_admin_endpoints(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    code, out, err = await cli(
        "api", "post", "/api/admin/teams", "--data", '{"slug":"x1","name_zh":"X"}', "--as", "ops"
    )
    assert code == 0 and '"slug": "x1"' in out, err
    code, out, _ = await cli("api", "get", "/api/admin/teams", "--as", "ops")
    assert '"x1"' in out
    code, _, err = await cli(
        "api", "put", f"/api/admin/teams/{uuid.uuid4()}", "--data", "{", "--as", "ops"
    )
    assert code == 1 and "JSON" in err


async def test_feishu_visibility_commands(cli, db_session, monkeypatch):
    feishu = Feishu()
    monkeypatch.setattr(feishu_routes, "client_for", feishu.client)
    app = feishu.routes[("GET", management.V6_APP)][1]["data"]["app"]
    app["scopes"] += [{"scope": s, "token_types": ["tenant"]} for s in manifest.VISIBILITY_SCOPES]
    feishu.routes[("GET", management.VISIBILITY_GET)] = (
        200,
        {"code": 0, "data": {"is_visible_to_all": 1, "has_more_users": 0}},
    )
    ops = await add_user(db_session, "ops", "platform_admin")
    alice = await add_user(db_session, "alice", display_name="爱丽丝")
    db_session.add_all(
        [
            UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="fs_alice"),
            Department(platform="feishu", platform_dept_id="D7", name="销售部", path="/D7"),
            Bot(
                bot_key="fs_bot",
                platform="feishu",
                name="飞书助手",
                created_by=ops.id,
                model="m",
                working_dir="/w",
                credentials_enc=encrypt_json(
                    CIPHER, {"app_id": "cli_bound", "app_secret": "s"}, CREDENTIALS_AAD
                ),
            ),
        ]
    )
    await db_session.commit()

    code, out, err = await cli("bots", "visibility", "fs_bot", "--as", "ops")
    assert code == 0 and "全员可用" in out, err
    # 全员可用时直接加名单等于收窄，必须显式 --restrict。
    code, _, err = await cli("bots", "visibility-add", "fs_bot", "alice", "--as", "ops")
    assert code == 1 and "--restrict" in err
    code, _, err = await cli("bots", "visibility-add", "fs_bot", "--as", "ops")
    assert code == 1 and "至少" in err
    feishu.calls.clear()
    code, out, err = await cli(
        "bots", "visibility-add", "fs_bot", "alice", "--dept", "销售部", "--restrict", "--as", "ops"
    )
    assert code == 0 and "立即生效" in out, err
    patch = [c for c in feishu.calls if c.method == "PATCH"]
    assert json.loads(patch[0].content) == {
        "is_visible_to_all": False,
        "add_visible_list": {"user_ids": ["fs_alice"], "department_ids": ["D7"]},
    }

    feishu.routes[("GET", management.VISIBILITY_GET)] = (
        200,
        {
            "code": 0,
            "data": {
                "is_visible_to_all": 0,
                "users": [{"user_id": "fs_alice"}],
                "has_more_users": 0,
            },
        },
    )
    code, out, _ = await cli("bots", "visibility", "fs_bot", "--as", "ops")
    assert "爱丽丝（alice）" in out and "本机器人的飞书应用" in out
    feishu.calls.clear()
    code, _, err = await cli("bots", "visibility-remove", "fs_bot", "alice", "--as", "ops")
    assert code == 0, err
    patch = [c for c in feishu.calls if c.method == "PATCH"]
    assert json.loads(patch[0].content) == {"del_visible_list": {"user_ids": ["fs_alice"]}}
    assert (await cli("bots", "visibility-all", "fs_bot", "--as", "ops"))[0] == 1
    assert (await cli("bots", "visibility-all", "fs_bot", "--yes", "--as", "ops"))[0] == 0


async def test_skill_global_toggle_and_bot_skill_origin(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source)
    await db_session.flush()
    db_session.add(Skill(name="share", source_id=source.id, enabled=True))
    await db_session.commit()
    await add_user(db_session, "ops", "ai_committee")

    code, out, err = await cli("skills", "global", "share", "on", "--as", "ops")
    assert code == 0 and "已设为全局技能：已排队 1 个" in out, err
    code, out, _ = await cli("skills", "list", "--as", "ops")
    assert "share" in out and "是" in out
    code, out, err = await cli("bots", "skills", "sales_bot", "--as", "creator")
    assert code == 0 and "全局" in out, err
    code, _, err = await cli("skills", "global", "share", "on", "--keep", "--as", "ops")
    assert code == 1 and "--keep" in err
    code, out, err = await cli("skills", "global", "share", "off", "--as", "ops")
    assert code == 0 and "卸载了 1 个" in out, err
    row = await db_session.scalar(select(BotSkill).where(BotSkill.bot_id == bot.id))
    await db_session.refresh(row)
    assert row.status == "uninstalled"
