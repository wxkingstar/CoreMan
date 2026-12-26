"""管理命令：列表超过一页也取全、按编号和部门层级找得到人和部门、成员与团队的维护。"""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import select

from coreman.api.routers import feishu_apps as feishu_routes
from coreman.cli import main
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import (
    AuditLog,
    Bot,
    Department,
    Team,
    TeamRule,
    User,
    UserIdentity,
)
from coreman.core.feishu_apps import management, manifest
from tests.api.test_admin_cli import add_user
from tests.api.test_feishu_app_management import CIPHER, Feishu
from tests.integration.worker_helpers import seed_bot

# 接口一页最多 200 条，命令行按这个取。
OVER_ONE_PAGE = 205


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_a_list_longer_than_one_page_comes_back_whole(cli, db_session):
    ops = await add_user(db_session, "ops", "platform_admin")
    logins = [f"m{n:03}" for n in range(OVER_ONE_PAGE)]
    db_session.add_all(User(login_name=x, display_name=x, source="sync") for x in logins)
    await db_session.commit()

    code, out, err = await cli("users", "list", "--json", "--as", "ops")
    assert code == 0, err
    assert sorted(row["login_name"] for row in json.loads(out)) == [*logins, ops.login_name]
    # 表格输出也一样，不会停在第一页。
    code, out, err = await cli("users", "list", "--keyword", "m", "--as", "ops")
    assert code == 0 and "m000" in out and f"m{OVER_ONE_PAGE - 1}" in out, err


