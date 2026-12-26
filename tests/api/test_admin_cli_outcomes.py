"""管理命令的输出与退出码：没做成的事不能说成了，--json 只输出 JSON，该看到的内容都打印。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy import select, update

from coreman.admin_cli import bot_extras, client
from coreman.api.routers import infra_system_test
from coreman.core.bots import workspace_transfer
from coreman.core.bus import tasks
from coreman.core.db.models import (
    AdminSession,
    BusinessSystem,
    Skill,
    SkillSource,
    UserIdentity,
    WorkTask,
)
from coreman.core.knowledge import memory_transfer
from coreman.core.relay import agent_client
from coreman.core.wecom_bots import scan
from coreman.core.wecom_personal import binding
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.api.test_wecom_binding import mock_wecom
from tests.api.test_wecom_bot_provisions import _bound, _fake
from tests.api.test_wecom_personal import PERSONAL_BOT, PERSONAL_SECRET, SENDER, bind
from tests.fakes.business_system import BASE_URL, SPEC_URL, FakeBusinessSystem, install
from tests.integration.auto_switch_helpers import account_quota, other_relay
from tests.integration.evacuate_helpers import crew
from tests.integration.test_rebalance import _log
from tests.integration.test_work_task_progress import _setup, _tool
from tests.integration.worker_helpers import seed_bot


async def add_system(db_session, key: str, **values: object) -> BusinessSystem:
    system = BusinessSystem(key=key, name=key.upper(), **values)
    db_session.add(system)
    await db_session.commit()
    return system


# ---- 换运行时 ----


@pytest.fixture
def node_agent(monkeypatch):
    async def agent(relay, cipher, operation, payload=None):
        if operation == "workspace-info":
            return {"success": True, "exists": False, "empty": True, "owned": False}
        if operation == "workspace-export":
            return {"success": True, "manifest": [], "excluded": []}
        if operation == "read-memory":
            return {"success": True, "memories": []}
        return {
            "success": True,
            "workspace_protocol": 1,
            "memory_protocol": 2,
            "memory_read": True,
            "protocol_version": 2,
            "count": 0,
        }

    for module in (workspace_transfer, memory_transfer, agent_client):
        monkeypatch.setattr(module, "call_agent", agent)


async def test_changing_only_the_directory_moves_the_workspace(cli, db_session, node_agent):  # noqa: F811
    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    where = ("bots", "switch-relay", "sales_bot", str(relay.id), "--dir", "/data/skills/moved")
    code, out, err = await cli(*where, "--as", "creator")
    assert code == 0 and "/data/skills/moved" in out, err
    code, out, err = await cli(*where, "--background", "--yes", "--as", "creator")
    assert code == 0 and "已排队切换作业" in out, err
    job = await db_session.scalar(select(tasks.Task).where(tasks.Task.kind == "relay_switch"))
    assert "/data/skills/moved" in json.dumps(job.payload)


@pytest.mark.parametrize("extra", [(), ("--json",)])
async def test_waiting_out_of_time_for_a_switch_job_is_not_a_success(
    cli,  # noqa: F811
    db_session,
    monkeypatch,
    extra,
):
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    job = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="relay_switch"))
    await db_session.commit()
    clock = SimpleNamespace(monotonic=iter(range(0, 300, 30)).__next__)
    monkeypatch.setattr(bot_extras, "time", clock)
    show = ("bots", "switch-job", "sales_bot", str(job.id), *extra, "--as", "creator")
    code, out, _ = await cli(*show)
    assert "queued" in out and code == 0  # 只看一眼：没结束不算失败
    code, out, _ = await cli(*show, "--wait", "20")
    assert "queued" in out and code == 1


async def test_failed_switch_job_exits_nonzero_with_json(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    job = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="relay_switch"))
    job.status = "cancelled"
    await db_session.commit()
    code, out, _ = await cli(
        "bots", "switch-job", "sales_bot", str(job.id), "--json", "--as", "creator"
    )
    assert json.loads(out)["status"] == "cancelled" and code == 1


async def test_rebalance_apply_json_is_only_json(cli, db_session):  # noqa: F811
    bots, claude, _ = await crew(db_session, 3)
    await add_user(db_session, "ops", "platform_admin")
    apply = ("runtimes", "rebalance", "--apply", "--yes", "--json", "--as", "ops")
    # 没有要换的员工时也是一段 JSON。
    code, out, err = await cli(*apply)
    assert code == 0, err
    assert json.loads(out) == {"items": [], "counts": {}}

    await other_relay(db_session, "node-2", "codex", used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 60))
    db_session.add_all([_log(bots[0], claude, 600), _log(bots[1], claude, 300)])
    await db_session.commit()
    code, out, err = await cli(*apply)
    assert code == 0, err
    assert json.loads(out)["counts"] == {"queued": 1}


# ---- 命令行会话 ----


async def test_long_command_keeps_the_one_hour_limit(api_settings, db_engine, db_session):
    await add_user(db_session, "ops", "platform_admin")
    async with client.connect("ops") as c:
        now = datetime.now(UTC)
        await db_session.execute(
            update(AdminSession).values(
                last_seen_at=now - timedelta(minutes=50), expires_at=now + timedelta(minutes=10)
            )
        )
        await db_session.commit()
        await c.get("/api/admin/teams")
        row = await db_session.scalar(
            select(AdminSession).execution_options(populate_existing=True)
        )
        # 还在跑的命令照常续期，但任何时候被杀掉，会话最多再留一小时。
        assert now + timedelta(minutes=50) < row.expires_at
        assert row.expires_at <= datetime.now(UTC) + timedelta(hours=1)


# ---- 任务 ----


async def test_show_lists_every_item_of_the_question(cli, db_session):  # noqa: F811
    lead, _, _, root = await _setup(db_session)
    item = {"options": ["旧口径", "新口径"], "recommended": "旧口径", "must": "his_call"}
    asked = {
        "question": "还剩几件事请定",
        "context": "背景",
        "items": [{"question": name, **item} for name in ("退货怎么算", "换货怎么算")],
    }
    await _tool(db_session, root, lead, "ask_human", asked)
    row = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    code, out, err = await cli("tasks", "show", row.code, "--as", "alice")
    assert code == 0, err
    for one in row.ask["items"]:
        assert f"{one['key']}：{one['question']}" in out
        for option in one["options"]:
            assert f"{option['key']}={option['label']}" in out
    assert out.count("旧口径（推荐）") == 2


async def test_show_keeps_the_way_back_after_i_do_it_myself(cli, db_session):  # noqa: F811
    lead, _, _, root = await _setup(db_session)
    asked = {
        "question": "改一下配置",
        "context": "背景",
        "options": ["好", "不好"],
        "must": "his_call",
    }
    await _tool(db_session, root, lead, "ask_human", asked)
    row = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    row.ask = {
        **row.ask,
        "doing": {
            "action": "把开关打开",
            "impact": "全部员工",
            "verify": "看首页",
            "rollback": "把开关关掉",
        },
    }
    await db_session.commit()
    code, out, err = await cli("tasks", "show", row.code, "--as", "alice")
    assert code == 0, err
    assert "把开关打开" in out and "怎么回滚：把开关关掉" in out


# ---- 企业微信扫码 ----


@pytest.fixture
async def alice(db_session):
    user = await add_user(db_session, "alice")
    db_session.add(
        UserIdentity(user_id=user.id, platform="wecom", platform_user_id="alice", open_id=SENDER)
    )
    await db_session.commit()
    return user


@pytest.mark.parametrize("extra", [(), ("--json",)])
async def test_rescan_that_failed_exits_nonzero(
    cli,  # noqa: F811
    db_session,
    app,
    alice,
    monkeypatch,
    extra,
):
    monkeypatch.setattr(binding, "POLL_SECONDS", 0)
    fake = _fake(monkeypatch)
    fake.results = [_bound(PERSONAL_BOT, PERSONAL_SECRET)]
    await bind(db_session, app, alice)
    with respx.mock(assert_all_called=False) as mock:
        mock_wecom(mock, authorizer="wo-someone-else-0000000000000000000")
        code, out, err = await cli("me", "wecom-scan", *extra, "--as", "alice")
    assert "failed" in out, err
    assert code == 1


@pytest.mark.parametrize("extra", [(), ("--no-wait",)])
async def test_missing_qr_code_is_reported(cli, alice, monkeypatch, extra):  # noqa: F811
    _fake(monkeypatch).generate_error = scan.ScanError("upstream_unavailable")
    code, out, err = await cli("me", "wecom-scan", *extra, "--as", "alice")
    assert code == 1 and "二维码没有生成" in err
    assert "None" not in out + err


# ---- 业务系统、技能 ----


async def test_the_suggested_way_back_to_a_named_list_works(cli, db_session):  # noqa: F811
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "ops", "platform_admin")
    system = await add_system(db_session, "crm", allowed_bot_ids=None)
    code, _, err = await cli("systems", "disallow", "crm", "sales_bot", "--as", "ops")
    assert code == 1 and "systems allow crm" in err and "--yes" in err
    # 会收回其他员工的使用权，没确认不动。
    code, _, err = await cli("systems", "allow", "crm", "sales_bot", "--as", "ops")
    assert code == 1 and "--yes" in err
    await db_session.refresh(system)
    assert system.allowed_bot_ids is None
    code, _, err = await cli("systems", "allow", "crm", "sales_bot", "--yes", "--as", "ops")
    assert code == 0, err
    await db_session.refresh(system)
    assert system.allowed_bot_ids == [bot.id]


async def test_mcp_config_file_is_never_dropped_silently(cli, db_session, tmp_path):  # noqa: F811
    await add_user(db_session, "ops", "platform_admin")
    db_session.add(
        SkillSource(key="tools", label="工具", git_url="https://github.com/example/skills.git")
    )
    await db_session.commit()
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"type": "http", "url": "https://tools.example.com/mcp"}))
    create = ("skills", "create", "design", "--source", "tools", "--mcp-config-file", str(config))
    code, _, err = await cli(*create, "--install-type", "git", "--as", "ops")
    assert code == 1 and "--install-type mcp" in err
    code, _, err = await cli(*create, "--as", "ops")
    assert code == 0, err
    skill = await db_session.scalar(select(Skill))
    assert skill.install_type == "mcp" and skill.mcp_config_enc


@pytest.mark.parametrize("extra", [(), ("--json",)])
async def test_refresh_that_fetched_nothing_exits_nonzero(cli, db_session, monkeypatch, extra):  # noqa: F811
    await add_user(db_session, "ops", "platform_admin")
    fake = FakeBusinessSystem()
    install(monkeypatch, fake)
    await add_system(db_session, "stock", base_url=BASE_URL, openapi_url=SPEC_URL)
    refresh = ("systems", "refresh", "stock", *extra, "--as", "ops")
    code, _, err = await cli(*refresh)
    assert code == 0, err
    fake.spec_override = httpx.Response(500)
    code, out, _ = await cli(*refresh)
    assert "http_500" in out and code == 1


@pytest.mark.parametrize("extra", [(), ("--json",)])
async def test_failed_access_test_exits_nonzero(cli, db_session, monkeypatch, extra):  # noqa: F811
    await add_user(db_session, "ops", "platform_admin")
    await add_system(db_session, "crm", base_url="https://crm.example.com")
    reply = httpx.MockTransport(lambda _: httpx.Response(302, headers={"Location": "/login"}))
    monkeypatch.setattr(
        infra_system_test, "make_http", lambda url: httpx.AsyncClient(transport=reply)
    )
    code, _, _ = await cli("systems", "test", "crm", *extra, "--as", "ops")
    assert code == 1
