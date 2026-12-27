"""管理命令：技能目录与来源同步、环境组预设、全局技能、MCP 账号池。"""

from __future__ import annotations

import json
import shlex
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.api.routers import skill_mcp_pool
from coreman.core.bots.secrets import decrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotSkill,
    EnvPreset,
    GlobalSkill,
    Skill,
    SkillMcpAccount,
    SkillMcpPool,
    SkillSource,
    Task,
    User,
)
from coreman.core.knowledge import catalog_sync
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge.git_auth import SOURCE_TOKEN_AAD
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.api.test_mcp_oauth import REMOTE
from tests.api.test_skill_mcp_pool import fake_node, upstream  # noqa: F401
from tests.integration.worker_helpers import MASTER, seed_bot

CIPHER = Cipher(MASTER)
MCP_CONFIG = {
    "type": "http",
    "url": "https://tools.example.com/mcp",
    "headers": {"Authorization": "Bearer demo-mcp-token"},
}
CALLBACK = "http://localhost:1/callback?code=c&state=s"
# 改目录信息时不该动到的列；revision、updated_at 每次保存都会变。
SKILL_COLUMNS = (
    "name",
    "source_id",
    "description",
    "category",
    "security_level",
    "version",
    "env_groups",
    "selectable_env_groups",
    "data_sources",
    "default_data_source",
    "doris_enabled_groups",
    "user_env_vars",
    "install_type",
    "external_repo_url",
    "mcp_oauth",
    "security_prompt_template",
    "enabled",
)


@pytest.fixture
async def ops(db_session) -> User:
    return await add_user(db_session, "ops", "ai_committee", display_name="运维")


async def add_source(session, key: str = "tools", **kw: Any) -> SkillSource:
    row = SkillSource(
        key=key, label=key.title(), git_url=f"https://git.example.com/team/{key}.git", **kw
    )
    session.add(row)
    await session.commit()
    return row


async def add_skill(session, source: SkillSource, name: str, **kw: Any) -> Skill:
    row = Skill(name=name, source_id=source.id, **{"enabled": True, **kw})
    session.add(row)
    await session.commit()
    return row


async def columns(session, skill: Skill) -> dict[str, Any]:
    await session.refresh(skill)
    return {key: getattr(skill, key) for key in SKILL_COLUMNS}


def mcp_config(skill: Skill) -> Any:
    assert skill.mcp_config_enc is not None
    return json.loads(CIPHER.decrypt(skill.mcp_config_enc, installs.MCP_AAD))


async def preset(session, group: str) -> tuple[EnvPreset, dict[str, str]]:
    row = await session.get(EnvPreset, group, populate_existing=True)
    assert row is not None
    return row, decrypt_json(CIPHER, row.vars_enc, installs.PRESET_AAD)


async def full_skill(session, source: SkillSource) -> Skill:
    """每一项都不等于接口默认值的内部技能：漏传任何一项都会被默认值盖掉。"""
    return await add_skill(
        session,
        source,
        "query",
        description="查数据",
        category="data",
        security_level="internal",
        version="1.2.0",
        env_groups=["base"],
        selectable_env_groups={"sales": "销售库", "stock": "库存库"},
        data_sources={"mysql": "MySQL", "doris": "Doris"},
        default_data_source="doris",
        doris_enabled_groups=["sales"],
        user_env_vars={"API_KEY": {"label": "密钥", "placeholder": "", "required": True}},
        external_repo_url="https://git.example.com/team/query.git",
        security_prompt_template="只读，不导出明细",
    )