async def test_audit_limit_above_one_page_keeps_reading(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    db_session.add_all(
        AuditLog(actor_login="ops", action=f"bot.update{n:03}", target_type="bot")
        for n in range(OVER_ONE_PAGE)
    )
    await db_session.commit()
    newest_first = [f"bot.update{n:03}" for n in reversed(range(OVER_ONE_PAGE))]
    command = ("audit", "list", "--action", "bot.", "--as", "ops")

    code, out, err = await cli(*command, "--limit", "500", "--json")
    assert code == 0, err
    assert [row["action"] for row in json.loads(out)] == newest_first
    code, out, err = await cli(*command, "--limit", "202", "--json")
    assert code == 0, err
    assert [row["action"] for row in json.loads(out)] == newest_first[:202]
    code, out, err = await cli(*command, "--limit", "202")
    assert code == 0 and f"共 {OVER_ONE_PAGE} 条，显示最新 202 条" in out, err


async def test_a_bot_is_found_by_its_id(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    code, out, err = await cli("bots", "show", str(bot.id), "--json", "--as", "ops")
    assert code == 0, err
    assert json.loads(out)["bot_key"] == "sales_bot"
    code, _, err = await cli("bots", "disable", str(bot.id), "--as", "ops")
    assert code == 0, err
    await db_session.refresh(bot)
    assert bot.enabled is False


async def test_visibility_reaches_departments_below_the_top_level(cli, db_session, monkeypatch):
    feishu = Feishu()
    monkeypatch.setattr(feishu_routes, "client_for", feishu.client)
    app = feishu.routes[("GET", management.V6_APP)][1]["data"]["app"]
    app["scopes"] += [{"scope": s, "token_types": ["tenant"]} for s in manifest.VISIBILITY_SCOPES]
    ops = await add_user(db_session, "ops", "platform_admin")

    def dept(key: str, name: str, path: str, parent: Department | None = None) -> Department:
        return Department(
            platform="feishu",
            platform_dept_id=key,
            name=name,
            path=path,
            parent_id=parent.id if parent else None,
        )

    sales, service = dept("D1", "销售部", "/销售部"), dept("D2", "客服部", "/客服部")
    db_session.add_all([sales, service])
    await db_session.flush()
    east = dept("D3", "华东组", "/销售部/华东组", sales)
    db_session.add_all([east, dept("D4", "华东组", "/客服部/华东组", service)])
    await db_session.flush()
    db_session.add_all(
        [
            dept("D5", "门店一组", "/销售部/华东组/门店一组", east),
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

    async def opened(ref: str) -> tuple[int, str, list[str]]:
        """给这个部门开放，返回退出码、报错和真正发给飞书的部门。"""
        feishu.calls.clear()
        code, _, err = await cli(
            "bots", "visibility-add", "fs_bot", "--dept", ref, "--restrict", "--as", "ops"
        )
        sent = [json.loads(c.content) for c in feishu.calls if c.method == "PATCH"]
        return code, err, [d for body in sent for d in body["add_visible_list"]["department_ids"]]

    assert await opened("门店一组") == (0, "", ["D5"])
    assert await opened("/销售部/华东组") == (0, "", ["D3"])
    assert await opened("D4") == (0, "", ["D4"])
    # 两个部门同名：列出完整路径让人选，不替他挑一个。
    code, err, sent = await opened("华东组")
    assert code == 1 and sent == []
    assert "/销售部/华东组（D3）" in err and "/客服部/华东组（D4）" in err
    # 没有这个部门、只写了半个名字，都说找不到，不拿相近的顶上。
    for unknown in ("财务部", "门店"):
        code, err, sent = await opened(unknown)
        assert code == 1 and sent == [] and f"找不到部门：{unknown}" in err


async def test_a_rejected_value_names_the_field(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    code, _, err = await cli("teams", "create", "Bad Slug", "--name", "名" * 101, "--as", "ops")
    assert code == 1 and "参数校验失败" in err
    # 两个字段都不对就两个都列出来，后面跟着各自的原因。
    reasons = [part.partition(": ") for part in err.strip().split("；")[1:]]
    assert [field for field, _, _ in reasons] == ["slug", "name_zh"]
    assert "100" in reasons[1][2]
    assert await db_session.scalar(select(Team.id)) is None


async def test_user_is_enabled_again_and_edited_field_by_field(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    team = Team(slug="sales", name_zh="销售部")
    db_session.add(team)
    await db_session.flush()
    dave = await add_user(
        db_session,
        "dave",
        status="disabled",
        team_id=team.id,
        position="旧职位",
        skills="旧领域",
        locale="zh",
    )

    code, out, err = await cli("users", "enable", "dave", "--as", "ops")
    assert code == 0 and "已更新 dave" in out, err
    await db_session.refresh(dave)
    assert dave.status == "active"

    code, _, err = await cli(
        "users", "set", "dave", "--role", "team_lead", "--bot-accessible", "off",
        "--position", "店长", "--skills", "陈列、盘点", "--locale", "ja", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(dave)
    assert (dave.role, dave.bot_accessible, dave.position, dave.skills, dave.locale) == (
        "team_lead",
        False,
        "店长",
        "陈列、盘点",
        "ja",
    )
    # 没给的字段不动。
    assert dave.team_id == team.id and dave.status == "active"

    code, _, err = await cli(
        "users", "set", "dave", "--team", "none", "--position", "", "--skills", "",
        "--bot-accessible", "on", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(dave)
    assert (dave.team_id, dave.position, dave.skills) == (None, None, None)
    assert dave.bot_accessible is True and dave.role == "team_lead"
    code, _, err = await cli("users", "set", "dave", "--as", "ops")
    assert code == 1 and "没有要修改的字段" in err


async def test_user_list_filters(cli, db_session):
    team = Team(slug="sales", name_zh="销售部")
    db_session.add(team)
    await db_session.flush()
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "lead", "team_lead", team_id=team.id)
    await add_user(db_session, "dave", team_id=team.id)
    await add_user(db_session, "gone", team_id=team.id, status="disabled")
    await add_user(db_session, "erin", display_name="艾琳")

    async def listed(*options: str) -> set[str]:
        code, out, err = await cli("users", "list", *options, "--json", "--as", "ops")
        assert code == 0, err
        return {row["login_name"] for row in json.loads(out)}

    assert await listed() == {"ops", "lead", "dave", "gone", "erin"}
    assert await listed("--role", "team_lead") == {"lead"}
    assert await listed("--status", "disabled") == {"gone"}
    assert await listed("--unassigned") == {"ops", "erin"}
    assert await listed("--team", "销售部") == {"lead", "dave", "gone"}
    assert await listed("--team", "sales", "--status", "active") == {"lead", "dave"}
    assert await listed("--keyword", "艾") == {"erin"}
    code, out, err = await cli("users", "list", "--status", "disabled", "--as", "ops")
    assert code == 0 and "gone" in out and "销售部" in out and "dave" not in out, err


async def test_service_user_cannot_sign_in(cli, db_session):
    await add_user(db_session, "ops", "ai_committee")
    code, out, err = await cli(
        "users", "service-create", "svc-report", "--name", "日报服务",
        "--email", "svc-report@example.test", "--as", "ops",
    )  # fmt: skip
    assert code == 0 and "svc-report" in out, err
    row = await db_session.scalar(select(User).where(User.login_name == "svc-report"))
    assert row is not None and str(row.id) in out
    assert (row.display_name, row.email) == ("日报服务", "svc-report@example.test")
    # 扫码登录按平台身份认人：来源记成服务、没有平台身份，就登录不了。
    assert row.source == "service"
    assert await db_session.scalar(select(UserIdentity.id)) is None
    code, _, err = await cli(
        "users", "service-create", "svc-report", "--name", "再来一个",
        "--email", "svc-report@example.test", "--as", "ops",
    )  # fmt: skip
    assert code == 1 and "已被占用" in err


async def test_team_details_unknown_rule_and_deleting_an_empty_team(cli, db_session):
    await add_user(db_session, "ops", "ai_committee")
    team = Team(slug="sales", name_zh="销售部")
    db_session.add(team)
    await db_session.flush()
    db_session.add(TeamRule(team_id=team.id, platform="feishu", dept_path_contains="/公司/销售"))
    dave = await add_user(db_session, "dave", team_id=team.id)

    code, out, err = await cli("teams", "show", "销售部", "--as", "ops")
    assert code == 0, err
    shown = [line.split() for line in out.splitlines()]
    assert ["slug", "sales"] in shown and ["成员数", "1"] in shown and ["状态", "启用"] in shown
    assert ["/公司/销售", "feishu", "0"] in shown

    code, out, err = await cli("teams", "show", "sales", "--json", "--as", "ops")
    assert code == 0, err
    detail = json.loads(out)
    assert (detail["id"], detail["member_count"]) == (str(team.id), 1)
    assert [r["dept_path_contains"] for r in detail["rules"]] == ["/公司/销售"]

    # 名称写错或只写了一半：照实说没有这条规则，已有的不动。
    for wrong in ("/公司/售后", "/公司"):
        code, out, err = await cli("teams", "rule-remove", "sales", wrong, "--as", "ops")
        assert code == 1 and f"没有部门路径包含「{wrong}」的规则" in err and out == ""
    assert await db_session.scalar(select(TeamRule.dept_path_contains)) == "/公司/销售"

    dave.team_id = None
    await db_session.commit()
    code, out, err = await cli("teams", "delete", "sales", "--yes", "--as", "ops")
    assert code == 0 and "已删除团队 sales（销售部）" in out, err
    assert await db_session.scalar(select(Team.id)) is None
