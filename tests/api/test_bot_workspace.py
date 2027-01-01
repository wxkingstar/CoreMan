from unittest.mock import AsyncMock

import pytest

from coreman.api.routers import bot_workspace
from coreman.core.db.models import Bot, Task, User
from coreman.core.relay.agent_client import AgentError
from tests.api.conftest import login_as
from tests.fakes.runtime_node import add_node_relay


async def setup(client, session):
    user = await login_as(client, session)
    relay = await add_node_relay(session)
    bot = Bot(
        bot_key="workspace-test",
        name="工作文件",
        platform="wecom",
        created_by=user.id,
        relay_server_id=relay.id,
        model="claude-sonnet-4-6",
        working_dir="/home/ai/workspace-test",
        credentials_enc="unused",
    )
    session.add(bot)
    await session.commit()
    return bot, f"/api/admin/bots/{bot.id}/workspace"


@pytest.fixture
def agent(monkeypatch):
    mock = AsyncMock(return_value={"success": True, "workspace_protocol": 1, "files": []})
    monkeypatch.setattr(bot_workspace, "call_agent", mock)
    return mock


async def test_employee_admin_only_even_platform_admin(client, db_session, agent):
    bot, url = await setup(client, db_session)
    assert (await client.get(url)).status_code == 200
    await login_as(client, db_session, role="platform_admin")
    assert (await client.get(url)).status_code == 403
    assert (await client.get(url + "/files")).status_code == 403
    agent.assert_not_called()


async def test_trusted_directory_and_safe_unavailable_error(client, db_session, agent):
    bot, url = await setup(client, db_session)
    result = await client.get(url + "/files", params={"path": "docs"})
    assert result.status_code == 200
    assert agent.call_args.args[3] == {
        "path": "docs",
        "working_dir": bot.working_dir,
        "bot_id": str(bot.id),
    }
    agent.side_effect = AgentError("secret-token stderr")
    result = await client.get(url + "/files")
    assert result.status_code == 502
    assert "secret-token" not in result.text


async def test_old_runtime_upgrade_and_no_relay(client, db_session, agent):
    bot, url = await setup(client, db_session)
    agent.return_value = {"success": True}
    result = await client.get(url + "/files")
    assert result.status_code == 409
    assert "升级" in result.text
    bot.relay_server_id = None
    await db_session.commit()
    assert (await client.get(url + "/files")).status_code == 409


async def test_hash_conflict_is_reported_without_runtime_detail(client, db_session, agent):
    _, url = await setup(client, db_session)
    agent.side_effect = [
        {"success": True, "workspace_protocol": 1},
        AgentError("private file content", code="conflict"),
    ]
    result = await client.put(
        url + "/file", json={"path": "AGENTS.md", "content": "new", "expected_hash": "a" * 64}
    )
    assert result.status_code == 409
    # 专用业务码：页面靠它和「员工正忙、目录未就绪」这些 409 区分，只有这一种要求重新打开文件。
    assert result.json()["code"] == 40901
    assert "private file content" not in result.text


