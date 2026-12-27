"""技能审批命令：只批一部分数据库、收紧安全约束、驳回、看详情，编号写短了不会批错。"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.cli import main
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotSkill,
    EnvPreset,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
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


async def _catalog(session: AsyncSession, *names: str) -> tuple[Bot, Cipher, list[Skill]]:
    """一位员工、能申请 erp、crm、oa 三个库的内部技能，以及一位审批人。"""
    bot, _, cipher = await seed_bot(session)
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    session.add(source)
    await session.flush()
    groups = {"erp": "ERP", "crm": "CRM", "oa": "OA"}
    skills = [
        Skill(
            name=name,
            source_id=source.id,
            enabled=True,
            security_level="internal",
            selectable_env_groups=groups,
        )
        for name in names
    ]
    presets = [
        EnvPreset(
            group_key=key,
            label=label,
            vars_enc=cipher.encrypt('{"DB_PASSWORD":"synthetic"}', installs.PRESET_AAD),
        )
        for key, label in groups.items()
    ]
    session.add_all([*skills, *presets])
    await session.commit()
    await add_user(session, "reviewer", "ai_committee", display_name="审批人")
    return bot, cipher, skills


async def _request(cli: Any, session: AsyncSession, tmp_path: Any) -> SkillApproval:
    """创建者为员工申请 erp、crm、oa 三个库，并写了自己的安全约束。"""
    policy = tmp_path / "requested.md"
    policy.write_text("只查本部门的数据", encoding="utf-8")
    code, out, err = await cli(
        "bots", "skill-install", "sales_bot", "query", "--env-group", "erp",
        "--env-group", "crm", "--env-group", "oa",
        "--security-prompt-file", str(policy), "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "已提交审批" in out, err
    approval = await session.scalar(select(SkillApproval))
    assert approval is not None and sorted(approval.requested_databases) == ["crm", "erp", "oa"]
    return approval


async def _installs(session: AsyncSession) -> list[Task]:
    return list(await session.scalars(select(Task).where(Task.kind == "skill_install")))


async def test_approver_grants_fewer_databases_and_tighter_rules(cli, db_session, tmp_path):
    _, cipher, _ = await _catalog(db_session, "query")
    approval = await _request(cli, db_session, tmp_path)
    short = str(approval.id)[:8]
    # 没申请过的库批不了，申请仍在等。
    code, _, err = await cli("approvals", "approve", short, "--db", "hr", "--as", "reviewer")
    assert code == 1 and "不能超出申请范围" in err
    await db_session.refresh(approval)
    assert approval.status == "pending" and await _installs(db_session) == []

    tighter = tmp_path / "tighter.md"
    tighter.write_text("只查本部门的数据，不看手机号", encoding="utf-8")
    code, out, err = await cli(
        "approvals", "approve", short, "--db", "erp", "--security-prompt-file", str(tighter),
        "--comment", "先开一个库", "--as", "reviewer",
    )  # fmt: skip
    assert code == 0 and "已批准 销售 的 query" in out, err
    await db_session.refresh(approval)
    assert approval.status == "approved" and approval.approved_databases == ["erp"]
    assert approval.approved_security_prompt == "只查本部门的数据，不看手机号"
    assert approval.review_comment == "先开一个库"
    # 真正拿去安装的也只有批准的库和收紧后的约束。
    [task] = await _installs(db_session)
    inputs = json.loads(cipher.decrypt(task.payload["inputs_enc"], installs.INPUTS_AAD))
    assert inputs["selected_env_groups"] == ["erp"] and inputs["approved_databases"] == ["erp"]
    assert inputs["security_prompt"] == "只查本部门的数据，不看手机号"


async def test_several_databases_can_be_granted_at_once(cli, db_session, tmp_path):
    await _catalog(db_session, "query")
    approval = await _request(cli, db_session, tmp_path)
    code, _, err = await cli(
        "approvals", "approve", str(approval.id)[:8], "--db", "erp", "--db", "crm",
        "--as", "reviewer",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(approval)
    assert approval.approved_databases is not None
    assert sorted(approval.approved_databases) == ["crm", "erp"]
    # 没另写约束：沿用申请人写的那份。
    assert approval.approved_security_prompt == "只查本部门的数据"


async def test_approver_sees_the_request_before_and_the_decision_after(cli, db_session, tmp_path):
    await _catalog(db_session, "query")
    approval = await _request(cli, db_session, tmp_path)
    short = str(approval.id)[:8]

    def shown(out: str) -> dict[str, str]:
        rows = (line.partition("  ") for line in out.splitlines())
        return {label: value.strip() for label, _, value in rows}

    code, out, err = await cli("approvals", "list", "--as", "reviewer")
    assert code == 0, err
    # 列表里就看得到谁替哪位员工申请了哪些库。
    [listed] = [line for line in out.splitlines() if line.startswith(short)]
    for shown_in_list in ("pending", "销售", "query", "erp", "crm", "oa", "创建者"):
        assert shown_in_list in listed, shown_in_list
    code, out, err = await cli("approvals", "show", short, "--as", "reviewer")
    assert code == 0, err
    before = shown(out)
    assert before["状态"] == "pending" and before["申请人"] == "创建者"
    assert (before["AI 员工"], before["技能"]) == ("销售", "query")
    assert "erp" in before["申请库"] and "crm" in before["申请库"]
    assert before["申请的安全约束"] == "只查本部门的数据"

    # 不写 --db：按申请的全部范围批准；约束可以单独改。
    policy = tmp_path / "approved.md"
    policy.write_text("只查本部门的汇总", encoding="utf-8")
    code, _, err = await cli(
        "approvals", "approve", short, "--security-prompt-file", str(policy), "--as", "reviewer"
    )
    assert code == 0, err
    code, out, _ = await cli("approvals", "show", short, "--as", "reviewer")
    after = shown(out)
    assert after["状态"] == "approved" and after["审批人"] == "审批人"
    assert "erp" in after["批准库"] and "crm" in after["批准库"]
    assert (after["申请的安全约束"], after["批准的安全约束"]) == (
        "只查本部门的数据",
        "只查本部门的汇总",
    )

    # 默认只列等着处理的；--all 才看得到处理过的。
    code, out, _ = await cli("approvals", "list", "--as", "reviewer")
    assert code == 0 and short not in out and "没有待审申请" in out
    code, out, _ = await cli("approvals", "list", "--all", "--as", "reviewer")
    assert code == 0 and short in out and "approved" in out


async def test_rejecting_keeps_the_reason_and_installs_nothing(cli, db_session, tmp_path):
    bot, _, [skill] = await _catalog(db_session, "query")
    approval = await _request(cli, db_session, tmp_path)
    code, out, err = await cli(
        "approvals", "reject", str(approval.id)[:8], "--comment", "先说明用途", "--as", "reviewer"
    )
    assert code == 0 and "已驳回 销售 的 query" in out, err
    await db_session.refresh(approval)
    assert (approval.status, approval.review_comment) == ("rejected", "先说明用途")
    assert approval.approved_databases is None
    assert await _installs(db_session) == []
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert row is None or row.status == "uninstalled"
    # 申请人回头看详情，能看到为什么没批。
    code, out, err = await cli("approvals", "show", str(approval.id)[:8], "--as", "reviewer")
    assert code == 0 and "rejected" in out and "先说明用途" in out, err


async def test_a_short_id_matching_two_requests_handles_neither(cli, db_session):
    bot, cipher, skills = await _catalog(db_session, "query", "export")
    creator = await db_session.scalar(select(User).where(User.login_name == "creator"))
    assert creator is not None
    rows = [
        SkillApproval(
            id=uuid.UUID(f"abcdef12-0000-4000-8000-{number:012d}"),
            bot_id=bot.id,
            skill_id=skill.id,
            requested_databases=[],
            requested_security_prompt="",
            skill_revision=skill.revision,
            request_inputs_enc=cipher.encrypt("{}", installs.INPUTS_AAD),
            requested_by=creator.id,
        )
        for number, skill in enumerate(skills, 1)
    ]
    db_session.add_all(rows)
    await db_session.commit()

    async def statuses() -> list[str]:
        for row in rows:
            await db_session.refresh(row)
        return [row.status for row in rows]

    for action in ("reject", "approve", "show"):
        code, out, err = await cli("approvals", action, "abcdef12", "--as", "reviewer")
        assert code == 1 and "匹配到 2 条" in err and out == "", action
    assert await statuses() == ["pending", "pending"]
    # 只认编号开头，中间几位对上了也不算。
    code, _, err = await cli("approvals", "reject", "0000-4000", "--as", "reviewer")
    assert code == 1 and "找不到审批" in err
    # 写全了就只动那一条。
    code, out, err = await cli("approvals", "reject", str(rows[1].id), "--as", "reviewer")
    assert code == 0 and "export" in out, err
    assert await statuses() == ["pending", "rejected"]