async def test_editing_a_skill_leaves_every_other_field_alone(cli, db_session, ops, tmp_path):  # noqa: F811
    skill = await full_skill(db_session, await add_source(db_session))
    before = await columns(db_session, skill)

    code, out, err = await cli("skills", "set", "query", "--category", "report", "--as", "ops")
    assert code == 0 and "category" in out, err
    assert await columns(db_session, skill) == {**before, "category": "report"}

    prompt = tmp_path / "policy.md"
    prompt.write_text("只读，且只看本部门", encoding="utf-8")
    code, _, err = await cli(
        "skills", "set", "query", "--version", "2.0.0",
        "--security-prompt-file", str(prompt), "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    # 上一条命令改过的分类也要留着。
    assert await columns(db_session, skill) == {
        **before,
        "category": "report",
        "version": "2.0.0",
        "security_prompt_template": "只读，且只看本部门",
    }

    code, _, err = await cli(
        "skills", "set", "query", "--security-level", "public",
        "--repo", "https://git.example.com/team/query2.git", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    row = await columns(db_session, skill)
    assert (row["security_level"], row["external_repo_url"]) == (
        "public",
        "https://git.example.com/team/query2.git",
    )

    code, _, err = await cli("skills", "set", "query", "--as", "ops")
    assert code == 1 and "没有要修改的字段" in err


async def test_editing_an_mcp_skill_keeps_its_type_and_connection(cli, db_session, ops):  # noqa: F811
    skill = await add_skill(
        db_session,
        await add_source(db_session),
        "design",
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=CIPHER.encrypt(json.dumps(MCP_CONFIG), installs.MCP_AAD),
    )
    code, _, err = await cli("skills", "set", "design", "--description", "设计稿", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(skill)
    assert (skill.description, skill.install_type, skill.mcp_oauth) == ("设计稿", "mcp", True)
    # 变回 Git 技能时服务端会清掉连接配置。
    assert mcp_config(skill) == MCP_CONFIG


async def test_a_disabled_skill_can_be_enabled_again(cli, db_session, ops):  # noqa: F811
    skill = await add_skill(db_session, await add_source(db_session), "report")
    assert (await cli("skills", "disable", "report", "--as", "ops"))[0] == 0
    await db_session.refresh(skill)
    assert skill.enabled is False

    code, out, err = await cli("skills", "enable", "report", "--as", "ops")
    assert code == 0 and "已启用技能 report" in out, err
    await db_session.refresh(skill)
    assert skill.enabled is True
    # 状态没变就不再提交：每次保存都会让待审申请和排队中的安装作废。
    revision = skill.revision
    code, out, _ = await cli("skills", "enable", "report", "--as", "ops")
    assert code == 0 and "已经是启用状态" in out
    await db_session.refresh(skill)
    assert skill.revision == revision


async def test_upgrade_reinstalls_for_everyone_and_lists_who_was_skipped(cli, db_session, ops):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    # 没分到运行时的员工没有地方可装。
    idle = Bot(
        bot_key="support_bot",
        platform="wecom",
        name="客服",
        created_by=bot.created_by,
        model=bot.model,
        working_dir="/data/skills/support_bot",
        credentials_enc="x",
    )
    db_session.add(idle)
    source = await add_source(db_session)
    skill = await add_skill(db_session, source, "report")
    other = await add_skill(db_session, source, "other")
    now = datetime.now(UTC)
    db_session.add_all(
        [
            BotSkill(bot_id=owner, skill_id=item, status="installed", installed_at=now)
            for owner, item in ((bot.id, skill.id), (idle.id, skill.id), (bot.id, other.id))
        ]
    )
    await db_session.commit()

    code, out, err = await cli("skills", "upgrade", "report", "--as", "ops")
    assert code == 0 and "report：已排队 1 个，跳过 1 个" in out, err
    queued, skipped = out.split("跳过：")
    assert "销售" in queued and "客服" not in queued
    assert "客服" in skipped and "销售" not in skipped and "尚未分配实例" in skipped
    task = await db_session.scalar(select(Task).where(Task.kind == "skill_install"))
    assert task is not None and task.bot_id == bot.id and str(task.id) in queued
    rows = {
        (row.bot_id, row.skill_id): row.install_task_id
        for row in await db_session.scalars(
            select(BotSkill).execution_options(populate_existing=True)
        )
    }
    assert rows == {
        (bot.id, skill.id): task.id,
        (idle.id, skill.id): None,
        (bot.id, other.id): None,
    }


async def test_deleting_a_skill_waits_for_yes(cli, db_session, ops):  # noqa: F811
    source = await add_source(db_session)
    skill = await add_skill(db_session, source, "report")
    kept = await add_skill(db_session, source, "other")

    code, _, err = await cli("skills", "delete", "report", "--as", "ops")
    assert code == 1 and "report" in err and "--yes" in err
    await db_session.refresh(skill)
    assert skill.deleted_at is None

    code, out, err = await cli("skills", "delete", "report", "--yes", "--as", "ops")
    assert code == 0 and "已从目录删除技能 report" in out, err
    await db_session.refresh(skill)
    await db_session.refresh(kept)
    assert skill.deleted_at is not None and kept.deleted_at is None
    code, out, _ = await cli("skills", "list", "--as", "ops")
    assert code == 0 and "other" in out and "report" not in out


async def test_source_sync_imports_only_the_named_source(cli, db_session, ops, monkeypatch):  # noqa: F811
    source = await add_source(db_session)
    await add_source(db_session, "other")
    cloned = []

    def clone(url, target, access_token=None, username=None):
        """代替 git clone：在目标目录里放一份技能清单。"""
        cloned.append(url)
        plugin = target / "plugins/report/.claude-plugin"
        plugin.mkdir(parents=True)
        (target / ".claude-plugin").mkdir()
        (target / ".claude-plugin/marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "report", "source": "plugins/report"}]}),
            encoding="utf-8",
        )
        (plugin / "plugin.json").write_text(
            json.dumps({"name": "report", "description": "日报", "version": "1.0.0"}),
            encoding="utf-8",
        )

    monkeypatch.setattr(catalog_sync, "clone_repository", clone)
    code, _, err = await cli("skills", "source-sync", "missing", "--as", "ops")
    assert code == 1 and "找不到技能来源：missing" in err and cloned == []

    code, out, err = await cli("skills", "source-sync", "tools", "--as", "ops")
    assert code == 0, err
    assert "已同步来源 tools" in out
    assert {line.split()[0]: line.split()[1] for line in out.splitlines()[1:]}["created"] == "1"
    assert cloned == ["https://git.example.com/team/tools.git"]
    skill = await db_session.scalar(select(Skill))
    assert (skill.name, skill.source_id, skill.version, skill.enabled) == (
        "report",
        source.id,
        "1.0.0",
        False,
    )


async def test_presets_change_only_the_named_variables(cli, db_session, ops):  # noqa: F811
    code, _, err = await cli("skills", "preset-set", "sales", "--var", "DB_HOST=db", "--as", "ops")
    assert code == 1 and "需要 --label" in err
    assert await db_session.scalar(select(EnvPreset)) is None

    code, out, err = await cli(
        "skills", "preset-set", "sales", "--label", "销售库",
        "--var", "DB_HOST=db.example.com", "--var", "DB_PASSWORD=synthetic-password",
        "--var", "OLD_KEY=retired-value", "--tag", "生产", "--tag", "只读", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    assert "synthetic-password" not in out
    row, values = await preset(db_session, "sales")
    assert (row.label, row.tags) == ("销售库", ["生产", "只读"])
    assert values == {
        "DB_HOST": "db.example.com",
        "DB_PASSWORD": "synthetic-password",
        "OLD_KEY": "retired-value",
    }

    # 写错名字时什么都不改，免得以为旧密码已经去掉了。
    code, _, err = await cli(
        "skills", "preset-set", "sales", "--unset", "OLD_KEI", "--unset", "OLD_KEY", "--as", "ops"
    )
    assert code == 1 and "没有这些变量：OLD_KEI" in err
    assert (await preset(db_session, "sales"))[1] == values

    code, _, err = await cli("skills", "preset-set", "sales", "--unset", "OLD_KEY", "--as", "ops")
    assert code == 0, err
    row, values = await preset(db_session, "sales")
    assert values == {"DB_HOST": "db.example.com", "DB_PASSWORD": "synthetic-password"}
    assert (row.label, row.tags) == ("销售库", ["生产", "只读"])

    code, _, err = await cli(
        "skills", "preset-set", "sales", "--var", "DB_HOST=db2.example.com", "--tag", "停用",
        "--label", "旧销售库", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    row, values = await preset(db_session, "sales")
    assert values == {"DB_HOST": "db2.example.com", "DB_PASSWORD": "synthetic-password"}
    assert (row.label, row.tags) == ("旧销售库", ["停用"])


@pytest.mark.parametrize("keep", [True, False])
async def test_leaving_global_keeps_installed_copies_only_when_asked(
    cli,  # noqa: F811
    db_session,
    ops,
    keep,
):
    bot, _, _ = await seed_bot(db_session)
    skill = await add_skill(db_session, await add_source(db_session), "share")
    assert (await cli("skills", "global", "share", "on", "--as", "ops"))[0] == 0
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert row is not None and row.installed_globally
    row.status, row.installed_at = "installed", datetime.now(UTC)
    await db_session.commit()

    flags = ["--keep"] if keep else []
    code, out, err = await cli("skills", "global", "share", "off", *flags, "--as", "ops")
    assert code == 0, err
    await db_session.refresh(row)
    assert await db_session.scalar(select(GlobalSkill)) is None
    # 留下的副本改按手动安装，员工之后可以自己卸载。
    assert (row.status, row.installed_globally) == ("installed" if keep else "uninstalled", False)
    assert ("副本改按手动安装保留" in out) is keep
    assert ("卸载了 1 个" in out) is not keep


async def test_viewing_skills_sources_and_presets_never_prints_values(cli, db_session, ops):  # noqa: F811
    source = await add_source(
        db_session, access_token_enc=CIPHER.encrypt("demo-git-token", SOURCE_TOKEN_AAD)
    )
    await add_source(db_session, "public")
    skill = await full_skill(db_session, source)
    share = await add_skill(db_session, source, "share", enabled=False, description="共享")
    db_session.add(GlobalSkill(skill_id=share.id, set_by=ops.id))
    db_session.add(
        EnvPreset(
            group_key="sales",
            label="销售库",
            tags=["生产"],
            vars_enc=CIPHER.encrypt(
                json.dumps({"DB_PASSWORD": "synthetic-password", "DB_HOST": "db.example.com"}),
                installs.PRESET_AAD,
            ),
        )
    )
    await db_session.commit()

    code, out, err = await cli("skills", "show", "query", "--as", "ops")
    assert code == 0, err
    shown = dict(line.split(maxsplit=1) for line in out.splitlines())
    assert {
        "名称": "query",
        "id": str(skill.id),
        "状态": "启用",
        "全局技能": "否",
        "来源": "tools",
        "安全级别": "internal",
        "安装方式": "git",
        "分类": "data",
        "版本": "1.2.0",
        "外部仓库": "https://git.example.com/team/query.git",
        "固定环境组": "base",
        "默认数据源": "doris",
        "需填写的变量": "API_KEY",
        "安全约束模板": "只读，不导出明细",
        "描述": "查数据",
    }.items() <= shown.items()
    assert json.loads(shown["可选数据库"]) == skill.selectable_env_groups
    assert json.loads(shown["数据源"]) == skill.data_sources
    code, out, err = await cli("skills", "show", "share", "--as", "ops")
    assert code == 0, err
    shown = dict(line.split(maxsplit=1) for line in out.splitlines())
    assert (shown["状态"], shown["全局技能"]) == ("停用", "是")
    code, _, err = await cli("skills", "show", "missing", "--as", "ops")
    assert code == 1 and "找不到技能：missing" in err

    code, out, err = await cli("skills", "sources", "--as", "ops")
    assert code == 0, err
    # 只说有没有令牌，不显示令牌本身。
    assert {tuple(line.split()) for line in out.splitlines()[1:]} == {
        ("tools", "Tools", "https://git.example.com/team/tools.git", "是"),
        ("public", "Public", "https://git.example.com/team/public.git", "否"),
    }

    code, out, err = await cli("skills", "presets", "--as", "ops")
    assert code == 0, err
    assert [line.split() for line in out.splitlines()[1:]] == [
        ["sales", "销售库", "生产", "DB_HOST、DB_PASSWORD"]
    ]


async def test_creating_an_mcp_skill_from_a_config_file(cli, db_session, ops, tmp_path):  # noqa: F811
    source = await add_source(db_session)
    config = tmp_path / "mcp.json"
    create = ("skills", "create", "design", "--source", "tools", "--as", "ops")

    config.write_text("{", encoding="utf-8")
    code, _, err = await cli(*create, "--install-type", "mcp", "--mcp-config-file", str(config))
    assert code == 1 and "MCP 配置不是合法 JSON" in err
    # 委托要同时知道地址和受众，只给一半时说明缺什么。
    for half in (
        ("--mcp-audience", "design"),
        ("--mcp-sso-url", "https://mcp.example.com/mcp"),
    ):
        code, _, err = await cli(*create, *half)
        assert code == 1 and "同时填写 --mcp-sso-url 和 --mcp-audience" in err
    assert await db_session.scalar(select(Skill)) is None

    config.write_text(json.dumps(MCP_CONFIG), encoding="utf-8")
    code, out, err = await cli(
        *create, "--install-type", "mcp", "--mcp-config-file", str(config), "--mcp-oauth", "on"
    )
    assert code == 0 and "已新建技能 design（停用）" in out, err
    assert "demo-mcp-token" not in out
    skill = await db_session.scalar(select(Skill))
    assert (skill.source_id, skill.install_type, skill.mcp_oauth) == (source.id, "mcp", True)
    assert mcp_config(skill) == MCP_CONFIG


# ---- MCP 账号池 ----


@pytest.fixture
async def pooled(db_session, ops) -> Skill:
    """一个要 OAuth 授权的远程 MCP 技能，以及能替账号池授权的在线实例。"""
    _, relay, cipher = await seed_bot(db_session)
    relay.agent_token_enc = cipher.encrypt("synthetic-long-token", "relay_servers.agent_token_enc")
    source = SkillSource(key="tools", label="Tools", git_url="https://git.example.com/team/s.git")
    db_session.add(source)
    await db_session.flush()
    row = Skill(
        name="figma",
        source_id=source.id,
        enabled=True,
        install_type="mcp",
        mcp_oauth=True,
        mcp_config_enc=cipher.encrypt(json.dumps(REMOTE), installs.MCP_AAD),
    )
    db_session.add(row)
    await db_session.commit()
    return row


async def fill_pool(session, skill: Skill, ops: User, *labels: str) -> list[SkillMcpAccount]:
    """直接落库：同名、冷却中的账号不好经授权流程造出来。"""
    now = datetime.now(UTC)
    rows = [
        SkillMcpAccount(
            skill_id=skill.id,
            label=label,
            credentials_enc="x",
            authorized_by=ops.id,
            authorized_at=now,
            created_at=now + timedelta(seconds=index),
        )
        for index, label in enumerate(labels)
    ]
    session.add_all([SkillMcpPool(skill_id=skill.id, set_by=ops.id), *rows])
    await session.commit()
    return rows


async def stored(session) -> list[SkillMcpAccount]:
    return list(
        await session.scalars(
            select(SkillMcpAccount)
            .order_by(SkillMcpAccount.created_at)
            .execution_options(populate_existing=True)
        )
    )


def states(out: str) -> dict[str, str]:
    """账号表格：id → 状态那一列。"""
    return {line.split()[1]: line.split()[2] for line in out.splitlines()[2:]}


async def test_pool_is_opened_and_filled_through_the_printed_command(
    cli,  # noqa: F811
    db_session,
    pooled,
    monkeypatch,
    upstream,  # noqa: F811
):
    code, out, err = await cli("skills", "mcp-pool", "figma", "--as", "ops")
    assert code == 0 and "figma 账号池：未打开" in out, err
    # 只看不改。
    assert await db_session.scalar(select(SkillMcpPool)) is None
    code, _, err = await cli("skills", "mcp-pool-login", "figma", "--as", "ops")
    assert code == 1 and "请先打开账号池" in err

    code, out, err = await cli("skills", "mcp-pool", "figma", "on", "--as", "ops")
    assert code == 0 and "已打开" in out and "还没有账号" in out, err
    assert await db_session.get(SkillMcpPool, pooled.id) is not None

    calls = fake_node(monkeypatch, ("A", "B"))
    for label in ("设计1", None):
        code, out, err = await cli("skills", "mcp-pool-login", "figma", "--as", "ops")
        assert code == 0 and "https://auth.example.com/oauth?state=s" in out, err
        # 照打印出来的命令执行，只把回调地址换成浏览器里的那个。
        command = shlex.split(out.strip().splitlines()[-1])
        assert command[0] == "coreman" and command[-1] == "回调地址"
        name = ["--label", label] if label else []
        code, out, err = await cli(*command[1:-1], CALLBACK, *name, "--as", "ops")
        assert code == 0, err
        assert calls[-1][1]["callback_url"] == CALLBACK
    # 不给名称时自动编号。
    assert [row.label for row in await stored(db_session)] == ["设计1", "账号 2"]
    assert "secret-1" not in out and "r-A" not in out

    code, out, err = await cli("skills", "mcp-pool", "figma", "--as", "ops")
    assert code == 0 and "设计1" in out and "运维" in out, err
    assert out.count("可用") == 2

    code, out, err = await cli("skills", "mcp-pool", "figma", "off", "--as", "ops")
    assert code == 0 and "未打开" in out, err
    assert await db_session.scalar(select(SkillMcpPool)) is None


async def test_only_the_named_account_is_paused_renamed_and_resumed(
    cli,  # noqa: F811
    db_session,
    ops,
    pooled,
):
    first, second = await fill_pool(db_session, pooled, ops, "设计1", "设计2")
    account = ("skills", "mcp-pool-account", "figma", "设计1", "--as", "ops")
    code, _, err = await cli(*account)
    assert code == 1 and "--label 或 --enabled" in err

    code, out, err = await cli(*account, "--enabled", "off")
    assert code == 0, err
    assert states(out) == {str(first.id): "已暂停", str(second.id): "可用"}
    assert [row.enabled for row in await stored(db_session)] == [False, True]

    # 恢复等于人工确认过能用：冷却一并清掉，下次调用就能轮到它。
    first.cooldown_until = second.cooldown_until = datetime.now(UTC) + timedelta(hours=1)
    await db_session.commit()
    code, out, err = await cli(*account, "--enabled", "on")
    assert code == 0, err
    assert states(out) == {str(first.id): "可用", str(second.id): "冷却到"}
    rows = await stored(db_session)
    assert [row.enabled for row in rows] == [True, True]
    assert rows[0].cooldown_until is None and rows[1].cooldown_until is not None

    code, _, err = await cli(*account, "--label", "主账号")
    assert code == 0, err
    rows = await stored(db_session)
    assert [(row.label, row.enabled) for row in rows] == [("主账号", True), ("设计2", True)]
    second.status = "invalid"
    await db_session.commit()
    code, out, _ = await cli("skills", "mcp-pool", "figma", "--as", "ops")
    assert states(out) == {str(first.id): "可用", str(second.id): "授权失效"}


async def test_pool_shows_todays_usage_limits_and_last_error(
    cli,  # noqa: F811
    db_session,
    ops,
    pooled,
    monkeypatch,
):
    now = datetime(2026, 1, 15, 12, tzinfo=UTC)
    monkeypatch.setattr(skill_mcp_pool, "utcnow", lambda: now)
    today, yesterday = await fill_pool(db_session, pooled, ops, "设计1", "设计2")
    for row, at in ((today, now), (yesterday, now - timedelta(days=1))):
        row.usage_day, row.usage_count = at.date(), 7
        row.last_limited_at, row.limited_count = at, 3
        row.last_error = f"rate_limited_{at.day}"
    await db_session.commit()

    code, out, err = await cli("skills", "mcp-pool", "figma", "--as", "ops")
    assert code == 0, err
    lines = [line.split() for line in out.splitlines()[1:]]
    rows = {line[0]: dict(zip(lines[0], line, strict=True)) for line in lines[1:]}
    shown = {
        name: (row["今日调用"], row["今日限流"], row["最近限流"][:10], row["最近错误"])
        for name, row in rows.items()
    }
    # 昨天的次数不算进今天；靠这几列判断是谁把额度用完了。
    assert shown == {
        "设计1": ("7", "3", "2026-01-15", "rate_limited_15"),
        "设计2": ("0", "0", "2026-01-14", "rate_limited_14"),
    }


async def test_accounts_sharing_a_name_are_only_touched_by_id(cli, db_session, ops, pooled):  # noqa: F811
    first, second, third = await fill_pool(db_session, pooled, ops, "设计", "设计", "备用")
    pause = ("skills", "mcp-pool-account", "figma")
    remove = ("skills", "mcp-pool-remove", "figma")

    # 账号由很多员工共用，分不清是哪一个时宁可不动。
    for command in (
        (*pause, "设计", "--enabled", "off"),
        (*remove, "设计", "--yes"),
    ):
        code, _, err = await cli(*command, "--as", "ops")
        assert code == 1 and "有多个账号「设计」，请用 id" in err
    code, _, err = await cli(*remove, "不存在", "--yes", "--as", "ops")
    assert code == 1 and "没有账号「不存在」" in err
    assert [row.enabled for row in await stored(db_session)] == [True, True, True]

    code, _, err = await cli(*pause, str(second.id), "--enabled", "off", "--as", "ops")
    assert code == 0, err
    assert [row.enabled for row in await stored(db_session)] == [True, False, True]

    code, _, err = await cli(*remove, str(second.id), "--as", "ops")
    assert code == 1 and "--yes" in err
    assert len(await stored(db_session)) == 3
    code, out, err = await cli(*remove, str(second.id), "--yes", "--as", "ops")
    assert code == 0, err
    assert [row.id for row in await stored(db_session)] == [first.id, third.id]
    assert set(states(out)) == {str(first.id), str(third.id)}
