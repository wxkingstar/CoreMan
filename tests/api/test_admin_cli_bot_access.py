"""管理命令：谁能管、谁能用一位 AI 员工，它装了哪些技能、能碰哪些业务系统。"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from coreman.cli import main
from coreman.core.db.models import (
    AuditLog,
    BotAllowedUser,
    BotMember,
    BotSkill,
    BotSystemGrant,
    BusinessSystem,
    EnvPreset,
    GlobalSkill,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
)
from coreman.core.knowledge import installation as installs
from tests.api.test_admin_cli import add_user
from tests.integration.worker_helpers import seed_bot


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def add_skills(session, *skills: Skill) -> None:
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    session.add(source)
    await session.flush()
    for skill in skills:
        skill.source_id = source.id
    session.add_all(skills)
    await session.commit()


async def test_removed_collaborator_loses_access(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    alice = await add_user(db_session, "alice", display_name="爱丽丝")
    bob = await add_user(db_session, "bob", display_name="鲍勃")
    carol = await add_user(db_session, "carol", display_name="卡罗")

    code, out, err = await cli("bots", "members", "sales_bot", "--as", "creator")
    assert code == 0 and "创建者：创建者" in out and "没有协作者" in out, err
    code, _, err = await cli(
        "bots", "member-add", "sales_bot", "alice", "bob", "carol", "--as", "creator"
    )
    assert code == 0, err
    code, out, err = await cli("bots", "members", "sales_bot", "--as", "creator")
    assert code == 0, err
    assert {tuple(line.split()[:2]) for line in out.splitlines()[2:]} == {
        ("alice", "爱丽丝"),
        ("bob", "鲍勃"),
        ("carol", "卡罗"),
    }
    assert (await cli("bots", "prompt", "sales_bot", "--as", "alice"))[0] == 0

    # 一次点名几位就移出几位
    code, out, err = await cli(
        "bots", "member-remove", "sales_bot", "爱丽丝", "carol", "--as", "creator"
    )
    assert code == 0 and "已把 爱丽丝（alice）移出 销售 的协作者" in out, err
    assert list(await db_session.scalars(select(BotMember.user_id))) == [bob.id]
    # 移出之后看不了提示词了
    assert (await cli("bots", "prompt", "sales_bot", "--as", "alice"))[0] == 1
    audits = await db_session.scalars(
        select(AuditLog).where(AuditLog.action == "bot.member_remove")
    )
    assert {(a.target_id, a.diff["user_id"][0]) for a in audits} == {
        (str(bot.id), str(alice.id)),
        (str(bot.id), str(carol.id)),
    }
    # 已经不是协作者：不能当成移出成功
    code, out, err = await cli("bots", "member-remove", "sales_bot", "alice", "--as", "creator")
    assert code == 1 and "协作者不存在" in err and "移出" not in out


async def test_allowed_users_can_be_reviewed_and_cleared(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    alice = await add_user(db_session, "alice", display_name="爱丽丝")
    await add_user(db_session, "bob", display_name="鲍勃")
    db_session.add(BotAllowedUser(bot_id=bot.id, user_id=alice.id))
    await db_session.commit()

    code, out, err = await cli("bots", "allowed", "sales_bot", "--as", "creator")
    assert code == 0 and "alice" in out and "爱丽丝" in out and "bob" not in out, err
    code, out, err = await cli("bots", "allowed-clear", "sales_bot", "--as", "bob")
    assert code == 1 and err.strip()
    assert list(await db_session.scalars(select(BotAllowedUser.user_id))) == [alice.id]
    code, out, err = await cli("bots", "allowed-clear", "sales_bot", "--as", "creator")
    assert code == 0 and "所有人都能使用" in out, err
    assert list(await db_session.scalars(select(BotAllowedUser.user_id))) == []
    code, out, err = await cli("bots", "allowed", "sales_bot", "--as", "creator")
    assert code == 0 and "白名单为空：所有人都能使用" in out, err


async def test_public_skill_installs_with_its_variables(cli, db_session):
    bot, _, cipher = await seed_bot(db_session)
    await add_skills(
        db_session,
        Skill(
            name="weather",
            enabled=True,
            user_env_vars={"API_KEY": {"required": True}, "REGION": {"required": True}},
        ),
        Skill(name="report", enabled=True, data_sources={"mysql": [], "doris": []}),
    )

    code, _, err = await cli("bots", "skill-install", "sales_bot", "weather", "--as", "creator")
    assert code == 1 and "缺少技能要求的用户配置" in err
    assert await db_session.scalar(select(Task)) is None

    code, out, err = await cli(
        "bots", "skill-install", "sales_bot", "weather", "--var", "API_KEY=synthetic=1",
        "--var", "REGION=east", "--keep-code", "--as", "creator",
    )  # fmt: skip
    task = await db_session.scalar(select(Task))
    assert code == 0 and f"已为 销售 排队安装 weather（任务 {task.id}）" in out, err
    assert (task.kind, task.status, task.bot_id) == ("skill_install", "queued", bot.id)
    # 变量只以密文进任务
    assert "synthetic" not in out + json.dumps(task.payload)
    inputs = json.loads(cipher.decrypt(task.payload["inputs_enc"], installs.INPUTS_AAD))
    assert inputs["user_env_vars"] == {"API_KEY": "synthetic=1", "REGION": "east"}
    assert inputs["reinstall_code"] is False

    # 不写 --keep-code 就重新拉代码；数据源按给的来
    code, _, err = await cli(
        "bots", "skill-install", "sales_bot", "report", "--data-source", "doris", "--as", "creator"
    )
    assert code == 0, err
    task = await db_session.scalar(select(Task).order_by(Task.id.desc()))
    inputs = json.loads(cipher.decrypt(task.payload["inputs_enc"], installs.INPUTS_AAD))
    assert (inputs["reinstall_code"], inputs["data_source"]) == (True, "doris")


async def test_internal_skill_request_carries_the_given_limits(cli, db_session, tmp_path):
    _, _, cipher = await seed_bot(db_session)
    db_session.add(
        EnvPreset(
            group_key="stock",
            label="Stock",
            vars_enc=cipher.encrypt('{"DB_PASSWORD":"synthetic"}', installs.PRESET_AAD),
        )
    )
    await add_skills(
        db_session,
        Skill(
            name="query",
            enabled=True,
            security_level="internal",
            selectable_env_groups={"crm": "CRM", "stock": "Stock"},
            security_prompt_template="模板约束",
        ),
    )
    policy = tmp_path / "policy.md"
    policy.write_text("只读，不导出明细。\n", encoding="utf-8")

    code, _, err = await cli(
        "bots", "skill-install", "sales_bot", "query", "--env-group", "stock",
        "--security-prompt-file", str(policy), "--as", "creator",
    )  # fmt: skip
    assert code == 0, err
    row = await db_session.scalar(select(SkillApproval))
    assert (row.status, row.requested_databases) == ("pending", ["stock"])
    assert row.requested_security_prompt == "只读，不导出明细。"
    # 审批没过之前，列表里要看得到这张申请
    code, out, err = await cli("bots", "skills", "sales_bot", "--as", "creator")
    assert code == 0, err
    pending = out.split("待审申请：", 1)[1]
    assert str(row.id) in pending and "stock" in pending


async def test_uninstall_stops_only_the_named_skill(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    weather = Skill(name="weather", enabled=True)
    report = Skill(name="report", enabled=True)
    share = Skill(name="share", enabled=True)
    await add_skills(db_session, weather, report, share, Skill(name="unused", enabled=True))
    installed = BotSkill(bot_id=bot.id, skill_id=weather.id, status="installing")
    db_session.add_all(
        [
            installed,
            BotSkill(
                bot_id=bot.id, skill_id=report.id, status="installed", installed_by_system="crm"
            ),
            BotSkill(bot_id=bot.id, skill_id=share.id, status="installed"),
            GlobalSkill(skill_id=share.id, set_by=bot.created_by),
        ]
    )
    await db_session.commit()
    # 装完后版本号已经往前走过：卸载要带上现在这一版
    installed.status = "installed"
    await db_session.commit()

    async def rows() -> dict[str, list[str]]:
        code, out, err = await cli("bots", "skills", "sales_bot", "--as", "creator")
        assert code == 0, err
        return {line.split()[0]: line.split()[1:3] for line in out.splitlines()[1:]}

    # 来源决定了谁会连带卸载它，要看得出来
    assert await rows() == {
        "report": ["installed", "随系统"],
        "share": ["installed", "全局（手动装过）"],
        "weather": ["installed", "手动"],
    }
    code, _, err = await cli("bots", "skill-uninstall", "sales_bot", "unused", "--as", "creator")
    assert code == 1 and "销售 没有安装 unused" in err
    code, out, err = await cli("bots", "skill-uninstall", "sales_bot", "weather", "--as", "creator")
    assert code == 0 and "已停用 销售 的技能 weather" in out, err
    after = await rows()
    assert (after["weather"][0], after["report"][0]) == ("uninstalled", "installed")
    # 全局技能不能单独卸载：拒绝时不能说成已停用
    code, out, err = await cli("bots", "skill-uninstall", "sales_bot", "share", "--as", "creator")
    assert code == 1 and "全局技能" in err and "已停用" not in out
    assert (await rows())["share"][0] == "installed"


@pytest.fixture
async def granted_bot(db_session):
    """一位员工，对 crm、stock 两个业务系统都可写。"""
    bot, _, _ = await seed_bot(db_session)
    keys = ("crm", "stock", "wiki")
    db_session.add_all([BusinessSystem(key=k, name=k, allowed_bot_ids=[bot.id]) for k in keys])
    await db_session.flush()
    db_session.add_all(
        [BotSystemGrant(bot_id=bot.id, system_key=k, allow_write=True) for k in ("crm", "stock")]
    )
    await db_session.commit()
    return bot


async def grants_of(session) -> dict[str, bool]:
    rows = await session.execute(select(BotSystemGrant.system_key, BotSystemGrant.allow_write))
    return {key: write for key, write in rows}


async def test_write_access_is_taken_back_per_system(cli, db_session, granted_bot):
    async def listed() -> list[list[str]]:
        code, out, err = await cli("bots", "systems", "sales_bot", "--as", "creator")
        assert code == 0, err
        return [line.split() for line in out.splitlines()]

    assert await listed() == [["系统", "允许写入"], ["crm", "是"], ["stock", "是"]]
    code, out, err = await cli(
        "bots", "system-grant", "sales_bot", "crm", "--read-only", "--comment", "只留查询",
        "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "授权现为：crm、stock（可写）" in out, err
    assert await grants_of(db_session) == {"crm": False, "stock": True}
    assert await listed() == [["系统", "允许写入"], ["crm", "否"], ["stock", "是"]]
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.diff.has_key("comment")))
    assert audit.diff["comment"][1] == "只留查询"

    # 不写 --write 也不写 --read-only：新系统只读，原有的写权限不动
    code, _, err = await cli("bots", "system-grant", "sales_bot", "wiki", "--as", "creator")
    assert code == 0, err
    assert await grants_of(db_session) == {"crm": False, "stock": True, "wiki": False}

    # 给一个系统开写，不能把另一个只读的也带成可写
    code, _, err = await cli(
        "bots", "system-grant", "sales_bot", "wiki", "--write", "--as", "creator"
    )
    assert code == 0, err
    assert await grants_of(db_session) == {"crm": False, "stock": True, "wiki": True}
    # 一次点名几个，每个都要收回
    code, _, err = await cli(
        "bots", "system-grant", "sales_bot", "stock", "wiki", "--read-only", "--as", "creator"
    )
    assert code == 0, err
    assert await grants_of(db_session) == {"crm": False, "stock": False, "wiki": False}


async def test_revoking_one_system_keeps_the_others(cli, db_session, granted_bot):
    code, _, err = await cli("bots", "system-revoke", "sales_bot", "crm", "wiki", "--as", "creator")
    assert code == 1 and "没有授权过这些系统：wiki" in err
    assert await grants_of(db_session) == {"crm": True, "stock": True}

    code, out, err = await cli("bots", "system-revoke", "sales_bot", "crm", "--as", "creator")
    assert code == 0 and "授权现为：stock（可写）" in out, err
    assert await grants_of(db_session) == {"stock": True}
    code, out, err = await cli("bots", "system-revoke", "sales_bot", "stock", "--as", "creator")
    assert code == 0 and "授权现为：无" in out, err
    assert await grants_of(db_session) == {}
    code, out, err = await cli("bots", "systems", "sales_bot", "--as", "creator")
    assert code == 0 and "没有授权任何业务系统" in out, err


async def test_several_systems_are_revoked_at_once(cli, db_session, granted_bot):
    db_session.add(BotSystemGrant(bot_id=granted_bot.id, system_key="wiki", allow_write=False))
    await db_session.commit()
    code, out, err = await cli(
        "bots", "system-revoke", "sales_bot", "crm", "stock", "--as", "creator"
    )
    # 留下的系统原来只读，撤销别的不能让它变成可写
    assert code == 0 and "授权现为：wiki" in out and "可写" not in out, err
    assert await grants_of(db_session) == {"wiki": False}
