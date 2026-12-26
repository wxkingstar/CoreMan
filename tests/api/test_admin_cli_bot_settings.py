"""管理命令里最常用的员工操作：列表筛选、进行中的任务、启用与删除、看提示词、改配置。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from coreman.cli import main
from coreman.core.db.models import (
    AuditLog,
    Bot,
    BotMember,
    InboundEvent,
    Task,
    Team,
    User,
    UserIdentity,
)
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


def make_bot(key: str, owner: User, **values: object) -> Bot:
    fields: dict[str, object] = {
        "platform": "wecom",
        "name": key,
        "model": "m",
        "working_dir": f"/data/skills/{key}",
        "credentials_enc": "",
    }
    return Bot(bot_key=key, created_by=owner.id, **{**fields, **values})


async def test_list_filters_narrow_the_result(cli, db_session):
    ops = await add_user(db_session, "ops", "platform_admin")
    other = await add_user(db_session, "other")
    team = Team(slug="sales", name_zh="销售部")
    db_session.add(team)
    await db_session.flush()
    shared = make_bot("shared", other, team_id=team.id)
    db_session.add_all(
        [
            shared,
            make_bot("own", ops, platform="feishu", description="负责库存"),
            make_bot("foreign", other, platform="feishu", enabled=False, team_id=team.id),
        ]
    )
    await db_session.flush()
    db_session.add(BotMember(bot_id=shared.id, user_id=ops.id, added_by=other.id))
    await db_session.commit()

    async def listed(*flags: str) -> list[str]:
        code, out, err = await cli("bots", "list", *flags, "--json", "--as", "ops")
        assert code == 0, err
        return sorted(row["bot_key"] for row in json.loads(out))

    # 不带筛选是全部，不只是自己的
    assert await listed() == ["foreign", "own", "shared"]
    # 「自己的」包括协作的
    assert await listed("--mine") == ["own", "shared"]
    assert await listed("--platform", "wecom") == ["shared"]
    assert await listed("--status", "enabled") == ["own", "shared"]
    assert await listed("--status", "disabled") == ["foreign"]
    assert await listed("--team", "sales") == ["foreign", "shared"]
    assert await listed("--team", "销售部", "--status", "enabled") == ["shared"]
    assert await listed("--keyword", "库存") == ["own"]
    code, _, err = await cli("bots", "list", "--team", "nobody", "--as", "ops")
    assert code == 1 and "找不到团队" in err


async def test_active_tasks_show_who_is_waiting(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    alice = await add_user(db_session, "alice", display_name="爱丽丝")

    # 重启前靠它确认没人在用：没有就明说
    code, out, err = await cli("bots", "active-tasks", "sales_bot", "--as", "ops")
    assert code == 0 and "没有进行中的任务" in out, err

    db_session.add(UserIdentity(user_id=alice.id, platform="wecom", platform_user_id="wx_alice"))
    event = InboundEvent(
        bot_id=bot.id,
        platform="wecom",
        platform_msg_id="m1",
        kind="message",
        chat_type="group",
        chat_id="c1",
        sender_platform_user_id="wx_alice",
        payload={},
        reply_context={},
    )
    db_session.add(event)
    await db_session.flush()
    early, late = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    chat = Task(
        bot_id=bot.id,
        kind="chat",
        payload={},
        status="running",
        started_at=late,
        inbound_event_id=event.id,
    )
    cron = Task(
        bot_id=bot.id,
        kind="cron_run",
        payload={},
        status="claimed",
        claimed_at=early,
        user_id=bot.created_by,
    )
    done = Task(bot_id=bot.id, kind="chat", payload={}, status="succeeded", started_at=early)
    db_session.add_all([chat, cron, done])
    await db_session.commit()

    code, out, err = await cli("bots", "active-tasks", "sales_bot", "--as", "ops")
    assert code == 0, err
    head, first, second = out.splitlines()
    assert head.split() == ["任务", "类型", "状态", "开始", "触发人", "场景"]
    # 结束了的不列；开始得早的在前
    assert first.split()[:3] == [str(cron.id), "cron_run", "claimed"]
    assert "2026-01-01" in first and "创建者" in first
    assert second.split()[:3] == [str(chat.id), "chat", "running"]
    assert "2026-01-02" in second and "爱丽丝" in second and "group" in second
    code, out, _ = await cli("bots", "active-tasks", "sales_bot", "--json", "--as", "ops")
    assert code == 0 and [row["id"] for row in json.loads(out)] == [cron.id, chat.id]


async def test_enable_turns_a_disabled_bot_back_on(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.enabled = False
    await db_session.commit()

    code, out, err = await cli("bots", "enable", "sales_bot", "--as", "creator")
    assert code == 0 and "已启用 销售（sales_bot）" in out, err
    await db_session.refresh(bot)
    assert bot.enabled is True
    # 启停共用一个「翻转」接口：对启用着的员工再执行一次，不能把它停掉
    code, out, err = await cli("bots", "enable", "sales_bot", "--as", "creator")
    assert code == 0 and "已经是启用状态" in out, err
    await db_session.refresh(bot)
    assert bot.enabled is True


async def test_delete_removes_only_the_named_bot(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    keep = make_bot("keep_bot", creator)
    db_session.add(keep)
    await db_session.commit()
    await add_user(db_session, "bob")
    bot_id = bot.id

    code, _, err = await cli("bots", "delete", "sales_bot", "--yes", "--as", "bob")
    assert code == 1 and "没有权限" in err
    code, out, err = await cli("bots", "delete", "sales_bot", "--yes", "--as", "creator")
    assert code == 0 and "已删除 销售（sales_bot）" in out, err
    assert list(await db_session.scalars(select(Bot.bot_key))) == ["keep_bot"]
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.action == "bot.delete"))
    assert (audit.target_id, audit.actor_login) == (str(bot_id), "creator")


async def test_prompt_is_printed_whole_but_only_to_its_managers(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    text = "# 岗位\n你负责库存口径。\n\n- 先查再答\n- 数字带单位"
    bot.system_prompt = text
    await db_session.commit()
    await add_user(db_session, "bob")
    await add_user(db_session, "ops", "platform_admin")

    code, out, err = await cli("bots", "prompt", "sales_bot", "--as", "creator")
    assert code == 0 and out == f"{text}\n", err
    # 平台管理员也不例外：能停用、能删，但看不了别人写的提示词
    for login in ("bob", "ops"):
        code, out, err = await cli("bots", "prompt", "sales_bot", "--as", login)
        assert code == 1 and "没有查看" in err
        assert "库存口径" not in out + err


async def test_set_writes_each_option_to_its_own_field(cli, db_session, tmp_path):
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    team = Team(slug="sales", name_zh="销售部")
    db_session.add(team)
    # 改团队要平台管理员，改配置要员工的管理员：创建者兼有两种身份
    creator = await db_session.get(User, bot.created_by)
    creator.role = "platform_admin"
    await db_session.commit()
    prompt = tmp_path / "prompt.md"
    prompt.write_text("# 新规则\n先查再答。\n", encoding="utf-8")

    code, out, err = await cli(
        "bots", "set", "sales_bot", "--description", "查库存", "--model", "claude-opus-5-6",
        "--effort", "high", "--team", "销售部", "--prompt-file", str(prompt),
        "--welcome", "你好，我是销售助手", "--rich-cards", "off", "--timeout", "7200",
        "--pin-model", "on", "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "已更新 销售（sales_bot）" in out, err
    await db_session.refresh(bot)
    assert {
        "name": bot.name,
        "description": bot.description,
        "model": bot.model,
        "effort": bot.effort_level,
        "team": bot.team_id,
        "prompt": bot.system_prompt,
        "welcome": bot.welcome_message,
        "rich_cards": bot.rich_cards,
        "timeout": bot.sse_timeout_seconds,
        "pinned": bot.model_pinned,
        "auto_switch": bot.auto_switch,
    } == {
        "name": "销售",
        "description": "查库存",
        "model": "claude-opus-5-6",
        "effort": "high",
        "team": team.id,
        "prompt": "# 新规则\n先查再答。\n",
        "welcome": "你好，我是销售助手",
        "rich_cards": False,
        "timeout": 7200,
        "pinned": True,
        "auto_switch": "on",
    }

    # 恢复默认、清空、移出团队：三项都要变成空，别的不动
    code, _, err = await cli(
        "bots", "set", "sales_bot", "--effort", "default", "--welcome", "", "--team", "none",
        "--as", "creator",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(bot)
    assert (bot.effort_level, bot.welcome_message, bot.team_id) == (None, None, None)
    assert (bot.model, bot.sse_timeout_seconds, bot.model_pinned) == ("claude-opus-5-6", 7200, True)


async def test_set_reports_bad_input_and_changes_nothing(cli, db_session, tmp_path):
    bot, _, _ = await seed_bot(db_session)
    version = bot.version
    missing = tmp_path / f"{uuid.uuid4().hex}.md"

    for flags, expected in (
        ((), "没有要修改的字段"),
        (("--prompt-file", str(missing)), "读不了文件"),
        (("--team", "nobody"), "找不到团队"),
    ):
        code, _, err = await cli("bots", "set", "sales_bot", *flags, "--as", "creator")
        assert code == 1 and expected in err, flags
    await db_session.refresh(bot)
    assert (bot.version, bot.system_prompt) == (version, "你是销售")
