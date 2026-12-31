"""平台管理命令：设置、模型、平台应用、接口调用方、审计、统计、对话记录、任务与技能补充命令。"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.cli import main
from coreman.core.bots.secrets import encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    AuditLog,
    ChatLog,
    EnvPreset,
    PlatformApp,
    Setting,
    Skill,
    SkillSource,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
    WorkTaskSignal,
)
from coreman.core.knowledge.git_auth import SOURCE_TOKEN_AAD
from tests.api.conftest import MASTER_KEY
from tests.api.test_admin_cli import add_user
from tests.integration.worker_helpers import seed_bot

CIPHER = Cipher(base64.b64decode(MASTER_KEY))


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑 `python -m coreman.cli …`，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_settings_alerts_and_notifications(cli, db_session, tmp_path, monkeypatch):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")

    code, _, err = await cli("settings", "show", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, _ = await cli("settings", "defaults", "--as", "bob")
    assert code == 0 and "default_verbosity_level" in out

    code, out, _ = await cli("settings", "show", "--as", "ops")
    assert code == 0 and "session_ttl_hours" in out and "用 settings get 查看" in out
    # 数值按 JSON 解析，文本项原样保存（"123" 不会变成数字）
    prompt = tmp_path / "org.md"
    prompt.write_text("我们是一家示例公司。\n", encoding="utf-8")
    code, _, err = await cli(
        "settings",
        "set",
        "session_ttl_hours=24",
        "jwt_issuer=123",
        "default_effort_level=high",
        "--file",
        f"prompt_org_context={prompt}",
        "--as",
        "ops",
    )
    assert code == 0, err
    code, out, _ = await cli("settings", "get", "jwt_issuer", "--as", "ops")
    assert out.strip() == "123"
    code, out, _ = await cli("settings", "get", "prompt_org_context", "--as", "ops")
    assert out == "我们是一家示例公司。\n\n"
    code, out, _ = await cli("settings", "get", "session_ttl_hours", "--json", "--as", "ops")
    assert json.loads(out) == 24
    code, _, _ = await cli("settings", "set", "default_effort_level=null", "--as", "ops")
    code, out, _ = await cli("settings", "get", "default_effort_level", "--as", "ops")
    assert code == 0 and out.strip() == "null"
    # 自动换运行时的档位：按文本项原样保存，取值由接口校验。
    code, _, err = await cli("settings", "set", "auto_switch_mode=on", "--as", "ops")
    assert code == 0, err
    code, out, _ = await cli("settings", "get", "auto_switch_mode", "--as", "ops")
    assert code == 0 and out.strip() == "on"
    code, _, err = await cli("settings", "set", "auto_switch_mode=auto", "--as", "ops")
    assert code == 1 and err.strip()
    code, _, err = await cli("settings", "set", "no_such_key=1", "--as", "ops")
    assert code == 1 and "没有可修改的设置项" in err
    code, _, err = await cli("settings", "set", "session_ttl_hours=abc", "--as", "ops")
    assert code == 1 and "JSON" in err

    # 通知邮箱：密码从标准输入读，不回显
    monkeypatch.setattr("sys.stdin", io.StringIO("smtp-pass-123\n"))
    code, _, err = await cli(
        "settings",
        "notifications-set",
        "--enabled",
        "on",
        "--host",
        "smtp.example.com",
        "--username",
        "robot",
        "--sender",
        "robot@example.com",
        "--password-file",
        "-",
        "--as",
        "ops",
    )
    assert code == 0, err
    # 换认证目标须重填密码：接口的校验原样报给用户
    code, _, err = await cli("settings", "notifications-set", "--port", "587", "--as", "ops")
    assert code == 1 and "重新填写密码" in err
    code, _, err = await cli(
        "settings", "notifications-set", "--security", "starttls", "--as", "ops"
    )
    assert code == 0, err
    code, out, _ = await cli("settings", "notifications", "--as", "ops")
    assert "smtp.example.com" in out and "starttls" in out and "smtp-pass-123" not in out
    row = await db_session.get(Setting, "notification_smtp")
    assert row is not None and row.value["password_enc"] and row.value["version"] == 2

    # 告警接收渠道：应用按名称、成员按登录名
    ops = await add_user(db_session, "alice", "platform_admin")
    db_session.add(UserIdentity(user_id=ops.id, platform="feishu", platform_user_id="fs_a"))
    db_session.add(
        PlatformApp(
            platform="feishu",
            name="通知应用",
            capabilities=["notify"],
            app_id="cli_demo",
            secret_enc=CIPHER.encrypt("s", "platform_apps.secret_enc"),
        )
    )
    await db_session.commit()
    code, _, err = await cli("settings", "alerts-set", "--as", "ops")
    assert code == 1 and "--clear" in err
    code, _, err = await cli("settings", "alerts-set", "--channel", "通知应用=alice", "--as", "ops")
    assert code == 0, err
    code, out, _ = await cli("settings", "alerts", "--as", "ops")
    assert "通知应用" in out and "alice" in out
    code, _, err = await cli("settings", "alerts-set", "--clear", "--as", "ops")
    assert code == 0, err
    row = await db_session.get(Setting, "alert_channels", populate_existing=True)
    assert row is not None and row.value == {"version": 2, "channels": []}


async def test_models_and_prices(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    code, out, _ = await cli("models", "list", "--as", "bob")
    assert code == 0 and "claude" in out
    code, _, err = await cli("models", "add", "claude", "demo-model", "--as", "bob")
    assert code == 1 and err.strip()
    code, _, err = await cli(
        "models", "add", "claude", "demo-model", "--display-name", "演示", "--xhigh", "--as", "ops"
    )
    assert code == 0, err
    code, _, err = await cli(
        "models", "set", "claude", "demo-model", "--display-name", "", "--sort", "9", "--as", "ops"
    )
    assert code == 0, err
    code, out, _ = await cli("models", "list", "--provider", "claude", "--json", "--as", "ops")
    row = next(r for r in json.loads(out) if r["model"] == "demo-model")
    assert (row["display_name"], row["sort_order"], row["supports_xhigh"]) == (None, 9, True)
    code, _, err = await cli("models", "delete", "claude", "demo-model", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, _, err = await cli("models", "delete", "claude", "demo-model", "--yes", "--as", "ops")
    assert code == 0, err

    code, _, err = await cli(
        "models", "price-set", "demo-model", "--from", "2026-01-01", "--input", "3", "--as", "ops"
    )
    assert code == 1 and "--output" in err
    args = ("--input", "3", "--output", "15", "--cache-read", "0.3", "--cache-write", "3.75")
    code, _, err = await cli(
        "models", "price-set", "demo-model", "--from", "2026-01-01", *args, "--as", "ops"
    )
    assert code == 0, err
    # 改已有生效日的价格只需给要改的那项，其余沿用
    code, _, err = await cli(
        "models", "price-set", "demo-model", "--from", "2026-01-01", "--input", "4", "--as", "ops"
    )
    assert code == 0, err
    code, out, _ = await cli("models", "prices", "--model", "demo-model", "--json", "--as", "bob")
    rows = json.loads(out)
    assert len(rows) == 1 and rows[0]["provider"] == "claude" and rows[0]["version"] == 2
    assert float(rows[0]["input_usd"]) == 4 and float(rows[0]["output_usd"]) == 15


async def test_models_replace_previews_then_applies(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    bot, _, _ = await seed_bot(db_session, model="codex/gpt-6.1-sol", effort="max")
    bot.relay_server_id = None
    await db_session.commit()
    args = ("models", "replace", "codex", "codex/gpt-6.2-sol", "--from", "codex/gpt-6.1-sol")
    code, out, err = await cli(*args, "--max", "off", "--as", "ops")
    assert code == 0, err
    assert "以上为预览" in out and "默认模型：codex/gpt-6.1-sol → codex/gpt-6.2-sol" in out
    assert "思考档位 max → xhigh" in out
    code, out, _ = await cli("models", "list", "--provider", "codex", "--json", "--as", "ops")
    assert all(r["model"] != "codex/gpt-6.2-sol" for r in json.loads(out))

    code, out, err = await cli(*args, "--max", "off", "--yes", "--as", "ops")
    assert code == 0, err
    assert out.startswith("已用 codex/gpt-6.2-sol（新增到目录） 替换 codex/gpt-6.1-sol")
    code, out, _ = await cli("models", "list", "--provider", "codex", "--json", "--as", "ops")
    rows = {r["model"]: r for r in json.loads(out)}
    assert rows["codex/gpt-6.2-sol"]["is_default"] and rows["codex/gpt-6.1-sol"]["retired"]
    await db_session.refresh(bot)
    assert (bot.model, bot.effort_level) == ("codex/gpt-6.2-sol", "xhigh")


async def test_platform_apps_keep_secrets_out_of_argv_and_output(
    cli, db_session, tmp_path, monkeypatch
):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob", "ai_committee")
    secret = tmp_path / "secret"
    secret.write_text("app-secret-value\n", encoding="utf-8")
    base = ("--name", "企微通讯录", "--capability", "contact_sync", "--corp-id", "ww_demo")
    code, _, err = await cli(
        "apps", "create", "--platform", "wecom", *base, "--secret-file", str(secret), "--as", "bob"
    )
    assert code == 1 and err.strip()
    code, out, err = await cli(
        "apps", "create", "--platform", "wecom", *base, "--secret-file", str(secret), "--as", "ops"
    )
    assert code == 0 and "已新建平台应用" in out, err
    app = await db_session.scalar(select(PlatformApp))
    assert app is not None
    assert CIPHER.decrypt(app.secret_enc, "platform_apps.secret_enc") == "app-secret-value"

    code, out, _ = await cli("apps", "list", "--as", "ops")
    assert "企微通讯录" in out and "ww_demo" in out
    code, out, _ = await cli("apps", "show", str(app.id)[:6], "--as", "ops")
    assert "ap••••ue" in out and "app-secret-value" not in out
    # 只改名称和能力：脱敏的 Secret 回传后服务端保留原值
    monkeypatch.setattr("sys.stdin", io.StringIO("cb-token-value"))
    code, _, err = await cli(
        "apps",
        "set",
        "企微通讯录",
        "--name",
        "企微应用",
        "--capability",
        "contact_sync",
        "--capability",
        "callback",
        "--callback-token-file",
        "-",
        "--as",
        "ops",
    )
    assert code == 0, err
    await db_session.refresh(app)
    assert app.name == "企微应用" and app.capabilities == ["contact_sync", "callback"]
    assert CIPHER.decrypt(app.secret_enc, "platform_apps.secret_enc") == "app-secret-value"
    assert app.callback_token_enc is not None
    code, out, _ = await cli("apps", "runs", "企微应用", "--as", "ops")
    assert code == 0 and "还没有同步记录" in out
    code, _, err = await cli("apps", "run-show", "999", "--as", "ops")
    assert code == 1 and "不存在" in err
    code, _, err = await cli("apps", "delete", "企微应用", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, _, err = await cli("apps", "delete", "企微应用", "--yes", "--as", "ops")
    assert code == 0, err
    assert await db_session.scalar(select(PlatformApp)) is None


async def test_api_clients_and_jwt_keys(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob", "ai_committee")
    # AI 委员会能管 API 调用方，JWT 签名密钥只给平台管理员。
    code, _, err = await cli("clients", "list", "--as", "bob")
    assert code == 0, err
    code, _, err = await cli("clients", "jwt-keys", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, err = await cli(
        "clients", "create", "demo-app", "--name", "演示", "--scope", "org", "--as", "ops"
    )
    assert code == 0, err
    first = out.split("：")[-1].strip()
    assert "只显示这一次" in out and len(first) > 32
    code, _, err = await cli(
        "clients", "set", "demo-app", "--scope", "relay", "--enabled", "off", "--as", "ops"
    )
    assert code == 0, err
    row = await db_session.get(ApiClient, "demo-app")
    assert row is not None and (row.name, row.scopes, row.enabled) == ("演示", ["relay"], False)
    alice = await add_user(db_session, "alice", "member")
    alice.email = "alice@example.test"
    await db_session.commit()
    code, _, err = await cli(
        "clients", "set", "demo-app", "--scope", "work_tasks", "--task-creator", "alice",
        "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(row)
    assert row.task_creator_ids == [alice.id]
    code, _, err = await cli("clients", "set", "demo-app", "--no-task-creator", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(row)
    assert row.task_creator_ids == []
    code, out, _ = await cli("clients", "list", "--as", "ops")
    assert "demo-app" in out and first not in out
    code, _, err = await cli("clients", "rotate-secret", "demo-app", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, out, err = await cli("clients", "rotate-secret", "demo-app", "--yes", "--as", "ops")
    assert code == 0, err
    assert out.split("：")[-1].strip() != first

    code, _, err = await cli("clients", "jwt-rotate", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, out, err = await cli("clients", "jwt-rotate", "--yes", "--as", "ops")
    assert code == 0 and "新 kid" in out, err
    code, out, _ = await cli("clients", "jwt-keys", "--as", "ops")
    assert code == 0 and "是" in out
    code, out, _ = await cli("clients", "token-providers", "--as", "bob")
    assert code == 0 and "builtin" in out


async def test_api_client_group_routes(cli, db_session):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "svc-ops", display_name="运维服务账号")
    svc = await db_session.scalar(select(User).where(User.login_name == "svc-ops"))
    svc.source = "service"
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    db_session.add(
        ApiClient(
            app_key="monitor",
            name="监控系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=CIPHER.encrypt("client-secret", "api_clients.secret_enc"),
        )
    )
    await db_session.commit()
    code, out, err = await cli("clients", "group-options", "--bot", "sales_bot", "--as", "ops")
    assert code == 0 and "svc-ops" in out, err
    code, _, err = await cli(
        "clients", "group-add", "monitor", "--bot", "sales_bot", "--chat", "oc_ops",
        "--service-user", "ops", "--as", "ops",
    )  # fmt: skip
    assert code == 1 and "服务账号" in err
    code, out, err = await cli(
        "clients", "group-add", "monitor", "--bot", "sales_bot", "--chat", "oc_ops",
        "--service-user", "svc-ops", "--as", "ops",
    )  # fmt: skip
    assert code == 0 and "oc_ops" in out, err
    route = await db_session.scalar(select(ApiClientGroupRoute))
    assert route is not None and route.service_user_id == svc.id
    code, out, _ = await cli("clients", "groups", "monitor", "--as", "ops")
    assert code == 0 and str(route.id) in out and "运维服务账号" in out
    code, _, err = await cli("clients", "group-remove", "monitor", str(route.id), "--as", "ops")
    assert code == 1 and "--yes" in err
    code, _, err = await cli(
        "clients", "group-remove", "monitor", str(route.id), "--yes", "--as", "ops"
    )
    assert code == 0, err
    db_session.expire_all()
    assert await db_session.scalar(select(ApiClientGroupRoute)) is None
    code, out, err = await cli(
        "clients", "group-add", "monitor", "--bot", "sales_bot", "--silent-only",
        "--service-user", "svc-ops", "--as", "ops",
    )  # fmt: skip
    assert code == 0 and "仅静默" in out, err
    code, out, _ = await cli("clients", "groups", "monitor", "--as", "ops")
    assert code == 0 and "仅静默" in out


async def test_audit_stats_chats_and_tasks(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    for i in range(3):
        db_session.add(
            AuditLog(
                actor_login="ops",
                action=f"bot.update{i}",
                target_type="bot",
                target_id=str(bot.id),
            )
        )
    db_session.add(AuditLog(actor_login="alice", action="settings.update", target_type="settings"))
    now = datetime.now(UTC)
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform="wecom",
            user_login="alice",
            user_name="爱丽丝",
            chat_type="group",
            chat_id="g1",
            session_key="g1",
            message_type="text",
            message_content="帮我查一下订单",
            response_content="已查到 3 笔",
            status="success",
            latency_ms=1200,
            input_tokens=10,
            output_tokens=5,
            request_at=now,
        )
    )
    task = WorkTask(
        title="整理周报",
        summary="汇总本周数据",
        status="in_progress",
        platform="feishu",
        chat_id="oc_demo",
        requester_name="爱丽丝",
        assignee_bot_id=bot.id,
        brief="按模板整理",
    )
    db_session.add(task)
    await db_session.flush()
    db_session.add(
        WorkTaskEvent(
            work_task_id=task.id, kind="assigned", actor_type="system", human_text="已分派"
        )
    )
    await db_session.commit()

    code, _, err = await cli("audit", "list", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, _ = await cli("audit", "list", "--action", "bot.", "--limit", "2", "--as", "ops")
    assert code == 0 and "bot.update2" in out and "bot.update0" not in out
    assert "共 3 条" in out
    code, out, _ = await cli("audit", "list", "--actor", "alice", "--json", "--as", "ops")
    assert [r["action"] for r in json.loads(out)] == ["settings.update"]

    code, out, err = await cli("stats", "--as", "bob")
    assert code == 0 and "销售" in out, err
    code, out, _ = await cli("stats", "--json", "--timezone", "UTC", "--as", "bob")
    assert json.loads(out)["total"]["messages"] == 1

    code, out, _ = await cli("chats", "list", "--bot", "sales_bot", "--as", "ops")
    assert code == 0 and "帮我查一下订单" in out
    log_id = await db_session.scalar(select(ChatLog.id))
    code, out, _ = await cli("chats", "show", str(log_id), "--as", "ops")
    assert code == 0 and "已查到 3 笔" in out
    # 看不见的记录一律说不存在
    code, _, err = await cli("chats", "show", str(log_id), "--as", "bob")
    assert code == 1 and "不存在" in err
    code, out, _ = await cli("chats", "stats", "--status", "success", "--as", "ops")
    assert code == 0 and "1200" in out

    code, out, _ = await cli("tasks", "list", "--status", "in_progress", "--as", "bob")
    assert code == 0 and task.code in out and "整理周报" in out and "销售" in out
    code, out, _ = await cli("tasks", "show", task.code, "--as", "bob")
    assert code == 0 and "已分派" in out and "按模板整理" in out
    code, _, err = await cli("tasks", "show", "T-0", "--as", "bob")
    assert code == 1 and "不存在" in err


async def test_chats_keyword_search_says_when_it_only_covered_recent_days(cli, db_session):
    """按关键词搜索被接口限在最近 30 天时，命令要说出来并给出放宽的办法，不能让人以为查过了全部。"""
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform="wecom",
            user_login="alice",
            chat_type="group",
            chat_id="g1",
            session_key="g1",
            message_type="text",
            message_content="去年的盘点表",
            response_content="已整理",
            status="success",
            latency_ms=800,
            request_at=datetime.now(UTC) - timedelta(days=45),
        )
    )
    await db_session.commit()

    code, out, err = await cli("chats", "list", "--keyword", "盘点表", "--as", "ops")
    assert code == 0, err
    assert "去年的盘点表" not in out and "没有符合条件" in out
    assert "最近 30 天" in out and "--all-time" in out and "--since" in out
    code, out, err = await cli("chats", "stats", "--keyword", "盘点表", "--as", "ops")
    assert code == 0, err
    assert "最近 30 天" in out and "--all-time" in out

    # 明确放宽后查得到，也不再提示。
    for widened in (["--all-time"], ["--since", "2000-01-01T00:00:00Z"]):
        code, out, err = await cli("chats", "list", "--keyword", "盘点表", *widened, "--as", "ops")
        assert code == 0 and "去年的盘点表" in out and "最近 30 天" not in out, err
    code, out, err = await cli("chats", "stats", "--keyword", "盘点表", "--all-time", "--as", "ops")
    assert code == 0 and "800" in out and "最近 30 天" not in out, err

    # --json 的标准输出只有数据，说明走标准错误，脚本解析不受影响。
    code, out, err = await cli("chats", "list", "--keyword", "盘点表", "--json", "--as", "ops")
    assert code == 0 and json.loads(out) == [] and "最近 30 天" in err
    code, out, err = await cli("chats", "stats", "--keyword", "盘点表", "--json", "--as", "ops")
    assert code == 0 and json.loads(out)["total"] == 0 and "最近 30 天" in err

    # 不带关键词的浏览不受默认范围约束，也没有提示。
    code, out, err = await cli("chats", "list", "--as", "ops")
    assert code == 0 and "去年的盘点表" in out and "最近 30 天" not in out + err


async def test_skill_create_sources_exports_and_local_install(cli, db_session, tmp_path):
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "lead", "ai_committee")
    await add_user(db_session, "bob")

    code, _, err = await cli("skills", "source-add", "tools", "--label", "工具", "--as", "bob")
    assert code == 1 and err.strip()
    token = tmp_path / "token"
    token.write_text("glpat-demo-token\n", encoding="utf-8")
    code, out, err = await cli(
        "skills",
        "source-add",
        "tools",
        "--label",
        "工具",
        "--git-url",
        "https://github.com/example/skills.git",
        "--token-file",
        str(token),
        "--category",
        "data=数据",
        "--as",
        "lead",
    )
    assert code == 0 and "source-sync" in out, err
    source = await db_session.scalar(select(SkillSource))
    assert source is not None and source.categories == {"data": "数据"}
    assert CIPHER.decrypt(source.access_token_enc, SOURCE_TOKEN_AAD) == "glpat-demo-token"
    # 只改名称：访问令牌不回传也保留
    code, _, err = await cli("skills", "source-set", "tools", "--label", "工具箱", "--as", "lead")
    assert code == 0, err
    await db_session.refresh(source)
    assert source.label == "工具箱" and source.access_token_enc is not None
    code, _, err = await cli("skills", "source-set", "tools", "--remove-token", "--as", "lead")
    assert code == 0, err
    await db_session.refresh(source)
    assert source.access_token_enc is None

    code, out, err = await cli(
        "skills", "create", "report", "--source", "tools", "--category", "data", "--as", "lead"
    )
    assert code == 0 and "停用" in out, err
    skill = await db_session.scalar(select(Skill).where(Skill.name == "report"))
    assert skill is not None and skill.enabled is False and skill.category == "data"
    code, _, err = await cli("skills", "create", "x", "--source", "nope", "--as", "lead")
    assert code == 1 and "找不到技能来源" in err

    skill.enabled = True
    skill.env_groups = ["erp"]
    db_session.add(
        EnvPreset(
            group_key="erp",
            label="ERP",
            vars_enc=encrypt_json(CIPHER, {"DB_HOST": "db.example.com"}, "env_presets.vars_enc"),
        )
    )
    await db_session.commit()
    # 明文导出只给平台管理员
    code, _, err = await cli("skills", "env-exports", "report", "--as", "lead")
    assert code == 1 and err.strip()
    code, out, err = await cli("skills", "env-exports", "report", "--as", "ops")
    assert code == 0 and "DB_HOST" in out and "db.example.com" in out, err
    assert await db_session.scalar(select(AuditLog).where(AuditLog.action == "skill.env_export"))
    code, out, err = await cli("skills", "local-install", "report", "--as", "bob")
    assert code == 0 and "http://testserver" in out and "有效期至" in out, err


async def test_tasks_person_to_person_flow(cli, db_session, tmp_path):
    """建任务指派给成员 → 对方接受 → 评论、关注、完成、重开、取消，全程走命令行。"""
    await add_user(db_session, "alice", display_name="爱丽丝")
    await add_user(db_session, "bob", display_name="鲍勃")
    await add_user(db_session, "carol", display_name="卡罗尔")
    brief = tmp_path / "brief.md"
    brief.write_text("列出上季度合作过的供应商\n", encoding="utf-8")

    code, out, err = await cli(
        "tasks",
        "create",
        "整理供应商名单",
        "--summary",
        "上季度的",
        "--brief-file",
        str(brief),
        "--assignee",
        "bob",
        "--priority",
        "high",
        "--due",
        "2026-12-01T18:00+08:00",
        "--as",
        "alice",
    )
    assert code == 0 and "todo" in out and "等鲍勃做" in out, err
    row = await db_session.scalar(select(WorkTask).where(WorkTask.title == "整理供应商名单"))
    assert row is not None and row.priority == "high" and row.brief.startswith("列出上季度")
    assert row.due_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    task = row.code

    code, out, _ = await cli("tasks", "list", "--view", "needs_me", "--as", "bob")
    assert code == 0 and task in out and "鲍勃" in out and "high" in out
    assert "待我处理：1" in out
    code, out, _ = await cli("tasks", "list", "--assignee", "user:bob", "--as", "alice")
    assert task in out
    code, out, _ = await cli("tasks", "show", task, "--as", "bob")
    assert code == 0 and "待回答（accept，问 鲍勃）" in out and "done=已完成" in out
    assert "decline=不该我做" in out and "接受" not in out
    assert "代表人" in out and "爱丽丝" in out

    # 不该我做要写理由：命令行先拦下。
    code, _, err = await cli("tasks", "answer", task, "decline", "--as", "bob")
    assert code == 1 and "要写一句说明" in err
    code, out, err = await cli("tasks", "answer", task, "accept", "--as", "bob")
    assert code == 0 and "in_progress" in out, err
    # 旧脚本里的 accept 照收：等于自己做，问题还在他手上，再来一次也不报错。
    code, out, _ = await cli("tasks", "show", task, "--as", "bob")
    assert "做完点「已完成」" in out
    code, _, err = await cli("tasks", "answer", task, "accept", "--as", "bob")
    assert code == 0, err

    code, out, err = await cli("tasks", "comment", task, "推荐 A 供应商", "--as", "carol")
    assert code == 0, err
    code, out, _ = await cli("tasks", "watch", task, "--on", "--as", "carol")
    assert code == 0 and "已关注" in out
    code, out, _ = await cli("tasks", "list", "--view", "watching", "--json", "--as", "carol")
    assert [i["code"] for i in json.loads(out)["items"]] == [task]
    # 不相干的人改不了。
    code, _, err = await cli("tasks", "complete", task, "--as", "carol")
    assert code == 1 and err.strip()

    code, out, err = await cli(
        "tasks", "update", task, "--title", "整理供应商名单（Q3）", "--no-due", "--as", "alice"
    )
    assert code == 0, err
    await db_session.refresh(row)
    assert row.title == "整理供应商名单（Q3）" and row.due_at is None and row.priority == "high"
    code, _, err = await cli("tasks", "update", task, "--as", "alice")
    assert code == 1 and "没有要改的字段" in err

    code, out, err = await cli("tasks", "complete", task, "名单已放进共享表", "--as", "bob")
    assert code == 0 and "done" in out, err
    code, out, err = await cli("tasks", "reopen", task, "漏了两家", "--as", "alice")
    assert code == 0 and "done" not in out, err
    code, _, err = await cli("tasks", "cancel", task, "--as", "alice")
    assert code == 1 and "--yes" in err
    code, out, err = await cli("tasks", "cancel", task, "不需要了", "--yes", "--as", "alice")
    assert code == 0 and "cancelled" in out, err

    code, out, _ = await cli("tasks", "show", task, "--as", "alice")
    assert "推荐 A 供应商" in out and "卡罗尔" in out
    code, out, err = await cli("tasks", "stats", "--days", "7", "--as", "alice")
    assert code == 0 and "按来源" in out and "web" in out, err
    db_session.add(
        WorkTaskSignal(
            work_task_id=row.id,
            kind="stuck",
            source="check",
            occurred_at=datetime.now(UTC),
            note="no_card",
        )
    )
    await db_session.commit()
    code, out, err = await cli("tasks", "signals", "--as", "alice")
    assert code == 0 and "最近 1 天" in out and "他手里却没有卡" in out, err
    assert "判断模型" in out and "叫起来之后什么都没做的" in out
    code, out, err = await cli("tasks", "signals", "--days", "7", "--json", "--as", "alice")
    assert code == 0 and json.loads(out)["nobody"]["by_reason"][0]["count"] == 1, err


async def test_tasks_asks_is_for_platform_admins(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "alice")
    await add_user(db_session, "root", role="platform_admin")
    row = WorkTask(title="问：口径", status="done", brief="[问题]\n")
    db_session.add(row)
    await db_session.flush()
    options = [{"key": "o1", "label": "按单数（推荐）"}, {"key": "o2", "label": "按金额"}]
    for kind, actor, detail in (
        ("asked", str(bot.id), {"question": "退货率怎么算？", "options": options}),
        ("answer", "root", {"chosen": "o1"}),
        ("asked", str(bot.id), {"question": "合并？", "merge": {"pr_url": "u"}}),
    ):
        db_session.add(
            WorkTaskEvent(
                work_task_id=row.id,
                kind=kind,
                actor_type="bot",
                actor_id=actor,
                agent_detail=detail,
            )
        )
        await db_session.flush()
    await db_session.commit()
    code, out, err = await cli("tasks", "asks", "--as", "root")
    assert code == 0 and "选一项（没写理由）" in out and "100.0%" in out, err
    # 动正式环境这类单独一张表；不带问题原文；看数要留意的写在最后。
    assert out.index("采纳率再高也照样要问") < out.index("合并 ") and "采纳率偏高" in out
    assert "退货率" not in out
    code, out, err = await cli("tasks", "asks", "--days", "7", "--json", "--as", "root")
    assert code == 0 and json.loads(out)["ordinary"][0]["adoption_rate"] == 1.0, err
    code, _, err = await cli("tasks", "asks", "--as", "alice")
    assert code != 0 and err.strip()


async def test_tasks_hand_to_an_agent_and_resolve_assignee(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    await add_user(db_session, "alice", display_name="爱丽丝")
    # 和 AI 员工同名的成员：不带前缀时要求写清楚。
    await add_user(db_session, "sales", display_name="销售")
    db_session.add(
        WorkTask(title="试运行", status="shadow", platform="feishu", assignee_bot_id=bot.id)
    )
    await db_session.commit()

    code, _, err = await cli("tasks", "create", "查退货率", "--assignee", "销售", "--as", "alice")
    assert code == 1 and "bot:销售" in err
    code, _, err = await cli("tasks", "create", "查退货率", "--assignee", "nobody", "--as", "alice")
    assert code == 1 and "找不到 AI 员工或成员" in err
    code, out, err = await cli(
        "tasks", "create", "查退货率", "--assignee", "sales_bot", "--json", "--as", "alice"
    )
    assert code == 0, err
    data = json.loads(out)
    assert data["assignee"]["type"] == "bot" and data["needs_drive"] is True

    code, out, _ = await cli("tasks", "list", "--assignee", "bot:销售", "--as", "alice")
    assert data["code"] in out and "待叫开工" in out and "试运行" not in out
    code, out, _ = await cli("tasks", "list", "--include-shadow", "--as", "alice")
    assert "试运行" in out

    # 叫开工：她没有飞书身份，开不了，原因照实说；带 --start 新建时任务照样建好。
    code, _, err = await cli("tasks", "start", data["code"], "--as", "alice")
    assert code == 1 and "没有飞书身份" in err
    code, out, err = await cli(
        "tasks", "create", "查库存", "--assignee", "sales_bot", "--start", "--json", "--as", "alice"
    )
    assert code == 0 and "没能直接开工" in err and json.loads(out)["needs_drive"] is True

    code, out, err = await cli(
        "tasks", "assign", data["code"], "user:sales", "--note", "改人做", "--as", "alice"
    )
    assert code == 0 and "等销售做" in out, err


async def test_batch_alert(cli, db_session, monkeypatch, tmp_path) -> None:
    from coreman.core.systems_catalog import batch_alert

    sent: list[Any] = []

    async def post(url: str, headers: dict[str, str], body: Any) -> tuple[int, str]:
        sent.append((url, headers, body))
        return 202, '{"new": ["demo"]}'

    monkeypatch.setattr(batch_alert, "post", post)
    await add_user(db_session, "ops", "platform_admin")
    url = tmp_path / "url.txt"
    url.write_text("https://hooks.example.com/send?key=synthetic-url\n")
    template = tmp_path / "alert.json"
    template.write_text('{"text": "{{count}}"}')
    monkeypatch.setattr("sys.stdin", io.StringIO("synthetic-key\n"))
    code, out, err = await cli(
        *("systems", "batch-alert-set", "--enabled", "on", "--url-file", str(url)),
        *("--header-file", "X-API-Key=-", "--template-file", str(template), "--as", "ops"),
    )
    assert code == 0, err
    # 只改阈值：地址和请求头沿用。
    code, _, err = await cli("systems", "batch-alert-set", "--threshold", "200", "--as", "ops")
    assert code == 0, err
    code, out, _ = await cli("systems", "batch-alert", "--as", "ops")
    assert code == 0 and "hooks.example.com" in out and "X-API-Key" in out and "200" in out
    assert "synthetic" not in out
    code, out, _ = await cli("systems", "batch-alert-test", "--as", "ops")
    assert code == 0 and "对方已接收" in out
    assert sent == [
        (
            "https://hooks.example.com/send?key=synthetic-url",
            {"X-API-Key": "synthetic-key"},
            {"text": "201"},
        )
    ]
    code, _, err = await cli(
        "systems", "batch-alert-set", "--remove-header", "X-API-Key", "--as", "ops"
    )
    assert code == 0, err
    row = await db_session.get(Setting, "batch_alert", populate_existing=True)
    assert row is not None and row.value["threshold"] == 200
    assert batch_alert.unseal(CIPHER, row.value)[1] == {}
