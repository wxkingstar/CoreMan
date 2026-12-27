"""管理命令：工作目录初始化与写文件、后台换运行时的参数、群聊旁听、飞书应用信息与可用范围。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select

from coreman.api.routers import bot_workspace
from coreman.api.routers import bots as bots_router
from coreman.api.routers import feishu_apps as feishu_routes
from coreman.cli import main
from coreman.core.bots import workspace_transfer
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.db.models import Bot, GroupObserveDecision, Task
from coreman.core.feishu_apps import management, manifest
from coreman.core.relay.agent_client import AgentError
from tests.api.test_admin_cli import add_user
from tests.api.test_feishu_app_management import CIPHER, Feishu
from tests.fakes.runtime_node import add_node_relay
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


async def test_workspace_write_refuses_files_that_are_not_text(
    cli, db_session, monkeypatch, tmp_path
):
    await seed_bot(db_session)
    calls: list[str] = []

    async def agent(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        calls.append(operation)
        if operation == "ping":
            return {"workspace_protocol": 1}
        if operation == "workspace-read":
            return {
                "data": "",
                "content": None,
                "size": 9,
                "hash": "a" * 64,
                "editable": False,
                "eof": True,
            }
        return {"hash": "b" * 64, "size": 1}

    monkeypatch.setattr(bot_workspace, "call_agent", agent)
    source = tmp_path / "new.txt"
    source.write_text("新内容", encoding="utf-8")
    code, out, err = await cli(
        "bots", "workspace-write", "sales_bot", "logo.png", str(source), "--as", "creator"
    )
    assert code == 1 and "logo.png 不是可编辑的文本文件" in err and "已写入" not in out
    # 只读过一次，节点上的文件没被碰
    assert "workspace-read" in calls and "workspace-write" not in calls


async def test_workspace_init_recovers_an_unready_directory(cli, db_session, monkeypatch):
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state = "pending"
    await db_session.commit()
    calls: list[tuple[str, dict[str, Any]]] = []
    broken = True

    async def agent(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        calls.append((operation, payload or {}))
        if operation == "ping":
            return {"workspace_protocol": 1}
        if broken:
            raise AgentError("节点磁盘已满")
        return {"success": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", agent)
    code, out, err = await cli("bots", "workspace-init", "sales_bot", "--as", "creator")
    assert code == 1 and "工作目录初始化失败" in err and "初始化完成" not in out
    await db_session.refresh(bot)
    assert (bot.workspace_state, bot.workspace_error) == ("failed", "节点磁盘已满")

    # 同一条命令可以重试，成功后显示目录与现在的状态
    broken = False
    calls.clear()
    code, out, err = await cli("bots", "workspace-init", "sales_bot", "--as", "creator")
    assert code == 0 and "初始化完成" in out, err
    lines = dict(line.split(maxsplit=1) for line in out.splitlines()[1:])
    assert (lines["目录"], lines["状态"], lines["错误"]) == ("/data/skills/sales_bot", "ready", "-")
    sent = [payload for operation, payload in calls if operation == "workspace-init"]
    assert [(p["working_dir"], p["bot_id"]) for p in sent] == [(bot.working_dir, str(bot.id))]
    await db_session.refresh(bot)
    assert (bot.workspace_state, bot.workspace_error) == ("ready", None)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ((), ("copy", None, False)),
        (
            ("--mode", "existing", "--dir", "/srv/sales", "--allow-stored-memory"),
            ("existing", "/srv/sales", True),
        ),
    ],
    ids=["defaults", "existing_directory"],
)
async def test_background_switch_keeps_the_directory_choice(cli, db_session, flags, expected):
    """目标上那份目录才是要用的时，少传一项就会变成拿当前目录去覆盖它。"""
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()

    code, out, err = await cli(
        "bots", "switch-relay", "sales_bot", "target", "--background", "--yes", *flags,
        "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "已排队切换作业" in out, err
    job = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert job.payload["target_relay_server_id"] == str(target.id)
    keys = ("workspace_mode", "target_directory", "allow_stored_memory")
    assert tuple(job.payload[key] for key in keys) == expected


@pytest.fixture
def feishu(monkeypatch) -> Feishu:
    """假飞书：默认返回「销售助手」这个应用，记下收到的请求。"""
    fake = Feishu()
    monkeypatch.setattr(feishu_routes, "client_for", fake.client)
    return fake


def app_info(feishu: Feishu) -> dict[str, Any]:
    return feishu.routes[("GET", management.V6_APP)][1]["data"]["app"]


def grant(feishu: Feishu, scopes: tuple[str, ...]) -> None:
    app_info(feishu)["scopes"] += [{"scope": s, "token_types": ["tenant"]} for s in scopes]


@pytest.fixture
async def feishu_bot(db_session) -> Bot:
    """员工名和飞书应用名故意不同：两边各改各的。"""
    ops = await add_user(db_session, "ops", "platform_admin")
    bot = Bot(
        bot_key="fs_bot",
        platform="feishu",
        name="飞书助手",
        created_by=ops.id,
        model="m",
        working_dir="/w",
        credentials_enc=encrypt_json(
            CIPHER, {"app_id": "cli_bound", "app_secret": "s"}, CREDENTIALS_AAD
        ),
    )
    db_session.add(bot)
    await db_session.commit()
    return bot


async def test_observe_mode_and_role_are_separate_switches(
    cli, db_session, monkeypatch, feishu, feishu_bot
):
    monkeypatch.setattr(bots_router, "get_settings", lambda: SimpleNamespace(decision_ready=True))
    grant(feishu, manifest.OBSERVE_SCOPES)

    async def change(*flags: str) -> tuple[str, str]:
        code, _, err = await cli("bots", "observe-set", "fs_bot", *flags, "--as", "ops")
        assert code == 0, err
        await db_session.refresh(feishu_bot)
        return feishu_bot.group_observe, feishu_bot.group_role

    assert (feishu_bot.group_observe, feishu_bot.group_role) == ("off", "member")
    assert await change("--mode", "shadow") == ("shadow", "member")
    assert await change("--role", "dispatcher") == ("shadow", "dispatcher")
    # 关掉旁听就不再读群消息，角色留着
    assert await change("--mode", "off") == ("off", "dispatcher")


async def test_observe_decisions_filter_by_chat_outcome_and_position(cli, db_session, feishu_bot):
    rows = [
        GroupObserveDecision(bot_id=feishu_bot.id, chat_id=chat, mode="shadow", outcome=outcome)
        for chat, outcome in (
            ("oc_1", "interject"),
            ("oc_1", "skip"),
            ("oc_2", "skip"),
            ("oc_1", "skip"),
        )
    ]
    for row in rows:
        db_session.add(row)
        await db_session.flush()
    first, second, third, last = (row.id for row in rows)
    await db_session.commit()

    async def listed(*flags: str) -> list[int]:
        code, out, err = await cli(
            "bots", "observe-decisions", "fs_bot", *flags, "--json", "--as", "ops"
        )
        assert code == 0, err
        return [item["id"] for item in json.loads(out)["items"]]

    assert await listed() == [last, third, second, first]
    assert await listed("--would-speak") == [first]
    assert await listed("--silent") == [last, third, second]
    assert await listed("--silent", "--chat", "oc_1") == [last, second]
    assert await listed("--silent", "--chat", "oc_1", "--before", str(last)) == [second]
    assert await listed("--limit", "1") == [last]
    # 指定了群就不再列各群汇总
    code, out, err = await cli(
        "bots", "observe-decisions", "fs_bot", "--chat", "oc_2", "--as", "ops"
    )
    assert code == 0 and "判断次数" not in out, err
    assert [line.split()[0] for line in out.splitlines()[1:]] == [str(third)]


async def test_editing_one_app_field_sends_the_others_unchanged(cli, feishu, feishu_bot):
    """飞书按整份基础信息保存：只改描述时，名称、语言、帮助链接都要带上原来的值。"""
    help_url = "https://docs.example.com/help"
    app_info(feishu).update(
        primary_language="en_us",
        i18n=[
            {"i18n_key": "zh_cn", "help_use": "https://docs.example.com/zh"},
            {"i18n_key": "en_us", "help_use": help_url},
        ],
    )

    async def sent(*flags: str) -> dict[str, Any]:
        feishu.calls.clear()
        code, _, err = await cli("bots", "feishu-app-base", "fs_bot", *flags, "--as", "ops")
        assert code == 0, err
        (patch,) = [c for c in feishu.calls if c.method == "PATCH"]
        assert patch.url.path == management.v7("cli_bound", "base")
        (item,) = json.loads(patch.content)["i18ns"]
        return item

    original = {
        "i18n_key": "en_us",
        "name": "销售助手",
        "description": "卖货",
        "help_use": help_url,
    }
    assert await sent("--description", "卖货助手") == {**original, "description": "卖货助手"}
    assert await sent("--name", "导购") == {**original, "name": "导购"}
    new_url = "https://docs.example.com/new"
    assert await sent("--help-url", new_url) == {**original, "help_use": new_url}
    # 给空字符串是要去掉链接，不能把原来的又带回去
    cleared = await sent("--help-url", "")
    assert cleared.pop("help_use", None) in (None, "")
    assert cleared == {k: v for k, v in original.items() if k != "help_use"}
    assert (await sent("--name", "导购", "--language", "ja_jp"))["i18n_key"] == "ja_jp"

    feishu.calls.clear()
    code, _, err = await cli("bots", "feishu-app-base", "fs_bot", "--as", "ops")
    assert code == 1 and "没有要修改的字段" in err
    assert not [c for c in feishu.calls if c.method == "PATCH"]


async def test_visibility_explains_what_permission_is_needed(cli, feishu, feishu_bot):
    code, out, err = await cli("bots", "visibility", "fs_bot", "--as", "ops")
    assert code == 1 and out == ""
    # 要开通哪两个权限、不想动登录应用时怎么办，都写在提示里
    for expected in ("飞书助手", "「获取应用信息」", "「管理应用可见范围」", "扫码补齐"):
        assert expected in err

    # 申请过、管理员还没批：不能再让人去开通一遍
    grant(feishu, manifest.VISIBILITY_SCOPES)
    feishu.routes[("GET", management.V6_SCOPES)] = (
        200,
        {
            "code": 0,
            "data": {"scopes": [{"scope_name": manifest.VISIBILITY_SCOPES[0], "grant_status": 0}]},
        },
    )
    code, out, err = await cli("bots", "visibility", "fs_bot", "--as", "ops")
    assert code == 1 and out == ""
    assert "还在等企业管理员审核" in err and "扫码补齐" not in err
    # 脚本要拿原始状态自己判断
    code, out, err = await cli("bots", "visibility", "fs_bot", "--json", "--as", "ops")
    assert code == 0 and json.loads(out)["permission"] == "pending", err