async def test_initialize_failure_persists_and_retry_recovers(client, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer

    bot, url = await setup(client, db_session)
    mock = AsyncMock(side_effect=AgentError("Agent 未完成操作，请查看该实例状态"))
    monkeypatch.setattr(workspace_transfer, "call_agent", mock)
    failed = await client.post(url + "/initialize")
    assert failed.status_code == 502
    state = (await client.get(url)).json()["data"]
    assert state["state"] == "failed"
    mock.side_effect = None
    mock.return_value = {"success": True, "workspace_protocol": 1}
    recovered = await client.post(url + "/initialize")
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["data"]["state"] == "ready"
    assert recovered.json()["data"]["error"] is None


async def test_queued_install_does_not_deadlock_initialize_of_unready_workspace(
    client, db_session, monkeypatch
):
    """未就绪员工上排队、从未认领的安装不拦「初始化 / 重试」：初始化成功后这条安装照常被认领。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.bus import tasks
    from coreman.core.db.models import ProcessInstance
    from coreman.core.timeutils import utcnow

    bot, url = await setup(client, db_session)
    bot.workspace_state = "failed"
    install = Task(bot_id=bot.id, kind="skill_install", payload={})
    now = utcnow()
    db_session.add_all(
        [
            install,
            ProcessInstance(
                id="worker:install",
                service="worker",
                version="t",
                started_at=now,
                heartbeat_at=now,
                capacity=1,
            ),
        ]
    )
    await db_session.commit()
    monkeypatch.setattr(
        workspace_transfer,
        "call_agent",
        AsyncMock(return_value={"success": True, "workspace_protocol": 1, "initialized": True}),
    )
    response = await client.post(url + "/initialize")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["state"] == "ready"
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker:install")
    assert claimed is not None and claimed.id == install.id


@pytest.mark.parametrize(
    "state,status,attempts",
    [("ready", "queued", 0), ("failed", "queued", 1), ("failed", "claimed", 1)],
)
async def test_install_that_may_run_still_blocks_workspace_operations(
    client, db_session, state, status, attempts
):
    """就绪员工排队中的安装马上会跑；认领过的安装可能已在节点上执行：这些仍要等。"""
    from coreman.core.errors import ApiError
    from coreman.core.knowledge import memory_transfer

    bot, _ = await setup(client, db_session)
    bot.workspace_state = state
    db_session.add(
        Task(bot_id=bot.id, kind="skill_install", payload={}, status=status, attempts=attempts)
    )
    await db_session.commit()
    with pytest.raises(ApiError) as raised:
        await memory_transfer.ensure_idle(db_session, bot)
    assert raised.value.status_code == 409
    assert "（技能安装 1 个）" in raised.value.message


async def test_busy_reason_lists_running_tasks(client, db_session):
    """换机被正在跑的任务挡下时，原因里写明是哪些任务、各几个。"""
    from coreman.core.errors import ApiError
    from coreman.core.knowledge import memory_transfer

    bot, _ = await setup(client, db_session)
    for kind in ("chat", "chat", "cron_run", "command"):
        db_session.add(Task(bot_id=bot.id, kind=kind, payload={}, status="running"))
    db_session.add(Task(bot_id=bot.id, kind="relay_switch", payload={}, status="running"))
    await db_session.commit()
    with pytest.raises(ApiError) as raised:
        await memory_transfer.ensure_idle(db_session, bot)
    assert raised.value.message == (
        "机器人还有任务在执行（对话 2 个、定时任务 1 个、其他任务 1 个），"
        "请等它们结束或先停止，再迁移工作目录与记忆"
    )


@pytest.mark.parametrize("status", ["claimed", "running"])
async def test_active_tasks_block_write_but_not_read(client, db_session, agent, status):
    bot, url = await setup(client, db_session)
    db_session.add(Task(bot_id=bot.id, kind="chat", payload={}, status=status))
    await db_session.commit()
    result = await client.put(
        url + "/file", json={"path": "AGENTS.md", "content": "new", "expected_hash": "a" * 64}
    )
    assert result.status_code == 409
    agent.assert_not_called()
    assert (await client.get(url + "/file", params={"path": "AGENTS.md"})).status_code == 200


@pytest.mark.parametrize("state", ["migrating", "initializing", "busy", "pending"])
async def test_operation_state_blocks_write(client, db_session, agent, state):
    bot, url = await setup(client, db_session)
    bot.workspace_state = state
    await db_session.commit()
    result = await client.put(
        url + "/file", json={"path": "AGENTS.md", "content": "new", "expected_hash": "a" * 64}
    )
    assert result.status_code == 409
    agent.assert_not_called()


async def test_failed_workspace_allows_instruction_repair(client, db_session, agent):
    bot, url = await setup(client, db_session)
    bot.workspace_state = "failed"
    await db_session.commit()
    assert (
        await client.put(
            url + "/file",
            json={"path": "CLAUDE.md", "content": "merged", "expected_hash": "a" * 64},
        )
    ).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        ".relay_uploads",
        ".relay_uploads/s1/a.png",
        "./.Relay_Uploads/s1/a.png",
        "docs/../.relay_uploads/s1",
    ],
)
async def test_files_people_sent_in_chat_are_not_served(client, db_session, agent, path):
    _, url = await setup(client, db_session)
    for target in ("/files", "/file", "/git/diff"):
        assert (await client.get(url + target, params={"path": path})).status_code == 403
    body = {"path": path, "content": "x", "expected_hash": None}
    assert (await client.put(url + "/file", json=body)).status_code == 403
    agent.assert_not_called()


async def test_the_folder_of_chat_files_is_not_listed(client, db_session, agent):
    _, url = await setup(client, db_session)
    entries = [
        {"name": ".relay_uploads", "path": ".relay_uploads", "type": "directory", "size": 1},
        {"name": "a.md", "path": "a.md", "type": "file", "size": 1},
    ]
    agent.return_value = {"workspace_protocol": 1, "entries": entries, "truncated": False}
    listed = (await client.get(url + "/files")).json()["data"]
    assert [e["path"] for e in listed["entries"]] == ["a.md"] and listed["truncated"] is False
    files = [{"path": ".relay_uploads/", "status": "??"}, {"path": "a.md", "status": " M"}]
    agent.return_value = {"workspace_protocol": 1, "initialized": True, "files": files}
    changed = (await client.get(url + "/git/status")).json()["data"]
    assert [e["path"] for e in changed["files"]] == ["a.md"]


async def test_git_view_is_read_only(client, db_session, agent):
    bot, url = await setup(client, db_session)
    agent.return_value = {"success": True, "workspace_protocol": 1, "path": "a.md", "diff": "+x"}
    result = await client.get(url + "/git/diff", params={"path": "a.md"})
    assert result.status_code == 200, result.text
    assert agent.call_args.args[2] == "workspace-git-diff"
    assert agent.call_args.args[3]["path"] == "a.md"
    # 备份与设置已去掉：提交由 AI 员工自己完成。
    assert (
        await client.put(url + "/git", json={"git_url": "https://example.com/r.git"})
    ).status_code in (404, 405)
    assert (await client.post(url + "/git/backup", json={"files": []})).status_code in (404, 405)


async def assistant_setup(client, session):
    from tests.integration.assistant_helpers import into_assistant

    bot, url = await setup(client, session)
    owner = await session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(session, bot, owner)
    return bot, url


async def test_assistant_workspace_files_and_git_are_refused(client, db_session, agent):
    """文件读写与 Git 查看由守护进程在沙箱外执行，会照办助理目录里的链接、Git 配置：一律拒绝。"""
    bot, url = await assistant_setup(client, db_session)
    # 只读数据库的状态查询不碰节点，照常可用。
    assert (await client.get(url)).status_code == 200
    for result in (
        await client.get(url + "/files"),
        await client.get(url + "/file", params={"path": "AGENTS.md"}),
        await client.put(
            url + "/file",
            json={"path": "AGENTS.md", "content": "x", "expected_hash": None},
        ),
        await client.get(url + "/git/status"),
        await client.get(url + "/git/diff", params={"path": "AGENTS.md"}),
    ):
        assert result.status_code == 422, result.text
        assert "个人助理暂不支持" in result.text
    agent.assert_not_called()


async def test_assistant_initialize_only_on_a_missing_directory(client, db_session, monkeypatch):
    """开通时目录还不存在，初始化照常；目录已在（里面可能有助理写的东西）就不在沙箱外重跑初始化。"""
    from coreman.core.bots import workspace_transfer

    bot, url = await assistant_setup(client, db_session)
    info = {"success": True, "exists": True, "empty": False, "owned": True, "marked": True}

    async def node(relay, cipher, operation, payload=None):
        calls.append(operation)
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        if operation == "workspace-info":
            return info
        return {"success": True, "initialized": True}

    calls: list[str] = []
    monkeypatch.setattr(workspace_transfer, "call_agent", node)
    refused = await client.post(url + "/initialize")
    assert refused.status_code == 422 and "个人助理暂不支持" in refused.text, refused.text
    assert "workspace-init" not in calls
    # 拒绝不改工作目录状态：就绪的助理照常干活。
    assert (await client.get(url)).json()["data"]["state"] == "ready"

    calls.clear()
    info.update(exists=False, empty=True, owned=False, marked=False)
    created = await client.post(url + "/initialize")
    assert created.status_code == 200, created.text
    assert calls == ["workspace-info", "ping", "workspace-init"]
    assert created.json()["data"]["state"] == "ready"


@pytest.mark.parametrize("state", ["provisioning", "deprovisioning", "deprovisioned", None])
async def test_assistant_not_active_cannot_initialize(client, db_session, monkeypatch, state):
    """没开通好或已停用的助理不能初始化工作目录：否则节点上会多出一个没人会删的目录。"""
    from coreman.core.bots import workspace_transfer

    bot, url = await assistant_setup(client, db_session)
    bot.assistant_state = state
    await db_session.commit()
    calls: list[str] = []

    async def node(relay, cipher, operation, payload=None):
        calls.append(operation)
        return {"success": True, "exists": False}

    monkeypatch.setattr(workspace_transfer, "call_agent", node)
    refused = await client.post(url + "/initialize")
    assert refused.status_code == 409, refused.text
    assert "个人助理还没开通好或已停用" in refused.text
    assert calls == []
