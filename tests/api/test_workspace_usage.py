"""工作目录的占用上报、换机提醒，以及旧副本的管理接口与命令。"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.cli import main
from coreman.core.bots import stale_copies, workspace_usage
from coreman.core.db.models import AuditLog, User, WorkspaceCopy, WorkspaceUsage, WorkTask
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.api.test_admin_cli import add_user
from tests.fakes.runtime_node import add_node_relay, attach_node
from tests.integration.worker_helpers import seed_bot

TOKEN = "synthetic-instance-token-0123456789"
REPORT = "/api/infra/workspaces/usage"
GB = 1024**3


def measured(directory: str, **over) -> dict:
    return {
        "working_dir": directory,
        "bytes": 3 * GB,
        "files": 1200,
        "parts": {"git": GB, "worktrees": GB, "deps": GB, "caches": 0, "tmp": 0, "other": 0},
        "transfer_files": 900,
        "transfer_bytes": GB,
        "worktrees": {"count": 2, "stale": 0, "stale_bytes": 0, "items": []},
        "partial": False,
        "disk": {"total": 500 * GB, "free": 100 * GB},
        **over,
    }


async def prepare(db_session):
    bot, relay, cipher = await seed_bot(db_session)
    relay.agent_token_enc = cipher.encrypt(TOKEN, "relay_servers.agent_token_enc")
    await db_session.commit()
    return bot, relay, {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_node_reports_usage_for_its_own_employees_only(client, db_session):
    bot, relay, headers = await prepare(db_session)
    body = {
        "server_id": str(relay.id),
        "workspaces": [measured(bot.working_dir), measured("/data/skills/not-assigned")],
    }
    # 只认实例令牌。
    assert (await client.post(REPORT, json=body)).status_code in (401, 403)
    wrong = {"Authorization": "Bearer " + "x" * 40}
    assert (await client.post(REPORT, json=body, headers=wrong)).status_code in (401, 403, 404)

    response = await client.post(REPORT, json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"stored": 1}
    (row,) = list(await db_session.scalars(select(WorkspaceUsage)))
    assert (row.bot_id, row.working_dir) == (bot.id, bot.working_dir)
    assert row.usage["transfer_files"] == 900 and "working_dir" not in row.usage

    # 再报一次覆盖上一次。
    body["workspaces"] = [measured(bot.working_dir, files=5)]
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 200
    await db_session.refresh(row)
    assert row.usage["files"] == 5


async def test_report_rejects_malformed_numbers(client, db_session):
    bot, relay, headers = await prepare(db_session)
    body = {"server_id": str(relay.id), "workspaces": [measured(bot.working_dir, bytes=-1)]}
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 422
    body = {"server_id": str(relay.id), "workspaces": [measured("relative/path")]}
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 422


async def test_node_asks_which_tasks_are_closed(client, db_session):
    _, relay, headers = await prepare(db_session)
    closed_at = utcnow() - timedelta(days=5)
    tasks = [
        WorkTask(title="done", status="done", closed_at=closed_at),
        WorkTask(title="cancelled", status="cancelled", closed_at=closed_at),
        WorkTask(title="running", status="in_progress"),
    ]
    db_session.add_all(tasks)
    await db_session.commit()
    done, cancelled, running = (int(task.code.removeprefix("T-")) for task in tasks)
    url = "/api/infra/workspaces/closed-tasks"
    body = {"server_id": str(relay.id), "numbers": [done, cancelled, running, 10**9]}
    # 只认实例令牌。
    assert (await client.post(url, json=body)).status_code in (401, 403)

    response = await client.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text
    # 还开着的、没有这个号的不在里面。
    assert response.json()["data"]["closed"] == {
        str(done): closed_at.timestamp(),
        str(cancelled): closed_at.timestamp(),
    }
    too_many = {"server_id": str(relay.id), "numbers": list(range(501))}
    assert (await client.post(url, json=too_many, headers=headers)).status_code == 422


def test_warnings_follow_the_switch_limits():
    limits = workspace_usage.LIMITS
    assert workspace_usage.warnings({"transfer_files": 10, "transfer_bytes": 10}) == []
    near = {"transfer_files": int(limits["relay"]["files"] * 0.9), "transfer_bytes": 1}
    assert workspace_usage.warnings(near) == ["near_relay"]
    over = {"transfer_files": 1, "transfer_bytes": limits["relay"]["bytes"] + 1}
    assert workspace_usage.warnings(over) == ["over_relay"]
    huge = {"transfer_files": limits["direct"]["files"] + 1, "transfer_bytes": 1}
    assert workspace_usage.warnings(huge) == ["over_direct"]
    mixed = {**over, "worktrees": {"stale": 3}, "partial": True}
    assert workspace_usage.warnings(mixed) == ["over_relay", "stale_worktrees", "partial"]


async def test_bot_admin_sees_usage_warnings_and_old_copies(client, db_session):
    bot, relay, headers = await prepare(db_session)
    other = await add_node_relay(db_session, name="other")
    await stale_copies.register(
        db_session, bot_id=bot.id, relay=other, working_dir="/data/skills/old", now=utcnow()
    )
    await db_session.commit()
    body = {
        "server_id": str(relay.id),
        "workspaces": [measured(bot.working_dir, transfer_bytes=5 * GB)],
    }
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 200
    url = f"/api/admin/bots/{bot.id}/workspace/usage"

    await login_as(client, db_session, role="member")
    assert (await client.get(url)).status_code == 403

    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    data = (await client.get(url)).json()["data"]
    assert data["usage"]["warnings"] == ["over_relay"]
    assert data["usage"]["usage"]["disk"]["free"] == 100 * GB
    assert data["limits"]["relay"]["files"] == 50000
    (copy,) = data["copies"]
    assert (copy["working_dir"], copy["stage"], copy["next_step"]) == (
        "/data/skills/old",
        "full",
        "slim",
    )
    # 运行时给人看的名字是「节点名 / 类型」，不是实例行里的节点 id。
    assert copy["relay_name"] == "other / claude"

    # 换走之后旧的测量不再算数。
    bot.working_dir = "/data/skills/moved"
    await db_session.commit()
    assert (await client.get(url)).json()["data"]["usage"] is None


async def test_strays_become_found_copies_and_need_confirmation(client, db_session):
    bot, relay, headers = await prepare(db_session)
    stray = "/data/skills/left-behind"
    body = {
        "server_id": str(relay.id),
        "strays": [{"working_dir": stray, "bot_id": str(bot.id), "bytes": 7 * GB}],
    }
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 200
    # 只报占用、不带 strays 的请求不动旧副本的登记。
    quiet = {"server_id": str(relay.id), "workspaces": []}
    assert (await client.post(REPORT, json=quiet, headers=headers)).status_code == 200

    await login_as(client, db_session, role="team_lead")
    assert (await client.get("/api/admin/workspace-copies")).status_code == 403
    assert (await client.get("/api/admin/workspace-usage")).status_code == 403
    await login_as(client, db_session, role="ai_committee")
    assert (await client.get("/api/admin/workspace-copies")).status_code == 200
    assert (await client.get("/api/admin/workspace-usage")).status_code == 200
    admin = await login_as(client, db_session, role="platform_admin")
    data = (await client.get("/api/admin/workspace-copies")).json()["data"]
    (item,) = data["items"]
    assert (item["stage"], item["source"], item["size_bytes"]) == ("found", "node", 7 * GB)
    assert item["next_step"] is None and data["enabled"] is True
    assert (data["slim_after_days"], data["remove_after_days"]) == (7, 30)

    future = (utcnow() + timedelta(days=1)).isoformat()
    url = f"/api/admin/workspace-copies/{item['id']}"
    assert (await client.post(url + "/confirm", json={"left_at": future})).status_code == 422
    left = utcnow() - timedelta(days=10)
    response = await client.post(url + "/confirm", json={"left_at": left.isoformat()})
    assert response.status_code == 200, response.text
    row = await db_session.scalar(select(WorkspaceCopy).execution_options(populate_existing=True))
    assert row.stage == "full" and row.left_at == left and row.next_attempt_at is not None
    audit = await db_session.scalar(
        select(AuditLog).where(AuditLog.action == "workspace_copy.confirm")
    )
    assert audit.actor_id == admin.id and audit.diff["working_dir"] == stray

    assert (await client.delete(url)).status_code == 200
    assert (await client.delete(url)).status_code == 404
    assert list(await db_session.scalars(select(WorkspaceCopy))) == []


async def test_a_directory_in_use_cannot_be_confirmed(client, db_session):
    bot, relay, _ = await prepare(db_session)
    row = WorkspaceCopy(
        bot_id=bot.id,
        relay_server_id=relay.id,
        working_dir=bot.working_dir,
        stage="found",
        source="node",
    )
    db_session.add(row)
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    response = await client.post(f"/api/admin/workspace-copies/{row.id}/confirm", json={})
    assert response.status_code == 409 and "在用" in response.json()["message"]


async def test_commands(cli, client, db_session):
    bot, relay, headers = await prepare(db_session)
    node = await attach_node(db_session, relay)
    node.name = "office-mac"
    await add_user(db_session, "ops", "platform_admin")
    body = {
        "server_id": str(relay.id),
        "workspaces": [
            measured(
                bot.working_dir,
                transfer_bytes=5 * GB,
                worktrees={
                    "count": 3,
                    "stale": 1,
                    "stale_bytes": GB,
                    "items": [{"name": "session-1", "idle_days": 20, "bytes": GB}],
                },
            )
        ],
        "strays": [{"working_dir": "/data/skills/left", "bot_id": str(bot.id), "bytes": 2 * GB}],
    }
    assert (await client.post(REPORT, json=body, headers=headers)).status_code == 200
    await login_as(client, db_session, role="platform_admin")
    (item,) = (await client.get("/api/admin/workspace-usage")).json()["data"]["items"]
    assert item["relay_name"] == f"office-mac / {relay.model_provider}"

    code, out, err = await cli("bots", "workspace-usage", "sales_bot", "--as", "creator")
    assert code == 0, err
    assert "3.0 GB" in out and "会话 worktree" in out and "session-1" in out
    assert "超过经平台中转的换机上限" in out and "/data/skills/left" in out and "待确认" in out

    code, out, err = await cli("runtimes", "workspace-usage", "--as", "ops")
    assert code == 0, err
    assert "sales_bot" in out and "超中转上限" in out and "有久置 worktree" in out
    code, _, err = await cli("runtimes", "workspace-usage", "--as", "creator")
    assert code == 1 and err.strip()

    code, out, err = await cli("runtimes", "workspace-copies", "--as", "ops")
    assert code == 0, err
    assert "/data/skills/left" in out and "等确认" in out and "2.0 GB" in out
    row = await db_session.scalar(select(WorkspaceCopy))
    short = str(row.id)[:8]
    code, _, err = await cli("runtimes", "workspace-copy-confirm", short, "--as", "ops")
    assert code == 1 and "--yes" in err
    code, out, err = await cli(
        "runtimes",
        "workspace-copy-confirm",
        short,
        "--left-at",
        "2026-01-01T00:00:00Z",
        "--yes",
        "--as",
        "ops",
    )
    assert code == 0, err
    await db_session.refresh(row)
    assert row.stage == "full" and row.left_at.year == 2026
    code, out, err = await cli("runtimes", "workspace-copy-drop", short, "--as", "ops")
    assert code == 0 and "已撤掉登记" in out, err
    assert list(await db_session.scalars(select(WorkspaceCopy))) == []


async def test_alerts_follow_the_latest_measurement(client, db_session):
    from coreman.core.db.models import AlertState
    from coreman.core.observability.alerts import tick

    bot, relay, headers = await prepare(db_session)

    async def firing() -> set[str]:
        await tick(db_session, utcnow())
        await db_session.commit()
        rows = await db_session.scalars(
            select(AlertState.key)
            .where(AlertState.firing, AlertState.key.like("workspace:%"))
            .execution_options(populate_existing=True)
        )
        return set(rows)

    async def report(**over) -> None:
        body = {"server_id": str(relay.id), "workspaces": [measured(bot.working_dir, **over)]}
        assert (await client.post(REPORT, json=body, headers=headers)).status_code == 200

    await report()
    assert await firing() == set()
    await report(transfer_files=60000, disk={"total": 100 * GB, "free": 5 * GB})
    assert await firing() == {"workspace:oversize", "workspace:disk"}
    # 清理之后的下一次上报自动恢复。
    await report()
    assert await firing() == set()
