"""Workspace migration fences execution and retains recovered memory on failure."""

import base64
import json
import os
import tempfile
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from coreman.core.bus import tasks
from coreman.core.db.models import Memory, User
from coreman.core.knowledge import memory_transfer
from coreman.core.relay import agent_client
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """本文件用路径短的临时目录，不用 pytest 自带的那个。

    Claude Code 按工作目录的路径给会话目录起名，节点只在名字不超过 200 个字符时推算得出
    （`Agent.project_dir_for`），再长会话就搬不过去。pytest 自带的临时目录在系统临时目录下还有
    三四层（用户、第几次运行、并行时的 `popen-gwN`、用例名）：系统临时目录本身就长的机器上，
    开发模式 worktree 这类路径并行跑时会超出这个长度。
    """
    with tempfile.TemporaryDirectory(prefix="cm-") as raw:
        yield Path(raw).resolve()


async def test_pending_workspace_is_not_claimed(db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state = "pending"
    await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    await db_session.commit()
    assert await tasks.claim(db_session, lane="normal", instance_id="test") is None


async def test_migration_retains_collected_memory_when_copy_fails(client, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    original_id = old.id

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {
                "success": True,
                "memory_protocol": 2,
                "memory_read": True,
                "workspace_protocol": 1,
            }
        if operation == "workspace-info":
            return {"success": True, "exists": False, "empty": True, "owned": False}
        if operation == "read-memory":
            return {
                "success": True,
                "memories": [
                    {
                        "working_dir": bot.working_dir,
                        "file_name": "new.md",
                        "content": "latest memory",
                        "file_mtime": (utcnow() - timedelta(seconds=1)).timestamp(),
                    }
                ],
            }
        if operation == "workspace-export":
            raise workspace_transfer.AgentError("source interrupted")
        raise AssertionError(operation)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 502, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == original_id
    assert bot.workspace_state == "ready"
    assert bot.memory_snapshot_at is not None
    memory = await db_session.scalar(select(Memory).where(Memory.bot_id == bot.id))
    assert memory.content == "latest memory"


async def test_switch_into_nonempty_unknown_directory_rejected(client, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer

    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        assert operation == "workspace-info"
        return {"success": True, "exists": True, "empty": False, "owned": False}

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "existing"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 409, response.text


async def test_switch_into_directory_marked_by_another_bot_rejected(
    client, db_session, monkeypatch
):
    from coreman.core.bots import workspace_transfer

    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        assert operation == "workspace-info"
        return {"success": True, "exists": True, "empty": False, "owned": False, "marked": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "existing"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 409, response.text
    assert "其他员工" in response.json()["message"]


async def test_existing_mode_takes_over_unmarked_shared_directory(
    client, db_session, monkeypatch, tmp_path
):
    import os

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import RuntimeNode
    from runtime_daemon.agent import Agent, OperationError

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    src_root, dst_root = tmp_path / "source", tmp_path / "skills"
    src_root.mkdir()
    dst_root.mkdir()
    source_node = await db_session.get(RuntimeNode, old.runtime_node_id)
    source_node.workspace_root = str(src_root)
    bot.working_dir = str(src_root / bot.bot_key)
    target = await add_node_relay(db_session, name="target", workspace_root=str(dst_root))
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    agents = {
        relay.id: Agent(
            root=root,
            home=tmp_path / home,
            api_url="http://test",
            token="x" * 32,
            relay_id=str(relay.id),
        )
        for relay, root, home in [(old, src_root, "home1"), (target, dst_root, "home2")]
    }
    agents[old.id].dispatch(
        {"type": "workspace-init", "working_dir": bot.working_dir, "bot_id": str(bot.id)}
    )
    # 另一套机器人系统的目录：CLAUDE.md 为正本、AGENTS.md 链接过去，没有 CoreMan 所有权标记。
    shared = dst_root / bot.bot_key
    (shared / ".git/info").mkdir(parents=True)
    (shared / "CLAUDE.md").write_text("# 共用规则")
    (shared / "AGENTS.md").symlink_to("CLAUDE.md")
    (shared / "report.csv").write_text("a,b\n")

    async def call(relay, cipher, operation, payload=None):
        # 平台没登记的操作 call_agent 不会发出去：假节点也不能接。
        assert operation in agent_client.OPERATIONS, operation
        try:
            result = agents[relay.id].dispatch({"type": operation, **(payload or {})})
        except OperationError as exc:
            raise workspace_transfer.AgentError(str(exc)) from exc
        assert result["success"], result
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    from coreman.core.relay import agent_client

    monkeypatch.setattr(agent_client, "call_agent", call)
    preview = await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(target.id), "target_directory": str(shared)},
    )
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["exists"] and not data["owned"] and data["marked"] is False
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={
            "relay_server_id": str(target.id),
            "workspace_mode": "existing",
            "target_directory": str(shared),
        },
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.working_dir == str(shared)
    assert (shared / "CLAUDE.md").read_text() == "# 共用规则"
    assert os.readlink(shared / "AGENTS.md") == "CLAUDE.md"
    assert (shared / "report.csv").read_text() == "a,b\n"
    assert "/.coreman-workspace.json" in (shared / ".git/info/exclude").read_text()
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(shared), "bot_id": str(bot.id)}
    )
    assert info["owned"]


async def test_copy_moves_real_files_and_memory_before_binding(
    client, db_session, monkeypatch, tmp_path
):
    import os

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import RuntimeNode
    from runtime_daemon.agent import Agent, OperationError

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    src_root, dst_root = tmp_path / "source", tmp_path / "destination"
    src_root.mkdir()
    dst_root.mkdir()
    source_node = await db_session.get(RuntimeNode, old.runtime_node_id)
    source_node.workspace_root = str(src_root)
    bot.working_dir = str(src_root / bot.bot_key)
    target = await add_node_relay(db_session, name="target", workspace_root=str(dst_root))
    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.db.models import BotSkill, Skill, SkillSource

    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skill = Skill(name="query", source_id=source_row.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.append((bot.relay_server_id, [r.skill_id for r in rows], actor.id))

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    agents = {
        relay.id: Agent(
            root=root,
            home=tmp_path / home,
            api_url="http://test",
            token="x" * 32,
            relay_id=str(relay.id),
        )
        for relay, root, home in [(old, src_root, "home1"), (target, dst_root, "home2")]
    }
    source = agents[old.id]
    source.dispatch(
        {
            "type": "workspace-init",
            "working_dir": bot.working_dir,
            "bot_id": str(bot.id),
            "content": "# My employee",
        }
    )
    folder = src_root / bot.bot_key
    (folder / "report.txt").write_text("尚未提交的业务数据" * 50000)
    (folder / "empty.txt").write_text("")
    (folder / "latest.txt").symlink_to("report.txt")
    mem = source.memory_dir(bot.working_dir)
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "remember.md").write_text("记住交付日期")
    seen = []

    async def call(relay, cipher, operation, payload=None):
        seen.append(operation)
        if operation == "deploy-memory":
            await db_session.refresh(bot)
            assert bot.relay_server_id == old.id
        # 平台没登记的操作 call_agent 不会发出去：假节点也不能接。
        assert operation in agent_client.OPERATIONS, operation
        try:
            result = agents[relay.id].dispatch({"type": operation, **(payload or {})})
        except OperationError as exc:
            raise workspace_transfer.AgentError(str(exc)) from exc
        assert result["success"], result
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    destination = dst_root / bot.bot_key
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert (destination / "report.txt").read_bytes() == (folder / "report.txt").read_bytes()
    assert (destination / "empty.txt").read_bytes() == b""
    assert os.readlink(destination / "CLAUDE.md") == "AGENTS.md"
    assert os.readlink(destination / "latest.txt") == "report.txt"
    assert (
        agents[target.id].memory_dir(str(destination)) / "remember.md"
    ).read_text() == "记住交付日期"
    assert seen.index("read-memory") < seen.index("workspace-export") < seen.index("deploy-memory")
    assert folder.exists()
    # 技能不随文件迁移，绑定新实例后按原配置重装。
    assert reinstalled == [(target.id, [skill.id], bot.created_by)]


async def test_copy_replaces_occupied_target_with_git_and_newer_memory(
    client, db_session, monkeypatch, tmp_path
):
    import os
    import time

    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import BotSkill, RuntimeNode, Skill, SkillSource
    from runtime_daemon.agent import Agent, OperationError

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    src_root, dst_root = tmp_path / "source", tmp_path / "destination"
    src_root.mkdir()
    dst_root.mkdir()
    source_node = await db_session.get(RuntimeNode, old.runtime_node_id)
    source_node.workspace_root = str(src_root)
    bot.working_dir = str(src_root / bot.bot_key)
    target = await add_node_relay(db_session, name="target", workspace_root=str(dst_root))
    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skills = [Skill(name=name, source_id=source_row.id, enabled=True) for name in "abc"]
    db_session.add_all(skills)
    await db_session.flush()
    db_session.add_all(
        [
            BotSkill(bot_id=bot.id, skill_id=skills[0].id, status="installed"),
            # 之前重装失败、停在失败状态的也要重装；从没装成功的不算。
            BotSkill(bot_id=bot.id, skill_id=skills[1].id, status="failed", installed_at=utcnow()),
            BotSkill(bot_id=bot.id, skill_id=skills[2].id, status="failed"),
        ]
    )
    await db_session.commit()
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.append(sorted(r.skill_id for r in rows))

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    agents = {
        relay.id: Agent(
            root=root,
            home=tmp_path / home,
            api_url="http://test",
            token="x" * 32,
            relay_id=str(relay.id),
        )
        for relay, root, home in [(old, src_root, "home1"), (target, dst_root, "home2")]
    }
    agents[old.id].dispatch(
        {"type": "workspace-init", "working_dir": bot.working_dir, "bot_id": str(bot.id)}
    )
    folder = src_root / bot.bot_key
    (folder / "report.txt").write_text("最新的业务数据")
    (folder / ".git").mkdir()
    (folder / ".git/HEAD").write_text("ref: refs/heads/main\n")
    mem = agents[old.id].memory_dir(bot.working_dir)
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "remember.md").write_text("记住交付日期")
    # 目标是本员工以前用过的目录：留着旧文件，记忆还比源更新。
    destination = dst_root / bot.bot_key
    agents[target.id].dispatch(
        {"type": "workspace-init", "working_dir": str(destination), "bot_id": str(bot.id)}
    )
    (destination / "stale.txt").write_text("旧文件")
    stale_memory = agents[target.id].memory_dir(str(destination)) / "remember.md"
    stale_memory.parent.mkdir(parents=True, exist_ok=True)
    stale_memory.write_text("旧的目标记忆")
    later = time.time() + 60
    os.utime(stale_memory, (later, later))

    async def call(relay, cipher, operation, payload=None):
        # 平台没登记的操作 call_agent 不会发出去：假节点也不能接。
        assert operation in agent_client.OPERATIONS, operation
        try:
            result = agents[relay.id].dispatch({"type": operation, **(payload or {})})
        except OperationError as exc:
            raise workspace_transfer.AgentError(str(exc)) from exc
        assert result["success"], result
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.working_dir == str(destination)
    assert (destination / "report.txt").read_text() == "最新的业务数据"
    assert (destination / ".git/HEAD").read_text() == "ref: refs/heads/main\n"
    assert not (destination / "stale.txt").exists()
    assert stale_memory.read_text() == "记住交付日期"
    assert reinstalled == [sorted([skills[0].id, skills[1].id])]


async def test_copy_never_replaces_directory_of_another_employee(client, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer

    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1, "workspace_replace": True}
        assert operation == "workspace-info"
        return {"success": True, "exists": True, "empty": False, "owned": False, "marked": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 409, response.text
    assert "其他员工" in response.json()["message"]


async def test_copy_over_occupied_target_requires_upgraded_runtime(client, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {
                "success": True,
                "memory_protocol": 2,
                "memory_read": True,
                "workspace_protocol": 1,
            }
        if operation == "workspace-info":
            return {"success": True, "exists": True, "empty": False, "owned": True}
        if operation == "read-memory":
            return {"success": True, "memories": []}
        assert operation == "workspace-export"
        return {"success": True, "manifest": []}

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    # 旧运行时报不出 workspace_probe：分不清是不是共享盘，覆盖前就拦下。
    assert response.status_code == 409, response.text
    assert "升级两端运行时" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id


async def test_migrating_destination_reservation_blocks_overlapping_new_workspace(db_session):
    import pytest

    from coreman.core.bots.workspace import reserve_workspace
    from coreman.core.errors import ApiError

    bot, _, _ = await seed_bot(db_session)
    target = await add_node_relay(db_session, name="target", workspace_root="/home/ai")
    bot.workspace_state = "migrating"
    bot.workspace_target_relay_id = target.id
    bot.workspace_target_dir = "/home/ai/parent"
    await db_session.commit()
    with pytest.raises(ApiError, match="重叠"):
        await reserve_workspace(db_session, target.id, "/home/ai/parent/child")


async def test_model_only_switch_and_toggle_cannot_interrupt_migration(client, db_session):
    from datetime import timedelta

    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    bot.workspace_state = "migrating"
    bot.workspace_deadline = utcnow() + timedelta(minutes=30)
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    version = bot.version
    for endpoint, body in [
        ("switch-relay", {"relay_server_id": str(relay.id), "model": "claude-sonnet-5-6"}),
        ("toggle", {}),
    ]:
        response = await client.post(
            f"/api/admin/bots/{bot.id}/{endpoint}", json=body, headers={"If-Match": str(version)}
        )
        assert response.status_code == 409, response.text
    await db_session.refresh(bot)
    assert bot.version == version and bot.workspace_state == "migrating"


async def test_expired_same_runtime_directory_migration_can_retry(client, db_session, monkeypatch):
    from coreman.core.bots import switch_relay

    bot, relay, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    bot.workspace_state = "migrating"
    bot.workspace_deadline = utcnow() - timedelta(minutes=1)
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def prepared(*args, **kwargs):
        assert kwargs["directory"] == "/data/skills/recovered"
        return "transferred", False, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", prepared)
    result = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(relay.id), "target_directory": "/data/skills/recovered"},
        headers={"If-Match": str(bot.version)},
    )
    assert result.status_code == 200, result.text


async def _real_agents(
    db_session, tmp_path, monkeypatch, *, shared=False, mount=None, provider="claude"
):
    """源、目标各一个真实 Agent；平台对节点的调用直接落到它们身上。

    shared=True 时两台节点的项目主目录是同一个目录，相当于挂了同一块共享盘；再给 mount 时目标
    节点的项目主目录是指向它的另一个路径，相当于同一块盘在两台节点挂在不同路径。
    """
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import RuntimeNode
    from runtime_daemon.agent import Agent, OperationError

    model = {"codex": "codex/gpt-6.1-sol", "opencode": "opencode/demo"}.get(
        provider, "claude-sonnet-5-6"
    )
    bot, old, _ = await seed_bot(db_session, model=model)
    old.model_provider = provider
    src_root = tmp_path / "source"
    dst_root = src_root if shared else tmp_path / "destination"
    src_root.mkdir()
    dst_root.mkdir(exist_ok=True)
    if mount:
        dst_root = tmp_path / mount
        dst_root.symlink_to(src_root)
    source_node = await db_session.get(RuntimeNode, old.runtime_node_id)
    source_node.workspace_root = str(src_root)
    bot.working_dir = str(src_root / bot.bot_key)
    target = await add_node_relay(
        db_session, name="target", provider=provider, workspace_root=str(dst_root)
    )
    await db_session.commit()
    agents = {
        relay.id: Agent(
            root=root,
            home=tmp_path / home,
            api_url="http://test",
            token="x" * 32,
            relay_id=str(relay.id),
            provider=provider,
            sessions_dir=tmp_path / home / "relay-sessions",
        )
        for relay, root, home in [(old, src_root, "home1"), (target, dst_root, "home2")]
    }
    seen: list[tuple[str, dict]] = []

    async def call(relay, cipher, operation, payload=None):
        seen.append((operation, payload or {}))
        # 平台没登记的操作 call_agent 不会发出去：假节点也不能接。
        assert operation in agent_client.OPERATIONS, operation
        try:
            result = agents[relay.id].dispatch({"type": operation, **(payload or {})})
        except OperationError as exc:
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail=str(exc)
            ) from exc
        assert result["success"], result
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    agents[old.id].dispatch(
        {"type": "workspace-init", "working_dir": bot.working_dir, "bot_id": str(bot.id)}
    )
    return bot, old, target, agents, seen


def _git(cwd, *args):
    import subprocess

    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


async def test_switch_reclones_repo_and_keeps_claude_session(
    client, db_session, monkeypatch, tmp_path
):
    import runtime_daemon.agent as agent_module
    from coreman.core.chat import sessions

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    url = "https://example.com/team/app.git"
    bare, seed = tmp_path / "remote.git", tmp_path / "seed"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "app.py").write_text("print(1)\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "init")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))
    home = tmp_path / "user-home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[url "file://{bare}"]\n\tinsteadOf = {url}\n')
    monkeypatch.setenv("HOME", str(home))
    original = agent_module.run_command
    monkeypatch.setattr(
        agent_module,
        "run_command",
        lambda command, *a, **kw: original(
            [c.replace("allow=never", "allow=always") for c in command], *a, **kw
        ),
    )
    repo = tmp_path / "source" / bot.bot_key / "app"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "remote", "set-url", "origin", url)
    (repo / "app.py").write_text("print(2)\n")
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    sid = str(info.relay_session_id)
    project = agents[old.id].claude_project_dir(bot.working_dir)
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n')
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    moved = tmp_path / "destination" / bot.bot_key / "app"
    assert (moved / "app.py").read_text() == "print(2)\n"
    assert _git(moved, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD")
    operations = [op for op, _ in seen]
    assert "workspace-clone" in operations
    manifest = next(p["manifest"] for op, p in seen if op == "workspace-import" and "manifest" in p)
    assert not any(e["path"].startswith("app/.git/") for e in manifest)
    # Claude 会话文件到了新目录，会话映射原样保留：下一轮直接续聊，续不上时驱动用续接文本兜底。
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid and str(row.inherited_from) == sid


async def test_codex_session_moves_with_its_rollout(db_session, monkeypatch, tmp_path):
    from coreman.core.bots.workspace_transfer import copy_sessions
    from coreman.core.chat import sessions

    monkeypatch.delenv("CODEX_HOME", raising=False)
    bot, old, target, agents, _ = await _real_agents(
        db_session, tmp_path, monkeypatch, provider="codex"
    )
    sids = []
    for key in ("u1", "u2"):
        info = await sessions.get_or_create(
            db_session,
            bot_id=bot.id,
            session_key=key,
            backend="codex",
            ttl_hours=72,
            speaker_user_id=None,
        )
        sids.append(str(info.relay_session_id))
    await db_session.commit()
    source, thread = agents[old.id], str(uuid.uuid4())
    rollout = f"2026/10/21/rollout-2026-10-21T08-00-00-{thread}.jsonl"
    (source.codex_sessions_dir() / rollout).parent.mkdir(parents=True)
    (source.codex_sessions_dir() / rollout).write_text('{"type":"session_meta"}\n' * 100)
    (source.sessions_dir / sids[0]).mkdir(parents=True)
    (source.sessions_dir / sids[0] / "codex_thread.txt").write_text(thread)
    (source.sessions_dir / sids[0] / "codex_usage.json").write_text('{"output_tokens": 1}')
    # 第二个会话的 thread 在源机上已没有 rollout：带不过去，由调用方改为文本续接。
    (source.sessions_dir / sids[1]).mkdir(parents=True)
    (source.sessions_dir / sids[1] / "codex_thread.txt").write_text(str(uuid.uuid4()))
    target_dir = str(tmp_path / "destination" / bot.bot_key)
    agents[target.id].dispatch(
        {"type": "workspace-init", "working_dir": target_dir, "bot_id": str(bot.id)}
    )

    copied = await copy_sessions(db_session, bot, old, target, bot.working_dir, target_dir, None)

    assert copied == {uuid.UUID(sids[0])}
    moved = agents[target.id]
    assert (moved.codex_sessions_dir() / rollout).read_text() == (
        source.codex_sessions_dir() / rollout
    ).read_text()
    assert (moved.sessions_dir / sids[0] / "codex_thread.txt").read_text() == thread
    assert (moved.sessions_dir / sids[0] / "codex_usage.json").exists()


async def test_dev_mode_claude_session_moves_with_its_worktree_record(
    db_session, monkeypatch, tmp_path
):
    """开发模式的 Claude 会话记录按 worktree 路径存：目标认得 worktree 区域才带走，否则文本续接。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.chat import sessions

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    sid = str(info.relay_session_id)
    record = agents[old.id].worktree_project_dir(bot.working_dir, sid)
    record.mkdir(parents=True)
    (record / f"{sid}.jsonl").write_text('{"type":"user"}\n')
    target_dir = str(tmp_path / "destination" / bot.bot_key)
    agents[target.id].dispatch(
        {"type": "workspace-init", "working_dir": target_dir, "bot_id": str(bot.id)}
    )
    real = workspace_transfer.call_agent

    async def legacy(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id:
            result = {k: v for k, v in result.items() if k != "session_worktree"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", legacy)
    copied = await workspace_transfer.copy_sessions(
        db_session, bot, old, target, bot.working_dir, target_dir, None
    )
    assert copied == set()
    monkeypatch.setattr(workspace_transfer, "call_agent", real)

    copied = await workspace_transfer.copy_sessions(
        db_session, bot, old, target, bot.working_dir, target_dir, None
    )

    assert copied == {info.relay_session_id}
    moved = agents[target.id].worktree_project_dir(target_dir, sid)
    assert (moved / f"{sid}.jsonl").read_text() == '{"type":"user"}\n'
    exports = [p for op, p in seen if op == "session-export"]
    assert [p["worktree"] for p in exports] == [False, True]


async def test_codex_sessions_stay_text_carried_with_old_runtime(db_session, monkeypatch, tmp_path):
    from coreman.core.bots import workspace_transfer
    from coreman.core.chat import sessions

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, provider="codex"
    )
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    real = workspace_transfer.call_agent

    async def legacy(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id:
            result = {k: v for k, v in result.items() if k != "session_transfer_codex"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", legacy)
    copied = await workspace_transfer.copy_sessions(
        db_session, bot, old, target, bot.working_dir, bot.working_dir, None
    )
    assert copied == set()
    assert "session-export" not in [op for op, _ in seen]


async def test_switch_falls_back_to_full_copy_when_clone_fails(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    repo = tmp_path / "source" / bot.bot_key / "app"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "app.py").write_text("print(1)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "remote", "add", "origin", "https://example.com/team/unreachable.git")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    moved = tmp_path / "destination" / bot.bot_key / "app"
    assert _git(moved, "rev-parse", "HEAD") == _git(repo, "rev-parse", "HEAD")
    exports = [p for op, p in seen if op == "workspace-export"]
    assert exports[-1]["expand"] == ["app"]


@pytest.mark.parametrize("raw_reads", [True, False])
async def test_large_text_file_reads_stay_under_response_limit(
    client, db_session, monkeypatch, tmp_path, raw_reads
):
    """2MB 左右的中文文本：新运行时整块读、不附原文；旧运行时附原文，平台改按 512KB 读。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    text = "研发" * (1900 * 1024 // 6)
    (tmp_path / "source" / bot.bot_key / "notes.md").write_text(text)
    real = workspace_transfer.call_agent
    sizes: list[int] = []

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if relay.id == old.id and operation == "ping":
            # 只测逐个文件复制这条路：关掉整包传输；旧运行时也不报 workspace_read_raw。
            dropped = {"workspace_pack"} if raw_reads else {"workspace_pack", "workspace_read_raw"}
            result = {k: v for k, v in result.items() if k not in dropped}
        if relay.id == old.id and operation == "workspace-read":
            if not raw_reads:  # 旧运行时：能按 UTF-8 解码的块附原文
                raw = base64.b64decode(result["data"])
                try:
                    result = {**result, "content": raw.decode("utf-8")}
                except UnicodeDecodeError:
                    pass
            sizes.append(len(json.dumps(result).encode()))
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    assert (tmp_path / "destination" / bot.bot_key / "notes.md").read_text() == text
    assert sizes and max(sizes) < 4 * 1024 * 1024
    lengths = [p["length"] for op, p in seen if op == "workspace-read"]
    assert max(lengths) == (2 * 1024 * 1024 if raw_reads else 512 * 1024)


async def test_switch_failure_reports_runtime_reason(client, db_session, monkeypatch, tmp_path):
    from runtime_daemon import workspace

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(workspace, "MAX_FILES", 1)
    folder = tmp_path / "source" / bot.bot_key
    (folder / "a.txt").write_text("a")
    (folder / "b.txt").write_text("b")
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 502, response.text
    assert "超过迁移上限" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and "超过迁移上限" in bot.workspace_error


async def _claim(db_session):
    from coreman.core.db.models import ProcessInstance

    if await db_session.get(ProcessInstance, "worker:migration") is None:
        now = utcnow()
        db_session.add(
            ProcessInstance(
                id="worker:migration",
                service="worker",
                version="test",
                started_at=now,
                heartbeat_at=now,
                capacity=2,
            )
        )
        await db_session.commit()
    claimed = await tasks.claim(db_session, lane="normal", instance_id="worker:migration")
    await db_session.commit()
    return claimed


async def _failed_switch(client, db_session, monkeypatch, tmp_path):
    """真实节点上换机失败（源目录文件数超过上限），原绑定保留。"""
    from runtime_daemon import workspace

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    limit = workspace.MAX_FILES
    monkeypatch.setattr(workspace, "MAX_FILES", 1)
    folder = tmp_path / "source" / bot.bot_key
    (folder / "a.txt").write_text("a")
    (folder / "b.txt").write_text("b")
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 502, response.text
    monkeypatch.setattr(workspace, "MAX_FILES", limit)
    await db_session.refresh(bot)
    return bot, old, target


async def test_failed_migration_keeps_employee_working_on_original_runtime(
    client, db_session, monkeypatch, tmp_path
):
    """迁移失败、原绑定已保留：任务照常认领，失败原因留在工作目录面板，目标不再被预留。"""
    bot, old, _ = await _failed_switch(client, db_session, monkeypatch, tmp_path)
    assert bot.relay_server_id == old.id and bot.working_dir.startswith(str(tmp_path / "source"))
    assert bot.workspace_state == "ready"
    assert bot.workspace_phase == "迁移失败，原绑定已保留"
    assert "超过迁移上限" in bot.workspace_error
    assert bot.workspace_deadline is None and bot.workspace_operation_id is None
    assert bot.workspace_target_relay_id is None and bot.workspace_target_dir is None
    panel = (await client.get(f"/api/admin/bots/{bot.id}/workspace")).json()["data"]
    assert panel["state"] == "ready" and panel["phase"] == "迁移失败，原绑定已保留"
    assert panel["error"] == bot.workspace_error
    queued = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    await db_session.commit()
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == queued.id


async def test_retry_after_failed_migration_switches_and_clears_error(
    client, db_session, monkeypatch, tmp_path
):
    bot, _, target = await _failed_switch(client, db_session, monkeypatch, tmp_path)
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert (tmp_path / "destination" / bot.bot_key / "b.txt").read_text() == "b"
    assert bot.workspace_state == "ready"
    assert bot.workspace_error is None and bot.workspace_phase is None
    assert bot.workspace_target_relay_id is None and bot.workspace_target_dir is None
    queued = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    await db_session.commit()
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == queued.id


async def test_initialize_failure_still_fences_tasks_until_retry(client, db_session, monkeypatch):
    """初始化失败是原目录本身不可用（如工作说明冲突），和迁移失败不同：任务不认领，直到重试成功。"""
    from coreman.core.bots import workspace_transfer

    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def conflict(relay, cipher, operation, payload=None):
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        raise workspace_transfer.AgentError("Agent 未完成操作", code="instructions_conflict")

    monkeypatch.setattr(workspace_transfer, "call_agent", conflict)
    url = f"/api/admin/bots/{bot.id}/workspace/initialize"
    assert (await client.post(url)).status_code == 409
    await db_session.refresh(bot)
    assert bot.workspace_state == "failed" and "AGENTS.md" in bot.workspace_error
    queued = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    await db_session.commit()
    assert await _claim(db_session) is None

    async def merged(relay, cipher, operation, payload=None):
        return {"success": True, "workspace_protocol": 1, "initialized": True}

    monkeypatch.setattr(workspace_transfer, "call_agent", merged)
    assert (await client.post(url)).status_code == 200
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.workspace_error is None
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == queued.id


def _untransferred_files(folder):
    """换机复制不带的东西：放在共享盘上的这些文件，换机后必须原样还在。"""
    (folder / ".env").write_text("TOKEN=keep")
    (folder / "node_modules").mkdir()
    (folder / "node_modules" / "dep.js").write_text("module.exports = 1")
    (folder / ".coreman-worktrees" / "s1").mkdir(parents=True)
    (folder / ".coreman-worktrees" / "s1" / "wip.py").write_text("print(1)")
    (folder / "report.txt").write_text("业务数据")
    return [".env", "node_modules/dep.js", ".coreman-worktrees/s1/wip.py", "report.txt"]


async def test_switch_over_shared_storage_skips_copy_even_when_asked_to_copy(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    mem = agents[old.id].memory_dir(bot.working_dir)
    mem.mkdir(parents=True, exist_ok=True)
    (mem / "remember.md").write_text("记住交付日期")
    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import BotSkill, Skill, SkillSource
    from coreman.core.relay import agent_client

    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skill = Skill(name="query", source_id=source_row.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.append(rows)

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)

    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    preview = await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(target.id)},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["shared"] is True
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.working_dir == str(folder)
    assert {name: (folder / name).read_text() for name in kept} == kept
    operations = [op for op, _ in seen]
    assert "workspace-probe" in operations and "workspace-export" not in operations
    assert not list(folder.glob(".coreman-probe-*"))
    # 记忆就在共享目录里，照常回收、部署，写回的是同一份。
    assert (agents[target.id].memory_dir(bot.working_dir) / "remember.md").read_text() == (
        "记住交付日期"
    )
    # 还是同一份目录，技能代码都在：不重装，状态不变。
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert row.status == "installed" and reinstalled == []
    # 探测的结论记了下来：自动切换据此知道这两台节点是同一份目录。
    from coreman.core.relay import node_links

    assert await node_links.shared_with(db_session, old.runtime_node_id) == {target.runtime_node_id}


async def test_existing_mode_on_shared_storage_behaves_like_copy(
    client, db_session, monkeypatch, tmp_path
):
    """共享盘上选「使用已有目录」与「复制当前文件」结果一样：识别为同一份，技能不重装。"""
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.db.models import BotSkill, Skill, SkillSource

    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skill = Skill(name="query", source_id=source_row.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.append(rows)

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "existing"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    assert {name: (folder / name).read_text() for name in kept} == kept
    operations = [op for op, _ in seen]
    assert "workspace-probe" in operations and "workspace-export" not in operations
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert row.status == "installed" and reinstalled == []


async def test_existing_mode_switches_when_source_cannot_be_probed(
    client, db_session, monkeypatch, tmp_path
):
    """原运行时离线时「使用已有目录」照样能换：不复制文件，按不共享重装技能，也不记节点关系。"""
    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import BotSkill, Skill, SkillSource
    from coreman.core.relay import node_links

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skill = Skill(name="query", source_id=source_row.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    await db_session.commit()
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.append(rows)

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    real = workspace_transfer.call_agent

    async def offline_source(relay, cipher, operation, payload=None):
        if relay.id == old.id and operation in {"ping", "workspace-probe"}:
            raise workspace_transfer.AgentError("Agent 连接失败（ConnectTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", offline_source)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "existing"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert "workspace-export" not in [op for op, _ in seen]
    assert reinstalled
    assert await node_links.shared_with(db_session, old.runtime_node_id) == set()


async def test_rate_limit_switch_default_mode_skips_copy_on_shared_storage(
    db_session, monkeypatch, tmp_path
):
    """限流卡片的自动切换不带处理方式（默认复制），共享盘上同样不能复制。"""
    from coreman.core.bots.switch_relay import switch_relay

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    result = await switch_relay(
        db_session,
        bot=bot,
        target=target,
        model=None,
        actor=await db_session.get(User, bot.created_by),
        member_ids=set(),
        ip=None,
    )
    assert result.new_relay_id == target.id
    assert {name: (folder / name).read_text() for name in kept} == kept
    assert "workspace-export" not in [op for op, _ in seen]


async def test_switch_stops_when_shared_storage_cannot_be_confirmed(
    client, db_session, monkeypatch, tmp_path
):
    """探测出错不能当成不共享去复制：停下换机、保留原绑定，文件不动。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    real = workspace_transfer.call_agent

    async def flaky(relay, cipher, operation, payload=None):
        if operation == "workspace-probe" and (payload or {}).get("action") == "check":
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", flaky)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 502, response.text
    assert "无法确认目标目录是否与当前目录共享" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
    assert {name: (folder / name).read_text() for name in kept} == kept
    assert "workspace-export" not in [op for op, _ in seen]
    assert not list(folder.glob(".coreman-probe-*"))


async def test_switch_skips_copy_when_shared_storage_is_mounted_at_another_path(
    client, db_session, monkeypatch, tmp_path
):
    """同一块盘在源节点挂在 source、目标节点挂在 mnt-b：路径不同也要认出是同一份目录。"""
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True, mount="mnt-b"
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert bot.working_dir == str(tmp_path / "mnt-b" / bot.bot_key)
    assert {name: (folder / name).read_text() for name in kept} == kept
    assert "workspace-export" not in [op for op, _ in seen]
    assert not list(folder.glob(".coreman-probe-*"))


async def test_switch_skips_copy_on_shared_storage_after_marker_was_cleaned(
    client, db_session, monkeypatch, tmp_path
):
    """归属标记被 git clean -x 之类删掉后，同一份目录看起来无人认领，复制前仍要先探测。"""
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    folder = tmp_path / "source" / bot.bot_key
    kept = {name: (folder / name).read_text() for name in _untransferred_files(folder)}
    (folder / ".coreman-workspace.json").unlink()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    assert {name: (folder / name).read_text() for name in kept} == kept
    assert "workspace-export" not in [op for op, _ in seen]


async def test_shared_directory_needs_both_runtimes_and_cleans_up_on_the_source(
    db_session, monkeypatch
):
    """旧运行时不支持探测时拒绝（不能当成不共享去复制）；探测文件不管找没找到都由源节点删除。"""
    import pytest

    from coreman.core.bots import workspace_transfer
    from coreman.core.errors import ApiError

    bot, old, _ = await seed_bot(db_session)
    target = await add_node_relay(db_session, name="target")
    calls: list[tuple[str, str | None, str | None]] = []
    capable = {old.id: True, target.id: True}
    found = {"value": False}

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        side = "source" if relay.id == old.id else "target"
        calls.append((operation, payload.get("action"), side))
        if operation == "ping":
            return {"workspace_probe": 1} if capable[relay.id] else {}
        return {"found": found["value"]} if payload.get("action") == "check" else {}

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    probes = [
        ("workspace-probe", "create", "source"),
        ("workspace-probe", "check", "target"),
        ("workspace-probe", "remove", "source"),
    ]
    assert not await workspace_transfer.shared_directory(bot, old, target, "/elsewhere", None)
    assert [c for c in calls if c[0] == "workspace-probe"] == probes
    calls.clear()
    found["value"] = True
    assert await workspace_transfer.shared_directory(bot, old, target, "/elsewhere", None)
    assert [c for c in calls if c[0] == "workspace-probe"] == probes
    calls.clear()
    capable[target.id] = False
    with pytest.raises(ApiError) as caught:
        await workspace_transfer.shared_directory(bot, old, target, bot.working_dir, None)
    assert caught.value.status_code == 409 and "升级" in caught.value.message
    assert all(op == "ping" for op, _, _ in calls)


async def test_cross_node_copy_ships_one_pack_when_both_runtimes_support_it(
    client, db_session, monkeypatch, tmp_path
):
    """两端都报 workspace_pack：文件打成一个压缩包传，不再逐个文件读写，源节点的包用完即删。"""
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    folder = tmp_path / "source" / bot.bot_key
    (folder / "report.txt").write_text("数据")
    (folder / "deep" / "empty").mkdir(parents=True)
    (folder / "deep" / "empty" / "blank.txt").write_text("")
    (folder / "run.sh").write_text("#!/bin/sh\n")
    (folder / "run.sh").chmod(0o755)
    (folder / "latest").symlink_to("report.txt")
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    steps = [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]
    assert steps == [
        ("workspace-info", None),
        ("workspace-export", None),
        ("workspace-import", None),
        ("workspace-pack", "create"),
        ("workspace-pack", "read"),
        ("workspace-unpack", "write"),
        ("workspace-unpack", "extract"),
        ("workspace-pack", "remove"),
        ("workspace-finish", None),
    ]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "report.txt").read_text() == "数据"
    assert (moved / "deep" / "empty" / "blank.txt").read_text() == ""
    assert (moved / "run.sh").stat().st_mode & 0o777 == 0o755
    assert os.readlink(moved / "latest") == "report.txt"
    assert not list((tmp_path / "source").glob(".coreman-transfer-*"))
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))


async def test_ordinary_cross_node_switch_keeps_its_node_command_sequence(
    client, db_session, monkeypatch, tmp_path
):
    """目标运行时没升级（不报 workspace_pack）：跨节点复制照旧逐个文件读写，命令与顺序不变。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    (tmp_path / "source" / bot.bot_key / "report.txt").write_text("数据")
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id:
            result = {k: v for k, v in result.items() if k != "workspace_pack"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    assert [op for op, _ in seen] == [
        "ping",
        "workspace-info",
        "ping",
        "read-memory",
        "ping",
        "workspace-export",
        "workspace-import",
        "workspace-read",
        "workspace-import",
        "workspace-read",
        "workspace-import",
        "workspace-read",
        "workspace-import",
        "workspace-finish",
        "ping",
    ]


async def _pool(session, relay):
    """把实例放进助理池，所在节点在线并声明能隔离运行助理。"""
    from coreman.core.db.models import RuntimeNode
    from coreman.core.runtime_nodes.transport import now

    relay.assistant_pool = True
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capabilities = dict(node.capabilities or {})
    capabilities[relay.model_provider] = {
        **capabilities.get(relay.model_provider, {}),
        "installed": True,
        "login": "ready",
        "assistant_sandbox_v1": True,
        "assistant_extensions_v1": True,
    }
    node.capabilities, node.heartbeat_at = capabilities, now()
    # 助理专用实例上报本机指纹与系统用户（不是 root）。
    node.machine_fingerprint = node.machine_fingerprint or f"fp-{node.id.hex}"
    node.uid = node.uid or 1001
    await session.commit()


async def _assistant_agents(client, db_session, tmp_path, monkeypatch):
    """真实节点上的个人助理：源目录里有它写的文件，目标是另一台助理池节点。"""
    from tests.integration.assistant_helpers import into_assistant

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    (tmp_path / "source" / bot.bot_key / "notes.md").write_text("助理写的文件")
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    await _pool(db_session, target)
    await db_session.refresh(bot)
    seen.clear()
    await login_existing(client, db_session, owner)
    return bot, old, target, agents, seen


async def _switch(client, bot, target, query="", **body):
    return await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay{query}",
        json={"relay_server_id": str(target.id), **body},
        headers={"If-Match": str(bot.version)},
    )


async def test_assistant_switch_takes_no_directory_and_no_existing_mode(
    client, db_session, monkeypatch, tmp_path
):
    """助理换运行时只落到平台分配的默认目录：自选目录、「使用已有目录」在同实例和跨实例都拒绝。"""
    bot, old, target, _, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    elsewhere = str(tmp_path / "destination" / ".coreman-health")
    for relay in (old, target):
        for query in ("", "?background=true"):
            refused = await _switch(client, bot, relay, query, target_directory=elsewhere)
            assert refused.status_code == 422, refused.text
            assert "个人助理暂不支持" in refused.text
    refused = await _switch(client, bot, target, workspace_mode="existing")
    assert refused.status_code == 422 and "个人助理暂不支持" in refused.text, refused.text
    assert seen == []
    # 同一实例、只换模型（不带目录）照常。
    kept = await _switch(client, bot, old)
    assert kept.status_code == 200, kept.text


async def test_assistant_cross_node_switch_only_initialises_a_fresh_directory(
    client, db_session, monkeypatch, tmp_path
):
    """跨节点换机：不导出、不复制、不克隆、不迁会话与记忆，只在目标上初始化一个全新的空目录。"""
    from coreman.core.chat import sessions

    bot, old, target, _, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    sid = info.relay_session_id
    await db_session.commit()
    response = await _switch(client, bot, target)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["memory_status"] == "not_transferred"
    assert [op for op, _ in seen] == ["ping", "workspace-info", "workspace-init"]
    await db_session.refresh(bot)
    destination = tmp_path / "destination" / bot.bot_key
    assert bot.relay_server_id == target.id and bot.working_dir == str(destination)
    assert bot.workspace_state == "ready" and bot.workspace_target_relay_id is None
    assert (destination / "AGENTS.md").exists() and not (destination / "notes.md").exists()
    # 现有换机逻辑：会话文件没搬过去，relay 会话换新，首轮按原会话补上下文（平台上的转录不续用）。
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert row.relay_session_id != sid and row.inherited_from == sid


async def test_assistant_switch_into_an_existing_directory_is_refused_cleanly(
    client, db_session, monkeypatch, tmp_path
):
    """目标目录已在（比如节点上没有标记的公共目录）：拒绝，助理留在原运行时、原状态，迁移标记清掉。"""
    bot, old, target, _, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    working_dir = bot.working_dir
    planted = tmp_path / "destination" / bot.bot_key
    planted.mkdir()
    (planted / "settings.json").write_text("{}")
    response = await _switch(client, bot, target)
    assert response.status_code == 422, response.text
    assert "个人助理暂不支持" in response.text
    operations = {op for op, _ in seen}
    assert operations <= {"ping", "workspace-info", "workspace-probe"}, operations
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.working_dir == working_dir
    assert bot.workspace_state == "ready"
    assert bot.workspace_target_relay_id is None and bot.workspace_target_dir is None
    assert bot.workspace_operation_id is None
    assert (planted / "settings.json").read_text() == "{}"


async def test_assistant_rebind_on_the_same_node_leaves_the_directory_alone(
    client, db_session, monkeypatch, tmp_path
):
    """同一节点上换到另一个助理池实例：还是原来那个目录，节点上对它什么都不做。"""
    from coreman.core.db.models import RelayServer

    bot, old, _, agents, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    working_dir = bot.working_dir
    second = RelayServer(
        runtime_node_id=old.runtime_node_id,
        name="pool-two",
        model_provider="claude",
        assistant_pool=True,
    )
    db_session.add(second)
    await db_session.commit()
    agents[second.id] = agents[old.id]
    response = await _switch(client, bot, second)
    assert response.status_code == 200, response.text
    assert [op for op, _ in seen] == ["ping", "workspace-info"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == second.id and bot.working_dir == working_dir
    assert (tmp_path / "source" / bot.bot_key / "notes.md").read_text() == "助理写的文件"


async def test_assistant_not_active_cannot_switch_or_preview(
    client, db_session, monkeypatch, tmp_path
):
    """开通没完成、正在停用或已停用的助理：换运行时（当场或后台）与换机预览都拒绝，不碰节点。"""
    bot, old, target, _, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    working_dir = bot.working_dir
    for state in ("deprovisioned", "deprovisioning", "provisioning"):
        bot.assistant_state = state
        await db_session.commit()
        await db_session.refresh(bot)
        for query in ("", "?background=true"):
            refused = await _switch(client, bot, target, query)
            assert refused.status_code == 409, refused.text
            assert "不能换运行时" in refused.text
        preview = await client.post(
            f"/api/admin/bots/{bot.id}/workspace/switch-preview",
            json={"relay_server_id": str(target.id)},
        )
        assert preview.status_code == 409 and "不能换运行时" in preview.text, preview.text
    assert seen == []
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.working_dir == working_dir


async def test_assistant_stopped_mid_switch_aborts_and_retires_the_new_directory(
    client, db_session, monkeypatch, tmp_path
):
    """新目录建好之后、绑定之前助理开始停用：换机作罢，新目录登记待删，绑定与目录都不变。"""
    from sqlalchemy import text

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import AssistantRetiredDir

    bot, old, target, _, seen = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    working_dir = bot.working_dir
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "workspace-init":
            async with db_session.bind.begin() as conn:
                await conn.execute(
                    text("UPDATE bots SET assistant_state = 'deprovisioning' WHERE id = :id"),
                    {"id": bot.id},
                )
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    response = await _switch(client, bot, target)
    assert response.status_code == 409, response.text
    assert [op for op, _ in seen] == ["ping", "workspace-info", "workspace-init"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.working_dir == working_dir
    assert bot.workspace_operation_id is None and bot.workspace_target_relay_id is None
    retired = list(
        await db_session.scalars(
            select(AssistantRetiredDir).where(AssistantRetiredDir.bot_id == bot.id)
        )
    )
    destination = str(tmp_path / "destination" / bot.bot_key)
    assert [(r.relay_server_id, r.working_dir) for r in retired] == [(target.id, destination)]


def _direct(monkeypatch, tmp_path, agents, zones):
    """给两台真实节点配上局域网直连（各自的网络区、本机回环上的下载口）。"""
    import shutil
    import socket

    from coreman.core.bots import workspace_transfer
    from runtime_daemon.direct_transfer import DirectTransfer

    if shutil.which("openssl") is None:
        pytest.skip("需要 openssl 生成证书")
    monkeypatch.setattr(workspace_transfer, "DIRECT_POLL_SECONDS", 0.05)
    nodes = []
    for (relay_id, agent), zone in zip(agents.items(), zones, strict=True):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        agent.direct = DirectTransfer(zone, f"127.0.0.1:{port}", tmp_path / f"direct-{relay_id}")
        nodes.append(agent.direct)
    return nodes


async def test_same_zone_copy_pulls_the_pack_directly_from_the_source(
    client, db_session, monkeypatch, tmp_path
):
    """两台节点在同一网络区：目标节点直接从源节点拉压缩包，平台不再按块读写。"""
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    folder = tmp_path / "source" / bot.bot_key
    (folder / "report.txt").write_text("数据")
    (folder / "big.bin").write_bytes(os.urandom(3 * 1024 * 1024))
    (folder / "latest").symlink_to("report.txt")
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    try:
        response = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
            headers={"If-Match": str(bot.version)},
        )
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]
    assert ("workspace-pack", "read") not in steps
    assert ("workspace-unpack", "write") not in steps
    assert steps[:4] == [
        ("workspace-info", None),
        ("workspace-export", None),
        ("workspace-import", None),
        ("workspace-pack", "create"),
    ]
    assert steps[4] == ("workspace-unpack", "fetch")
    assert steps[-3:] == [
        ("workspace-unpack", "extract"),
        ("workspace-pack", "remove"),
        ("workspace-finish", None),
    ]
    export = next(p for op, p in seen if op == "workspace-export")
    assert export["limits"] == "direct"
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "report.txt").read_text() == "数据"
    assert (moved / "big.bin").read_bytes() == (folder / "big.bin").read_bytes()
    assert os.readlink(moved / "latest") == "report.txt"
    assert not list((tmp_path / "source").glob(".coreman-transfer-*"))


async def test_direct_failure_falls_back_to_relay_within_limits(
    client, db_session, monkeypatch, tmp_path
):
    """源节点登记的证书对不上（或网络不通）：目标拉取失败，目录不大就退回经平台按块中转。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    (tmp_path / "source" / bot.bot_key / "report.txt").write_text("数据")
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == old.id and "workspace_direct" in result:
            result = {**result, "workspace_direct": {**result["workspace_direct"]}}
            result["workspace_direct"]["fingerprint"] = "0" * 64
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    try:
        response = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
            headers={"If-Match": str(bot.version)},
        )
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]
    fetch = steps.index(("workspace-unpack", "fetch"))
    assert ("workspace-pack", "read") in steps[fetch:]
    assert ("workspace-unpack", "write") in steps[fetch:]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "report.txt").read_text() == "数据"


async def test_direct_failure_beyond_relay_limits_keeps_binding(
    client, db_session, monkeypatch, tmp_path
):
    """直连拉不通、目录又超过中转上限：不退回中转，换机失败，绑定不变。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    for i in range(3):
        (tmp_path / "source" / bot.bot_key / f"f{i}.txt").write_text(str(i))
    monkeypatch.setattr(workspace_transfer, "MAX_FILES", 2)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-unpack" and (payload or {}).get("action") == "fetch":
            payload = {**payload, "fingerprint": "0" * 64}
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    original = old.id
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    try:
        response = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
            headers={"If-Match": str(bot.version)},
        )
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 502, response.text
    assert "局域网直连" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == original and bot.workspace_state == "ready"


async def test_different_zones_keep_relaying_with_normal_limits(
    client, db_session, monkeypatch, tmp_path
):
    """网络区不同（云上与办公室）：照旧经平台中转，按原来的上限导出。"""
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["cloud", "office"])
    (tmp_path / "source" / bot.bot_key / "report.txt").write_text("数据")
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    try:
        response = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
            headers={"If-Match": str(bot.version)},
        )
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]
    assert ("workspace-unpack", "fetch") not in steps
    assert ("workspace-pack", "read") in steps
    export = next(p for op, p in seen if op == "workspace-export")
    assert "limits" not in export


async def test_switch_still_completes_when_the_node_link_cannot_be_recorded(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    from coreman.core.bots import workspace_transfer
    from coreman.core.relay import agent_client, node_links

    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(node_links, "record", broken)
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert await node_links.shared_with(db_session, old.runtime_node_id) == set()


async def _mirrored_claude_session(db_session, bot, agent, key="u1", *, mirror=True):
    """给员工建一个聊过的 Claude 会话（原生文件在 agent 上），mirror=True 时节点已镜像好。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    sid = str(info.relay_session_id)
    project = agent.claude_project_dir(bot.working_dir)
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * 20)
    if mirror:
        assert node_mirror.mirror(agent, bot.working_dir, sid) == "mirrored"
    return sid


async def _turn_on_state_mirror(db_session):
    from coreman.core.db.models import Setting

    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()


async def test_sessions_with_a_current_mirror_are_not_copied_one_by_one(
    db_session, monkeypatch, tmp_path
):
    """目标看得到同一份目录里的镜像：镜像与原生文件一致的会话直接算带到，其余照旧逐个搬。"""
    from coreman.core.bots.workspace_transfer import copy_sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    mirrored = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    plain = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2", mirror=False)
    seen.clear()

    copied = await copy_sessions(
        db_session, bot, old, target, bot.working_dir, bot.working_dir, None, mirror_visible=True
    )

    assert copied == {uuid.UUID(mirrored), uuid.UUID(plain)}
    exports = [p for op, p in seen if op == "session-export"]
    assert [p["sessions"] for p in exports] == [[plain]]
    moved = {p["path"] for op, p in seen if op == "session-import"}
    assert moved == {f"{plain}.jsonl"}
    # 有镜像的那个：目标节点下一轮开始前自己从工作目录恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, mirrored) == "restored"
    restored = agents[target.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    assert restored.read_text() == '{"type":"user"}\n' * 20


@pytest.mark.parametrize("case", ["not-visible", "old-target", "target-opted-out"])
async def test_sessions_are_copied_as_before_without_a_visible_mirror(
    db_session, monkeypatch, tmp_path, case
):
    """镜像没随文件到目标、目标节点没升级或退出了镜像：不问镜像，全部照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    real = workspace_transfer.call_agent
    drop = {"old-target": "session_mirror", "target-opted-out": "workspace_state"}.get(case)

    async def legacy(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id and drop:
            result = {k: v for k, v in result.items() if k != drop}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", legacy)
    seen.clear()

    copied = await workspace_transfer.copy_sessions(
        db_session,
        bot,
        old,
        target,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=case != "not-visible",
    )

    assert copied == {uuid.UUID(sid)}
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations


@pytest.mark.parametrize("failure", ["error", "garbage"])
async def test_sessions_are_copied_as_before_when_the_mirror_status_is_unusable(
    db_session, monkeypatch, tmp_path, failure
):
    """查镜像状态失败或回得不像样：不能让换机因此失败，全部照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    real = workspace_transfer.call_agent

    async def broken(relay, cipher, operation, payload=None):
        if operation == "session-mirror-status":
            seen.append((operation, payload or {}))
            if failure == "error":
                raise workspace_transfer.AgentError("超时", code="timeout")
            return {"success": True, "current": "oops"}
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", broken)
    seen.clear()

    copied = await workspace_transfer.copy_sessions(
        db_session,
        bot,
        old,
        target,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=True,
    )

    assert copied == {uuid.UUID(sid)}
    assert "session-import" in [op for op, _ in seen]


async def _copy_switch(client, db_session, bot, target):
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    return await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )


async def test_cross_storage_switch_carries_the_mirror_instead_of_copying_sessions(
    client, db_session, monkeypatch, tmp_path
):
    """开关开着的跨存储换机：.coreman-state/ 随文件一起到目标，会话不再逐个搬，映射原样保留。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / ".coreman-state" / "claude" / sid / "manifest.json").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" in operations
    assert "session-export" not in operations and "session-import" not in operations
    # 换机的每一步都带着这个参数，两端节点才放行镜像目录。
    steps = [p for op, p in seen if op.startswith("workspace-") and op != "workspace-info"]
    assert steps and all(p.get("state_mirror") is True for p in steps)
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid and str(row.inherited_from) == sid
    # 目标上的下一轮开始前，会话从带过来的镜像恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, sid) == "restored"
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


@pytest.mark.parametrize("node_status_is_blind", [True, False])
async def test_a_session_whose_mirror_did_not_travel_is_still_copied_one_by_one(
    client, db_session, monkeypatch, tmp_path, node_status_is_blind
):
    """镜像文件坏了：节点整个略过这个会话文件夹（换机仍报带了镜像），它不能被跳过。

    node_status_is_blind=True 模拟只看清单的旧版 session-mirror-status（把所有会话报成 current），
    平台自己也要核对清单里实际带过去的会话；False 是节点自己就不报它为 current。
    """
    from coreman.core.bots import workspace_transfer
    from coreman.core.chat import sessions

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    intact = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    broken = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2")
    copy = Path(bot.working_dir) / ".coreman-state" / "claude" / broken / "files" / "project"
    (copy / f"{broken}.jsonl").write_text("x")
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "session-mirror-status" and node_status_is_blind:
            result = {**result, "current": list((payload or {})["sessions"])}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    exports = [p for op, p in seen if op == "session-export"]
    assert [p["sessions"] for p in exports] == [[broken]]
    assert {p["path"] for op, p in seen if op == "session-import"} == {f"{broken}.jsonl"}
    target_project = agents[target.id].claude_project_dir(bot.working_dir)
    assert (target_project / f"{broken}.jsonl").read_text() == '{"type":"user"}\n' * 20
    # 两个会话的映射都原样保留：首轮开始前，镜像完好的那个恢复，别的原生续聊或退回文本续接。
    rows = await sessions.list_for_bot(db_session, bot.id)
    assert {str(r.relay_session_id) for r in rows} == {intact, broken}
    assert all(r.relay_session_id == r.inherited_from for r in rows)


async def test_cross_storage_switch_is_unchanged_while_the_setting_is_off(
    client, db_session, monkeypatch, tmp_path
):
    """开关默认关：镜像目录不随换机走，会话照旧逐个搬，发给节点的命令里没有新参数。"""
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert not (tmp_path / "destination" / bot.bot_key / ".coreman-state").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations
    assert not any("state_mirror" in p for _, p in seen)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_switch_does_not_ask_for_the_mirror_when_the_target_cannot_take_it(
    client, db_session, monkeypatch, tmp_path
):
    """目标节点没升级（不报 workspace_state）：换机不带镜像参数，会话照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id:
            result = {
                k: v for k, v in result.items() if k not in {"workspace_state", "session_mirror"}
            }
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert not any("state_mirror" in p for _, p in seen)
    assert not (tmp_path / "destination" / bot.bot_key / ".coreman-state").exists()
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_switch_retries_without_the_mirror_when_it_changes_while_packing(
    client, db_session, monkeypatch, tmp_path
):
    """打包时镜像被重写（节点报「源文件在复制时发生变化」）：不带镜像重来一次，换机照常成功。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent
    raised: list[bool] = []

    async def call(relay, cipher, operation, payload=None):
        if (
            operation == "workspace-pack"
            and (payload or {}).get("action") == "create"
            and (payload or {}).get("state_mirror") is True
        ):
            seen.append((operation, payload))
            raised.append(True)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail="源文件在复制时发生变化，请重试",
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert raised == [True]
    exports = [p for op, p in seen if op == "workspace-export"]
    assert len(exports) == 2
    assert exports[0].get("state_mirror") is True and "state_mirror" not in exports[1]
    # 重来的一次是干净的：新的传输标识，所有步骤都没有镜像参数。
    after = seen[[i for i, (op, _) in enumerate(seen) if op == "workspace-export"][1] :]
    assert not any("state_mirror" in p for _, p in after)
    assert not (tmp_path / "destination" / bot.bot_key / ".coreman-state").exists()
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()
    # 重来之后没有镜像到目标：会话不能被跳过，照旧逐个搬。
    operations = [op for op, _ in after]
    assert "session-mirror-status" not in operations and "session-import" in operations


async def test_other_pack_failures_are_not_retried_without_the_mirror(
    client, db_session, monkeypatch, tmp_path
):
    """只认「源文件在复制时发生变化」这一种：别的打包失败照旧让换机失败。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-pack" and (payload or {}).get("action") == "create":
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="迁移超过大小限制"
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code != 200
    assert len([1 for op, _ in seen if op == "workspace-export"]) == 1


def _mirror_status_calls(seen, relay):
    """发给某个实例的 session-mirror-status 的会话列表（seen 里记了收到它的实例）。"""
    return [p["sessions"] for op, p, r in seen if op == "session-mirror-status" and r == relay.id]


def _record_relays(monkeypatch, seen):
    """在 seen 里同时记下每次调用发给了哪个实例：(操作, 参数, 实例 id)。"""
    from coreman.core.bots import workspace_transfer

    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        seen.append((operation, payload or {}, relay.id))
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)


async def test_a_session_is_skipped_only_when_the_target_confirms_it_can_read_the_mirror(
    db_session, monkeypatch, tmp_path
):
    """源节点说镜像一致、目标也打得开这份镜像：才算带到；目标被问的只是源认可的那几个。"""
    from coreman.core.bots.workspace_transfer import copy_sessions

    bot, old, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch, shared=True)
    mirrored = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    plain = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2", mirror=False)
    seen: list = []
    _record_relays(monkeypatch, seen)

    copied = await copy_sessions(
        db_session, bot, old, target, bot.working_dir, bot.working_dir, None, mirror_visible=True
    )

    assert copied == {uuid.UUID(mirrored), uuid.UUID(plain)}
    assert [set(asked) for asked in _mirror_status_calls(seen, old)] == [{mirrored, plain}]
    assert _mirror_status_calls(seen, target) == [[mirrored]]
    assert {p["path"] for op, p, _ in seen if op == "session-import"} == {f"{plain}.jsonl"}


@pytest.mark.parametrize("answer", ["blind", "error", "garbage"])
async def test_sessions_are_copied_as_before_when_the_target_cannot_use_the_mirror(
    db_session, monkeypatch, tmp_path, answer
):
    """目标打不开镜像（如共享盘上两台节点用户不同，它的 available 里没有）、问不到或回得不像样：
    一个都不跳过，全部照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    real = workspace_transfer.call_agent
    asked: list[str] = []

    async def call(relay, cipher, operation, payload=None):
        if operation == "session-mirror-status" and relay.id == target.id:
            asked.append(operation)
            if answer == "error":
                raise workspace_transfer.AgentError("超时", code="timeout")
            if answer == "garbage":
                return {"success": True, "current": [sid], "available": "oops"}
            result = await real(relay, cipher, operation, payload)
            return {**result, "available": []}
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()

    copied = await workspace_transfer.copy_sessions(
        db_session,
        bot,
        old,
        target,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=True,
    )

    assert asked == ["session-mirror-status"]
    assert copied == {uuid.UUID(sid)}
    assert {p["path"] for op, p in seen if op == "session-import"} == {f"{sid}.jsonl"}


async def test_cross_storage_switch_asks_the_target_after_the_files_arrived(
    client, db_session, monkeypatch, tmp_path
):
    """跨存储换机：文件（连同镜像）落到目标之后才问目标，问的是目标上的那份目录。"""
    bot, old, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    seen: list = []
    _record_relays(monkeypatch, seen)

    response = await _copy_switch(client, db_session, bot, target)

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    operations = [op for op, _, _ in seen]
    asked = next(
        i
        for i, (op, _, relay) in enumerate(seen)
        if op == "session-mirror-status" and relay == target.id
    )
    assert operations.index("workspace-finish") < asked
    assert seen[asked][1]["working_dir"] == str(tmp_path / "destination" / bot.bot_key)
    assert seen[asked][1]["sessions"] == [sid]
    assert "session-import" not in operations


async def _third_runtime(db_session, tmp_path, agents, provider="claude"):
    """第三台节点（自己的存储与 home）：同一夹具里接着往下换。"""
    from runtime_daemon.agent import Agent

    root = tmp_path / "third"
    root.mkdir()
    relay = await add_node_relay(
        db_session, name="third", provider=provider, workspace_root=str(root)
    )
    await db_session.commit()
    agents[relay.id] = Agent(
        root=root,
        home=tmp_path / "home3",
        api_url="http://test",
        token="x" * 32,
        relay_id=str(relay.id),
        provider=provider,
        sessions_dir=tmp_path / "home3" / "relay-sessions",
    )
    return relay


async def test_session_kept_through_its_mirror_survives_the_next_switch_without_a_turn(
    client, db_session, monkeypatch, tmp_path
):
    """A→B 经镜像带过去、在 B 上还没聊过一轮又换到 C：照样经镜像带走，不改成文本续接。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, middle, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    third = await _third_runtime(db_session, tmp_path, agents)

    first = await _copy_switch(client, db_session, bot, middle)
    assert first.status_code == 200, first.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == middle.id
    # B 上没有这个会话的原生文件：它只在镜像里。
    assert not (agents[middle.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()
    seen.clear()

    second = await _copy_switch(client, db_session, bot, third)

    assert second.status_code == 200, second.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == third.id
    operations = [op for op, _ in seen]
    assert "session-mirror-status" in operations
    assert "session-export" not in operations and "session-import" not in operations
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid
    assert node_mirror.restore(agents[third.id], bot.working_dir, sid) == "restored"
    restored = agents[third.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl"
    assert restored.read_text() == '{"type":"user"}\n' * 20


async def test_opencode_sessions_are_always_moved_the_old_way(db_session, monkeypatch, tmp_path):
    """OpenCode 的镜像比不出是不是最新的：即使镜像就在同一份目录里，会话也照旧逐个搬。"""
    from coreman.core.bots.workspace_transfer import copy_sessions
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror
    from tests.unit.test_runtime_state_mirror import fake_opencode, known_to_opencode

    fake_opencode(tmp_path, monkeypatch)
    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True, provider="opencode"
    )
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="opencode",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    sid = str(info.relay_session_id)
    source = agents[old.id]
    (source.sessions_dir / sid).mkdir(parents=True)
    (source.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")
    known_to_opencode(source, "ses_abc1234567")
    assert node_mirror.mirror(source, bot.working_dir, sid) == "mirrored"
    seen.clear()

    copied = await copy_sessions(
        db_session, bot, old, target, bot.working_dir, bot.working_dir, None, mirror_visible=True
    )

    assert copied == {uuid.UUID(sid)}
    moved = {p["path"] for op, p in seen if op == "session-import"}
    assert f"{sid}/opencode_session.txt" in moved
    assert (agents[target.id].sessions_dir / sid / "opencode_session.txt").read_text() == (
        "ses_abc1234567"
    )


async def test_codex_session_whose_binding_was_reaped_on_the_target_is_copied(
    db_session, monkeypatch, tmp_path
):
    """A → B → A：回到 A 时 A 的驱动早已清掉这个会话的绑定（闲置超过有效期），rollout 还在。A 上的
    恢复会拒绝这份来历不明的 rollout，所以 A 不能报它可用：会话照旧逐个搬，搬完在 A 上绑好。"""
    from coreman.core.bots.workspace_transfer import copy_sessions
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    monkeypatch.delenv("CODEX_HOME", raising=False)
    bot, a_relay, b_relay, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True, provider="codex"
    )
    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="codex",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    sid, thread = str(info.relay_session_id), str(uuid.uuid4())
    a, b = agents[a_relay.id], agents[b_relay.id]
    rollout = f"2026/10/21/rollout-2026-10-21T08-00-00-{thread}.jsonl"
    (a.codex_sessions_dir() / rollout).parent.mkdir(parents=True)
    (a.codex_sessions_dir() / rollout).write_text('{"type":"session_meta"}\n' * 10)
    (a.sessions_dir / sid).mkdir(parents=True)
    (a.sessions_dir / sid / "codex_thread.txt").write_text(thread)
    assert node_mirror.mirror(a, bot.working_dir, sid) == "mirrored"
    # A → B：经镜像带过去；B 上恢复、聊了一轮、镜像回工作目录。
    first = await copy_sessions(
        db_session,
        bot,
        a_relay,
        b_relay,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=True,
    )
    assert first == {uuid.UUID(sid)}
    assert node_mirror.restore(b, bot.working_dir, sid) == "restored"
    with (b.codex_sessions_dir() / rollout).open("a") as f:
        f.write('{"type":"turn on b"}\n')
    assert node_mirror.mirror(b, bot.working_dir, sid) == "mirrored"
    # A 的驱动清掉了闲置会话的目录（连同绑定），rollout 留着。
    (a.sessions_dir / sid / "codex_thread.txt").unlink()
    seen.clear()

    back = await copy_sessions(
        db_session,
        bot,
        b_relay,
        a_relay,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=True,
    )

    assert back == {uuid.UUID(sid)}
    assert any(op == "session-import" and p["path"] == f"{sid}/codex_thread.txt" for op, p in seen)
    assert (a.sessions_dir / sid / "codex_thread.txt").read_text() == thread
    assert (a.codex_sessions_dir() / rollout).read_text() == (
        b.codex_sessions_dir() / rollout
    ).read_text()


# ---- 只改绑定：两台真实节点 Agent 上，把一个会话的原生记录接过来 ----


async def _declare_state_mirror(db_session, *relays, backend="claude"):
    """这些实例所在的节点声明能镜像会话状态（心跳里的 state_mirror_v1）。"""
    from coreman.core.db.models import RuntimeNode

    for relay in relays:
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        node.capabilities = {
            **node.capabilities,
            backend: {**node.capabilities[backend], "state_mirror_v1": True},
        }
    await db_session.commit()


async def _acknowledged(db_session, bot, key="u1"):
    """节点确认过这个会话最近一轮做了状态镜像（平台记在 chat_sessions.mirrored_session_id）。"""
    from coreman.core.db.models import ChatSession

    row = await db_session.get(ChatSession, (bot.id, key), populate_existing=True)
    row.mirrored_session_id = row.relay_session_id
    await db_session.commit()


async def _rebind_scene(db_session, tmp_path, monkeypatch):
    """共享盘上的两台节点，开关开着、两头都声明了能力；u1 有镜像且节点确认过，u2 没镜像。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    # 预览接口直接用 agent_client 里的那一个：也接到这两个真实 Agent 上。
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    mirrored = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    plain = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2", mirror=False)
    await _acknowledged(db_session, bot, "u1")
    await _turn_on_state_mirror(db_session)
    await _declare_state_mirror(db_session, old, target)
    seen.clear()
    return bot, old, target, agents, seen, mirrored, plain


async def _catch_up(db_engine, db_session, bot, old, target, sid):
    """员工已被只改绑定到 target、这个会话的原生记录还在 old 上：它的第一轮开轮前接过来。"""
    from coreman.core.bots import rebind
    from coreman.core.chat import sessions
    from coreman.core.db.session import make_session_factory

    bot.relay_server_id = target.id
    await db_session.commit()
    return await rebind.catch_up(
        make_session_factory(db_engine),
        None,
        bot_id=bot.id,
        relay_session_id=uuid.UUID(sid),
        origin=sessions.Rebound(old.id, bot.working_dir),
        target_relay_id=target.id,
    )


COPY_ONE_SESSION = ["ping", "ping", "session-export", "session-read", "session-import"]


async def test_catch_up_takes_the_mirror_when_both_real_nodes_vouch_for_it(
    db_engine, db_session, monkeypatch, tmp_path
):
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )

    assert await _catch_up(db_engine, db_session, bot, old, target, mirrored) is True

    # 只问了两头节点，没有搬文件；目标节点开轮前从同一份目录里的镜像恢复。
    assert [op for op, _ in seen] == ["session-mirror-status", "session-mirror-status"]
    assert node_mirror.restore(agents[target.id], bot.working_dir, mirrored) == "restored"


async def test_catch_up_copies_a_session_that_has_no_mirror_the_old_way(
    db_engine, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen, _, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )

    assert await _catch_up(db_engine, db_session, bot, old, target, plain) is True

    assert [op for op, _ in seen] == COPY_ONE_SESSION
    assert seen[2][1]["sessions"] == [plain]
    copied = agents[target.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert copied.read_text() == '{"type":"user"}\n' * 20


async def test_catch_up_never_resumes_from_a_mirror_older_than_the_native_session(
    db_engine, db_session, monkeypatch, tmp_path
):
    """镜像之后原实例上又聊了几轮、没镜像成：源节点说镜像不是最新的，照原来的方式搬全。"""
    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    native = agents[old.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    native.write_text(native.read_text() + '{"type":"assistant"}\n')

    assert await _catch_up(db_engine, db_session, bot, old, target, mirrored) is True

    assert [op for op, _ in seen] == ["session-mirror-status", *COPY_ONE_SESSION]
    copied = agents[target.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    assert copied.read_text() == native.read_text()


@pytest.mark.parametrize("acknowledged", [True, False])
async def test_an_intact_mirror_is_trusted_only_with_the_platforms_own_record(
    db_engine, db_session, monkeypatch, tmp_path, acknowledged
):
    """原实例上已经没有这个会话的原生文件，目录里还留着一份完好的镜像。平台记着它最近一轮做了
    镜像时，这份镜像就是最新的；平台没记着（开关关过、中间有过没镜像的轮次）时不能凭它续，
    原实例又搬不出文件，就算没接到——由调用方退回文字续接。"""
    from coreman.core.db.models import ChatSession

    bot, old, target, agents, seen, mirrored, _ = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    (agents[old.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl").unlink()
    if not acknowledged:
        row = await db_session.get(ChatSession, (bot.id, "u1"), populate_existing=True)
        row.mirrored_session_id = None
        await db_session.commit()

    caught = await _catch_up(db_engine, db_session, bot, old, target, mirrored)

    assert caught is acknowledged
    operations = [op for op, _ in seen]
    if acknowledged:
        assert operations == ["session-mirror-status", "session-mirror-status"]
    else:
        assert operations == COPY_ONE_SESSION[:3]


# ---- 只改绑定：switch_relay 在条件成立时不隔离、不等、不搬 ----

# 只改绑定时平台对节点的全部调用：两台各 ping 一次，建、查、删一个探测文件，再各问一次镜像。
REBIND_OPERATIONS = [
    "ping",
    "ping",
    "workspace-probe",
    "workspace-probe",
    "workspace-probe",
    "session-mirror-status",
    "session-mirror-status",
]


async def _sessions_by_key(db_session, bot):
    from coreman.core.chat import sessions

    rows = {row.session_key: row for row in await sessions.list_for_bot(db_session, bot.id)}
    for row in rows.values():
        await db_session.refresh(row)
    return rows


async def test_shared_storage_switch_only_rebinds_and_does_not_wait_for_the_running_turn(
    client, db_engine, db_session, monkeypatch, tmp_path
):
    """开关开着、两头都能镜像、目标看得到同一份目录：不隔离、不等手上这一轮、不搬任何东西。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import AuditLog
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    directory = bot.working_dir
    # 手上有一轮在跑：原来的流程会因此拒绝（或在后台作业里等它跑完）。
    running = await tasks.enqueue(db_session, tasks.NewTask(bot_id=bot.id, kind="chat"))
    running.status = "running"
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["memory_status"] == "unchanged"
    assert [op for op, _ in seen] == REBIND_OPERATIONS
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.working_dir == directory
    # 从头到尾没有进过迁移隔离。
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    assert bot.workspace_phase is None and bot.workspace_target_relay_id is None
    rows = await _sessions_by_key(db_session, bot)
    # 两个会话都原样留着，并把续接文本留给驱动备用（inherited_from 指向自己）。
    assert str(rows["u1"].relay_session_id) == mirrored and rows["u1"].lineage == []
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert str(rows["u1"].inherited_from) == mirrored and str(rows["u2"].inherited_from) == plain
    # u1：两头节点当场确认过镜像，直接续用——目标实例开轮前从同一份目录里的镜像恢复。
    assert sessions.rebound_of(rows["u1"]) is None
    assert node_mirror.restore(agents[target.id], directory, mirrored) == "restored"
    # u2：没有镜像，记下原生记录还在原实例上；它的第一轮开轮前照原来的方式搬过来。
    assert sessions.rebound_of(rows["u2"]) == sessions.Rebound(old.id, directory)
    seen.clear()
    assert await _catch_up(db_engine, db_session, bot, old, target, plain) is True
    assert [op for op, _ in seen] == COPY_ONE_SESSION
    audit = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "bot.switch_relay"))
    ).scalar_one()
    assert audit.diff["rebind"] == [None, True]
    assert audit.diff["relay_server_id"] == [str(old.id), str(target.id)]
    assert "working_dir" not in audit.diff


@pytest.mark.parametrize("missing", ["setting", "source", "target"])
async def test_shared_storage_switch_is_unchanged_without_the_setting_or_a_capability(
    client, db_session, monkeypatch, tmp_path, missing
):
    """开关关着，或任意一头的节点没声明能力：走原来的流程，发给节点的命令和以前一样。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import RuntimeNode, Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    if missing == "setting":
        row = await db_session.get(Setting, "session_state_mirror")
        await db_session.delete(row)
    else:
        relay = old if missing == "source" else target
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        claude = {k: v for k, v in node.capabilities["claude"].items() if k != "state_mirror_v1"}
        node.capabilities = {**node.capabilities, "claude": claude}
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    operations = [op for op, _ in seen]
    expected = [
        "ping",
        "workspace-info",
        "ping",
        "ping",
        "workspace-probe",
        "workspace-probe",
        "workspace-probe",
        "ping",
        "read-memory",
        "workspace-init",
        "ping",
        "ping",
        "ping",
    ]
    assert operations[: len(expected)] == expected
    # 之后是逐个搬会话的那一段：开关关着时两个会话都搬；开着时有镜像的那个由两头节点确认后不搬。
    tail = operations[len(expected) :]
    if missing == "setting":
        assert sorted(tail) == sorted(["session-export", *["session-read", "session-import"] * 2])
    else:
        assert tail == [
            "session-mirror-status",
            "session-mirror-status",
            "session-export",
            "session-read",
            "session-import",
        ]
    # 参数也和以前一样：每个操作带的字段、目录、会话、动作。
    d, b = bot.working_dir, str(bot.id)
    base = {"working_dir": d, "bot_id": b}
    probe = ("working_dir", "bot_id", "token", "action")
    expected_shapes = [
        ("ping", (), {}),
        ("workspace-info", ("working_dir", "bot_id"), base),
        ("ping", (), {}),
        ("ping", (), {}),
        ("workspace-probe", probe, {**base, "action": "create"}),
        ("workspace-probe", probe, {**base, "action": "check"}),
        ("workspace-probe", probe, {**base, "action": "remove"}),
        ("ping", (), {}),
        ("read-memory", ("working_dir", "bot_id"), base),
        ("workspace-init", ("working_dir", "bot_id", "content"), base),
        ("ping", (), {}),
        ("ping", (), {}),
        ("ping", (), {}),
    ]
    export = ("working_dir", "bot_id", "sessions", "worktree")
    read = ("working_dir", "bot_id", "area", "path", "offset", "length")
    write = (
        "working_dir",
        "bot_id",
        "transfer_id",
        "area",
        "path",
        "offset",
        "size",
        "hash",
        "data",
    )
    status = ("working_dir", "bot_id", "sessions")
    both = sorted([mirrored, plain])

    def one(sid):
        return {**base, "area": "project", "path": f"{sid}.jsonl"}

    if missing == "setting":
        expected_tail = [
            ("session-export", export, {**base, "sessions": both}),
            *[("session-read", read, one(sid)) for sid in both],
            *[("session-import", write, one(sid)) for sid in both],
        ]
    else:
        expected_tail = [
            ("session-mirror-status", status, {**base, "sessions": both}),
            ("session-mirror-status", status, {**base, "sessions": [mirrored]}),
            ("session-export", export, {**base, "sessions": [plain]}),
            ("session-read", read, one(plain)),
            ("session-import", write, one(plain)),
        ]
    stable = ("working_dir", "bot_id", "action", "sessions", "area", "path")

    def shape(op, payload):
        kept = {k: v for k, v in payload.items() if k in stable}
        if "sessions" in kept:
            kept["sessions"] = sorted(kept["sessions"])
        return (op, tuple(sorted(payload)), kept)

    def expect(op, keys, values):
        return (op, tuple(sorted(keys)), values)

    shapes = [shape(op, payload) for op, payload in seen]
    assert shapes[: len(expected_shapes)] == [expect(*item) for item in expected_shapes]
    assert sorted(shapes[len(expected_shapes) :], key=repr) == sorted(
        (expect(*item) for item in expected_tail), key=repr
    )
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    # 原来的流程不留「原生记录还在原实例上」的记号：会话文件在切换里就搬完了。
    rows = await _sessions_by_key(db_session, bot)
    assert all(sessions.rebound_of(row) is None for row in rows.values())


async def test_rebind_leaves_background_work_running_and_does_not_keep_that_session(
    client, db_session, monkeypatch, tmp_path
):
    """还在后台阶段的会话：那一段留在原实例上跑完、不关；这个会话换新，不在目标实例上续同一个。"""
    from coreman.core.chat import sessions
    from coreman.core.db.models import BackgroundRun, OutboxItem, Task

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="u1",
        relay_session_id=uuid.UUID(mirrored),
        origin_task_id=1,
        owner_platform_user_id="ou_owner",
        node_id=old.runtime_node_id,
        relay_server_id=old.id,
        platform="feishu",
        chat_id="oc_chat",
        chat_type="single",
        tasks=[{"id": "a", "description": "任务a", "status": "running"}],
        deadline=utcnow() + timedelta(hours=1),
        card_ref={"task_id": 1},
    )
    db_session.add(run)
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    assert [op for op, _ in seen] == REBIND_OPERATIONS
    await db_session.refresh(run)
    assert run.state == "running" and run.close_requested_at is None
    assert run.relay_server_id == old.id
    # 没有发关闭指令，也没有「后台任务已停止」的通知。
    assert (await db_session.execute(select(Task).where(Task.bot_id == bot.id))).all() == []
    assert (await db_session.execute(select(OutboxItem))).all() == []
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u1"].relay_session_id) != mirrored
    assert rows["u1"].lineage == [{"id": mirrored, "backend": "claude"}]
    assert sessions.rebound_of(rows["u1"]) is None


async def test_session_that_opened_a_turn_after_it_was_confirmed_is_left_to_its_first_turn(
    db_engine, db_session, monkeypatch, tmp_path
):
    """两头节点确认镜像之后、锁住员工之前，这个会话又开了一轮（那一轮在原实例上跑）：当场的确认
    作废，记下原生记录还在原实例上，等它的下一轮再接。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.chat import sessions
    from coreman.core.db.models import ChatSession
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    directory = bot.working_dir
    original = domain.validate_switch

    async def a_turn_opens(session, **kwargs):
        # 校验在确认之后、锁员工之前：这时另一条连接上有一轮开了（开轮会刷新会话的活跃时间）。
        async with make_session_factory(db_engine)() as other:
            row = await other.get(ChatSession, (bot.id, "u1"))
            row.last_active_at = utcnow()
            await other.commit()
        return await original(session, **kwargs)

    monkeypatch.setattr(domain, "validate_switch", a_turn_opens)
    actor = await db_session.get(User, bot.created_by)

    result = await domain.switch_relay(
        db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is True and [op for op, _ in seen] == REBIND_OPERATIONS
    assert (result.sessions_total, result.sessions_native) == (2, 2)
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u1"].relay_session_id) == mirrored
    assert sessions.rebound_of(rows["u1"]) == sessions.Rebound(old.id, directory)


@pytest.mark.parametrize("change", ["setting", "capability", "directory", "busy", "occupied"])
async def test_rebind_changes_nothing_when_a_condition_no_longer_holds_under_the_lock(
    db_session, monkeypatch, tmp_path, change
):
    """取锁之前确认过可以只改绑定，锁住员工时条件已经变了：返回 None，绑定与会话一点没动。"""
    from coreman.core.bots import rebind
    from coreman.core.bots import switch_relay as domain
    from coreman.core.chat import sessions
    from coreman.core.db.models import Bot, RuntimeNode, Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    actor = await db_session.get(User, bot.created_by)
    ready = await rebind.ready(db_session, bot=bot, target=target, requested=None, cipher=None)
    assert ready is not None and set(ready.confirmed) == {uuid.UUID(mirrored)}
    if change == "setting":
        await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
    elif change == "capability":
        node = await db_session.get(RuntimeNode, target.runtime_node_id)
        node.capabilities = {**node.capabilities, "claude": {"installed": True, "login": "ready"}}
    elif change == "directory":
        bot.working_dir = bot.working_dir + "-moved"
    elif change == "busy":
        bot.workspace_state = "busy"
    else:
        # 目标节点上的同一个目录被另一位员工占了。
        db_session.add(
            Bot(
                bot_key="demo-bot",
                platform="wecom",
                name="demo-bot",
                created_by=actor.id,
                relay_server_id=target.id,
                model=bot.model,
                working_dir=bot.working_dir,
                credentials_enc="enc:v1:x",
            )
        )
    await db_session.commit()
    await db_session.refresh(bot, with_for_update=True)

    rebound = await domain.rebind_bound(
        db_session, bot=bot, target=target, ready=ready, new_model=bot.model, actor=actor, ip=None
    )
    await db_session.commit()

    assert rebound is None
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
    rows = await _sessions_by_key(db_session, bot)
    assert {str(row.relay_session_id) for row in rows.values()} == {mirrored, plain}
    assert all(sessions.rebound_of(row) is None for row in rows.values())
    assert all(row.inherited_from is None for row in rows.values())


async def test_switch_runs_the_ordinary_flow_when_the_rebind_is_called_off(
    db_engine, db_session, monkeypatch, tmp_path
):
    """锁住员工之后只改绑定不成立了：这次切换照原来的流程做完（隔离、初始化目录、搬会话）。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Setting
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    original = domain.validate_switch

    async def setting_turned_off(session, **kwargs):
        async with make_session_factory(db_engine)() as other:
            await other.delete(await other.get(Setting, "session_state_mirror"))
            await other.commit()
        return await original(session, **kwargs)

    monkeypatch.setattr(domain, "validate_switch", setting_turned_off)
    actor = await db_session.get(User, bot.created_by)

    result = await domain.switch_relay(
        db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    operations = [op for op, _ in seen]
    assert result.rebind is False and operations[: len(REBIND_OPERATIONS)] == REBIND_OPERATIONS
    assert {"workspace-info", "workspace-init", "session-export"} <= set(operations)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_switch_does_not_call_any_node_for_someone_who_may_not_switch(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import switch_relay as domain

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    stranger = User(login_name="stranger", display_name="stranger")
    db_session.add(stranger)
    await db_session.commit()

    with pytest.raises(domain.SwitchError) as refused:
        await domain.switch_relay(
            db_session,
            bot=bot,
            target=target,
            model=None,
            actor=stranger,
            member_ids=set(),
            ip=None,
        )

    assert refused.value.status == 403 and seen == []


async def test_background_switch_job_only_rebinds_and_says_so(
    client, db_session, db_engine, monkeypatch, tmp_path
):
    """管理台、命令行走的后台切换作业：条件成立时作业里只改绑定，结果里带 rebind。"""
    from coreman.runtime.worker.relay_switch import RelaySwitchHandler
    from tests.integration.worker_helpers import build_ctx

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay?background=true",
        json={
            "relay_server_id": str(target.id),
            "workspace_mode": "copy",
            "target_directory": bot.working_dir,
        },
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 202, response.text
    claimed = await _claim(db_session)
    assert claimed is not None and claimed.id == response.json()["data"]["task_id"]

    await RelaySwitchHandler().run(build_ctx(db_engine, claimed))

    assert [op for op, _ in seen] == REBIND_OPERATIONS
    status = await client.get(f"/api/admin/bots/{bot.id}/switch-jobs/{claimed.id}")
    result = status.json()["data"]["result"]
    assert result["ok"] is True and result["rebind"] is True
    assert result["new_relay_id"] == str(target.id) and result["memory_status"] == "unchanged"
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


@pytest.mark.parametrize("setting", ["on", "off"])
async def test_preview_says_whether_the_switch_only_rebinds(
    client, db_session, monkeypatch, tmp_path, setting
):
    """预览：目标看得到同一份目录、会话状态镜像开着时说明这次只改绑定；开关关着时不这么说。"""
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    if setting == "off":
        await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
        await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    preview = await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(target.id), "target_directory": bot.working_dir},
    )

    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["shared"] is True and data["rebind"] is (setting == "on")
    # 预览不改任何东西，也不问节点镜像的事（那是真正换的时候才做的）。
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
    assert "session-mirror-status" not in [op for op, _ in seen]


# ---- 只改绑定之后的收尾：技能安装、还没接过来的会话、去不了的目标 ----


@pytest.mark.parametrize("install", ["queued", "running", None])
async def test_switch_with_a_skill_install_in_flight_takes_the_ordinary_flow(
    db_session, monkeypatch, tmp_path, install
):
    """技能安装在排队或进行中：不只改绑定，照原来的流程（同步调用要求空闲，所以被拒）。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Task

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    if install is not None:
        db_session.add(Task(bot_id=bot.id, kind="skill_install", status=install, payload={}))
        await db_session.commit()
    actor = await db_session.get(User, bot.created_by)
    old_id = old.id

    if install is None:
        result = await domain.switch_relay(
            db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
        )
        await db_session.commit()
        assert result.rebind is True
        await db_session.refresh(bot)
        assert bot.relay_server_id == target.id
        return
    with pytest.raises(domain.SwitchError) as refused:
        await domain.switch_relay(
            db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
        )
    await db_session.rollback()
    # 与以前一样：现场确认之后走原来的流程，那边因为有安装在等而拒绝；绑定没动。
    assert refused.value.status == 409 and "技能安装" in refused.value.message
    assert [op for op, _ in seen] == REBIND_OPERATIONS
    await db_session.refresh(bot)
    assert bot.relay_server_id == old_id and bot.workspace_state == "ready"


async def _third_node(db_session, tmp_path, agents, name="third"):
    """另一台自己一块盘的节点（不与前两台共享目录，也不声明能镜像会话状态）。"""
    from runtime_daemon.agent import Agent

    root = tmp_path / name
    root.mkdir()
    relay = await add_node_relay(db_session, name=name, provider="claude", workspace_root=str(root))
    await db_session.commit()
    agents[relay.id] = Agent(
        root=root,
        home=tmp_path / f"home-{name}",
        api_url="http://test",
        token="x" * 32,
        relay_id=str(relay.id),
        provider="claude",
        sessions_dir=tmp_path / f"home-{name}" / "relay-sessions",
    )
    return relay


async def _rebound_then(db_session, tmp_path, monkeypatch):
    """先只改绑定到共享盘上的 target：u2 没镜像，记着原生记录还在 old 上。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.chat import sessions

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    actor = await db_session.get(User, bot.created_by)
    first = await domain.switch_relay(
        db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()
    assert first.rebind is True
    rows = await _sessions_by_key(db_session, bot)
    assert sessions.rebound_of(rows["u2"]) == sessions.Rebound(old.id, bot.working_dir)
    seen.clear()
    return bot, old, target, agents, seen, plain, actor


async def _raw_note_is_null(db_session, bot, key):
    from sqlalchemy import text

    return await db_session.scalar(
        text(
            "SELECT rebound_from IS NULL FROM chat_sessions WHERE bot_id = :b AND session_key = :k"
        ),
        {"b": bot.id, "k": key},
    )


async def test_fenced_switch_fetches_a_pending_session_from_the_instance_that_holds_it(
    db_session, monkeypatch, tmp_path
):
    """只改绑定之后、还没接过来的会话，再照原来的流程换到第三台：从原生记录所在的实例取。"""
    from coreman.core.bots import switch_relay as domain

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    source_dir = bot.working_dir
    third = await _third_node(db_session, tmp_path, agents)

    result = await domain.switch_relay(
        db_session, bot=bot, target=third, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is False
    await db_session.refresh(bot)
    assert bot.relay_server_id == third.id
    # 从 old 上按它那边的目录导出这一个会话，导进第三台。
    exports = [payload for op, payload in seen if op == "session-export"]
    assert {"working_dir": source_dir, "sessions": [plain]}.items() <= exports[-1].items()
    copied = agents[third.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert copied.read_text() == '{"type":"user"}\n' * 20
    # 留着原来的会话、原生续（续不上时有原对话），记号去掉了。
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert str(rows["u2"].inherited_from) == plain
    assert await _raw_note_is_null(db_session, bot, "u2") is True


async def test_fenced_switch_renews_a_pending_session_whose_instance_is_gone(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import switch_relay as domain

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    third = await _third_node(db_session, tmp_path, agents)
    await db_session.delete(old)
    await db_session.commit()

    await domain.switch_relay(
        db_session, bot=bot, target=third, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    # 与以前一样：取不到就换新会话、首轮带上原对话。
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) != plain
    assert rows["u2"].lineage == [{"id": plain, "backend": "claude"}]


async def test_fenced_switch_back_to_the_instance_that_holds_the_session_keeps_it(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    # 开关关了：换回 old 走原来的流程。
    await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
    await db_session.commit()

    result = await domain.switch_relay(
        db_session, bot=bot, target=old, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is False
    # 原生记录本来就在 old 上：不用搬，留着、去掉记号。
    assert "session-import" not in [op for op, _ in seen]
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert await _raw_note_is_null(db_session, bot, "u2") is True


@pytest.mark.parametrize("why", ["target", "employee"])
async def test_switch_that_will_be_refused_does_not_call_any_node(
    db_session, monkeypatch, tmp_path, why
):
    """校验会马上拒绝的切换（去不了的目标、看不见的员工）：不先去连节点。"""
    from coreman.core.bots import switch_relay as domain

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    actor = await db_session.get(User, bot.created_by)
    if why == "target":
        # 有权切换这位员工，但这个实例只给管理员用。
        target.visibility = "admins"
    else:
        monkeypatch.setattr(domain, "visible_to", lambda _bot, _actor: False)
    await db_session.commit()

    with pytest.raises(domain.SwitchError) as refused:
        await domain.switch_relay(
            db_session, bot=bot, target=target, model=None, actor=actor, member_ids=set(), ip=None
        )

    assert seen == []
    if why == "target":
        assert (refused.value.status, refused.value.message) == (422, "目标运行时未注册或不可用")
    else:
        assert refused.value.status == 403


NEWEST = '{"type":"user"}\n' * 20
STALE = '{"type":"stale"}\n' * 3


async def _stale_copy_on(agents, relay, bot, sid):
    """正要离开的实例上留着这个会话一份更旧的原生文件（来回改绑过）。"""
    folder = agents[relay.id].claude_project_dir(bot.working_dir)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.jsonl").write_text(STALE)


async def test_fenced_switch_back_never_overwrites_the_newest_files_with_a_stale_copy(
    db_session, monkeypatch, tmp_path
):
    """old → target 只改绑定（u2 的最新原生文件在 old 上），target 上还留着 u2 一份更旧的副本。
    再照原来的流程换回 old：不从 target 导出 u2，old 上最新的文件不被盖掉，会话留着、记号去掉。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    on_old = agents[old.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert on_old.read_text() == NEWEST
    await _stale_copy_on(agents, target, bot, plain)
    await db_session.delete(await db_session.get(Setting, "session_state_mirror"))
    await db_session.commit()

    result = await domain.switch_relay(
        db_session, bot=bot, target=old, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is False
    assert on_old.read_text() == NEWEST
    imported = [p["path"] for op, p in seen if op == "session-import"]
    assert f"{plain}.jsonl" not in imported
    assert all(plain not in p.get("sessions", []) for op, p in seen if op == "session-export")
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert await _raw_note_is_null(db_session, bot, "u2") is True


async def test_fenced_switch_elsewhere_takes_a_pending_session_from_its_holder_not_a_stale_copy(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import switch_relay as domain
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    await _stale_copy_on(agents, target, bot, plain)
    third = await _third_node(db_session, tmp_path, agents)
    original = workspace_transfer.call_agent
    exported: list[uuid.UUID] = []

    async def noting(relay, cipher, operation, payload=None):
        if operation == "session-export" and plain in (payload or {}).get("sessions", []):
            exported.append(relay.id)
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", noting)

    await domain.switch_relay(
        db_session, bot=bot, target=third, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    # 只导出了一次，而且是从原生记录所在的 old 导出，正要离开的 target 上那份旧的没被导出。
    assert exported == [old.id]
    on_third = agents[third.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert on_third.read_text() == NEWEST
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain
    assert await _raw_note_is_null(db_session, bot, "u2") is True


# ---- 增量同步（workspace_delta_sync）----


async def _delta_agents(db_session, tmp_path, monkeypatch, *, setting="on"):
    """`_real_agents` 加上：目标节点上已经有本员工上次留下的副本（基准），开关按 `setting` 设。

    源目录与基准各有几样东西：没变的、变了的、只有基准上有的（源上已删）、只有源上有的，
    以及基准自己的依赖目录与 .env（不随同步走，也不该被删）。
    """
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    if setting is not None:
        db_session.add(Setting(key="workspace_delta_sync", value=setting))
    source = tmp_path / "source" / bot.bot_key
    baseline = tmp_path / "destination" / bot.bot_key
    agents[target.id].dispatch(
        {"type": "workspace-init", "working_dir": str(baseline), "bot_id": str(bot.id)}
    )
    for folder in (source, baseline):
        (folder / "same.txt").write_text("没变")
        (folder / "big.bin").write_bytes(b"\x01" * (300 * 1024))
    (source / "changed.txt").write_text("新内容")
    (baseline / "changed.txt").write_text("旧内容")
    (source / "added.txt").write_text("源上新加的")
    (baseline / "stale.txt").write_text("源上已经删了")
    (baseline / "node_modules").mkdir()
    (baseline / "node_modules/dep.js").write_text("module.exports = 1\n")
    (baseline / ".env").write_text("LOCAL=1\n")
    await db_session.commit()
    seen.clear()
    return bot, old, target, agents, seen


def _workspace_steps(seen):
    return [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]


# 开关关着时这个场景（目标目录里有本员工的副本）发给节点的每一次调用，连 ping 在内：今天的原样。
# 每项是（操作, 带了哪些字段, 其中不随每次运行变的值）；目录写成 source / target，清单写成路径。
_COPIED = [
    ".claude/skills",
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "added.txt",
    "big.bin",
    "changed.txt",
    "same.txt",
]
_PROBE = ("action", "bot_id", "token", "working_dir")
FULL_COPY_CALLS = [
    ("ping", (), {}),
    ("workspace-info", ("bot_id", "working_dir"), {"working_dir": "target"}),
    ("ping", (), {}),
    ("ping", (), {}),
    ("workspace-probe", _PROBE, {"action": "create", "working_dir": "source"}),
    ("workspace-probe", _PROBE, {"action": "check", "working_dir": "target"}),
    ("workspace-probe", _PROBE, {"action": "remove", "working_dir": "source"}),
    ("ping", (), {}),
    ("read-memory", ("bot_id", "working_dir"), {"working_dir": "source"}),
    ("ping", (), {}),
    (
        "workspace-export",
        ("bot_id", "deadline", "git", "working_dir"),
        {"git": True, "working_dir": "source"},
    ),
    (
        "workspace-import",
        ("bot_id", "deadline", "manifest", "transfer_id", "working_dir"),
        {"paths": _COPIED, "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "manifest", "refresh", "transfer_id", "working_dir"),
        {"action": "create", "paths": _COPIED, "working_dir": "source"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "length", "offset", "transfer_id", "working_dir"),
        {"action": "read", "offset": 0, "working_dir": "source"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "data", "deadline", "offset", "transfer_id", "working_dir"),
        {"action": "write", "offset": 0, "working_dir": "target"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "deadline", "hash", "size", "transfer_id", "working_dir"),
        {"action": "extract", "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "transfer_id", "working_dir"),
        {"action": "remove", "working_dir": "source"},
    ),
    (
        "workspace-finish",
        (
            "bot_id",
            "content",
            "deadline",
            "manifest",
            "replace",
            "repos",
            "transfer_id",
            "working_dir",
        ),
        {"paths": _COPIED, "replace": True, "repos": [], "working_dir": "target"},
    ),
    ("ping", (), {}),
]
_STABLE = (
    "action",
    "git",
    "replace",
    "repos",
    "offset",
    "limits",
    "delta",
    "tolerant",
    "final",
    "state_mirror",
)


def _call_shapes(seen, bot, tmp_path):
    """`seen` 里每次调用的形状，写法与 FULL_COPY_CALLS 相同；顺带核对员工标识与迁移标识。"""
    places = {
        str(tmp_path / "source" / bot.bot_key): "source",
        str(tmp_path / "destination" / bot.bot_key): "target",
    }
    shapes = []
    for operation, payload in seen:
        kept = {key: payload[key] for key in _STABLE if key in payload}
        if "working_dir" in payload:
            kept["working_dir"] = places.get(payload["working_dir"], payload["working_dir"])
        if "manifest" in payload:
            kept["paths"] = sorted(entry["path"] for entry in payload["manifest"])
        shapes.append((operation, tuple(sorted(payload)), kept))
    assert {p["bot_id"] for _, p in seen if "bot_id" in p} == {str(bot.id)}
    assert len({p["transfer_id"] for _, p in seen if "transfer_id" in p}) <= 1
    return shapes


async def test_delta_sync_ships_only_what_changed_and_keeps_the_baseline(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert _workspace_steps(seen) == [
        ("workspace-info", None),
        ("workspace-probe", "create"),
        ("workspace-probe", "check"),
        ("workspace-probe", "remove"),
        ("workspace-export", None),
        ("workspace-delta", "plan"),
        ("workspace-pack", "create"),
        ("workspace-pack", "read"),
        ("workspace-unpack", "write"),
        ("workspace-unpack", "extract"),
        ("workspace-pack", "remove"),
        ("workspace-delta", "apply"),
    ]
    export = next(p for op, p in seen if op == "workspace-export")
    assert export["delta"] is True and "git" not in export and "state_mirror" not in export
    # 两端都能把会话 worktree 的改动存成提交、放回来：有改动的 worktree 也只带 .git。
    assert export["worktree_uncommitted"] is True
    packed = next(p for op, p in seen if op == "workspace-pack" and p["action"] == "create")
    assert sorted(e["path"] for e in packed["manifest"]) == ["added.txt", "changed.txt"]
    planned = next(p for op, p in seen if op == "workspace-delta" and p["action"] == "plan")
    applied = next(p for op, p in seen if op == "workspace-delta" and p["action"] == "apply")
    # 隔离之后的这一遍是严格的最后一遍；比对与落位说的是同一遍。
    assert planned["final"] is True and applied["final"] is True
    assert "tolerant" not in planned and "tolerant" not in applied
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"
    assert (moved / "added.txt").read_text() == "源上新加的"
    assert (moved / "same.txt").read_text() == "没变"
    assert not (moved / "stale.txt").exists()
    # 基准自己的依赖目录与 .env 还在（整包复制会把它们连目录一起换掉）。
    assert (moved / "node_modules/dep.js").exists() and (moved / ".env").exists()
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))
    assert not list((tmp_path / "source").glob(".coreman-transfer-*"))
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["owned"] is True and info["partial"] is False


@pytest.mark.parametrize("stale", ["source", "target"])
async def test_changed_worktrees_travel_whole_when_a_node_cannot_restore_saved_changes(
    client, db_session, monkeypatch, tmp_path, stale
):
    """任一端节点不报 worktree_uncommitted：增量同步照旧把有改动的 worktree 整棵带上。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    old_id = target.id if stale == "target" else old.id
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == old_id:
            result = {k: v for k, v in result.items() if k != "worktree_uncommitted"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    exports = [p for op, p in seen if op == "workspace-export"]
    assert exports and all(p["delta"] is True for p in exports)
    assert not any("worktree_uncommitted" in p for p in exports)


@pytest.mark.parametrize("why", ["setting-off", "no-setting", "old-target", "old-source"])
async def test_delta_sync_is_not_used_without_the_setting_or_the_capability(
    client, db_session, monkeypatch, tmp_path, why
):
    """开关关着（默认）、或任一端节点不报 workspace_delta：发给节点的命令和今天完全一样。"""
    from coreman.core.bots import workspace_transfer

    setting = {"setting-off": "off", "no-setting": None}.get(why, "on")
    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting=setting
    )
    stale = target.id if why == "old-target" else old.id if why == "old-source" else None
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == stale:
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    expected = list(FULL_COPY_CALLS)
    if why == "old-source":
        # 开关开着、目标支持：要先问源节点一次才知道它不支持，多的只有复制之前的这一条 ping。
        at = [operation for operation, _, _ in expected].index("workspace-export")
        expected.insert(at, ("ping", (), {}))
    # 操作、顺序、每次带的字段与参数都和今天一样。
    assert _call_shapes(seen, bot, tmp_path) == expected
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"
    # 整目录替换：基准上不随迁移的东西没了，和今天一样。
    assert not (moved / "node_modules").exists() and not (moved / ".env").exists()


async def test_delta_sync_needs_a_baseline_on_the_target(client, db_session, monkeypatch, tmp_path):
    """目标目录是空的（第一次换到这台）：没有可比的基准，照旧整包复制。"""
    import shutil

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    shutil.rmtree(tmp_path / "destination" / bot.bot_key)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    operations = [op for op, _ in seen]
    assert "workspace-delta" not in operations and "workspace-finish" in operations
    assert not any("delta" in p for _, p in seen)
    assert (tmp_path / "destination" / bot.bot_key / "added.txt").exists()


@pytest.mark.parametrize("step", ["export", "plan", "pack", "apply", "garbled-plan"])
async def test_delta_sync_failure_falls_back_to_the_full_copy(
    client, db_session, monkeypatch, tmp_path, step
):
    """增量这一遍哪一步没做成都一样：同一次切换里改走整包复制，结果与今天的整包复制相同。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    broke = []

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        hit = payload.get("delta") is True and (
            (step == "export" and operation == "workspace-export")
            or (step == "pack" and operation == "workspace-pack" and payload["action"] == "create")
            or (step in ("plan", "apply") and payload.get("action") == step)
        )
        if hit:
            seen.append((operation, payload))
            broke.append(operation)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="迁移文件不完整或校验失败"
            )
        result = await real(relay, cipher, operation, payload)
        if step == "garbled-plan" and payload.get("action") == "plan":
            broke.append(operation)
            return {**result, "need": "everything"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert len(broke) == 1
    operations = [op for op, _ in seen]
    assert operations.index(broke[0]) < operations.index("workspace-finish")
    # 没做完的那一遍留下的暂存目录让目标节点删掉了。
    assert ("workspace-delta", "abort") in _workspace_steps(seen)
    # 改走的整包复制和开关关着时一样：没有任何增量的字段。
    after = seen[operations.index("workspace-import") :]
    assert not any({"delta", "tolerant", "final"} & set(p) for _, p in after)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    # 目标目录被整个换掉：增量做到一半留下的东西不会被当成好的副本。
    assert not (moved / "node_modules").exists() and not (moved / ".env").exists()
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is False
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))


async def test_half_applied_delta_pass_is_replaced_by_the_full_copy(
    client, db_session, monkeypatch, tmp_path
):
    """落位做到一半节点断了（目标目录已经半新半旧、标着 partial）：整包复制照样把它整个换掉。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    moved = tmp_path / "destination" / bot.bot_key
    marker = moved / ".coreman-workspace.json"
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "apply":
            seen.append((operation, payload))
            (moved / "changed.txt").write_text("写了一半")
            marker.write_text(
                json.dumps({**json.loads(marker.read_text()), "syncing": payload["transfer_id"]})
            )
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert steps.index(("workspace-delta", "apply")) < steps.index(("workspace-finish", None))
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    assert not (moved / "node_modules").exists()
    assert "syncing" not in json.loads(marker.read_text())


async def test_delta_sync_pulls_directly_between_nodes_in_the_same_zone(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    try:
        response = await _copy_switch(client, db_session, bot, target)
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert ("workspace-unpack", "fetch") in steps and ("workspace-delta", "apply") in steps
    assert ("workspace-pack", "read") not in steps and ("workspace-finish", None) not in steps
    export = next(p for op, p in seen if op == "workspace-export")
    assert export["limits"] == "direct" and export["delta"] is True
    assert (tmp_path / "destination" / bot.bot_key / "changed.txt").read_text() == "新内容"


async def test_delta_sync_carries_the_session_mirror_like_the_full_copy(
    client, db_session, monkeypatch, tmp_path
):
    """会话状态镜像开着：.coreman-state/ 随这一遍到目标，每一步都带参数；目标上过期的镜像不留；
    镜像到了、两端都认可的会话不再逐个搬。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    calls: list = []
    _record_relays(monkeypatch, calls)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude/22222222-2222-4222-8222-222222222222"
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    calls.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    steps = [p for op, p in seen if op.startswith("workspace-") and op != "workspace-info"]
    steps = [p for p in steps if "delta" in p]
    # 增量这一遍的每一步都带着这个参数，两端节点才放行镜像目录。
    assert len(steps) >= 6 and all(p.get("state_mirror") is True for p in steps)
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()
    assert not stale.exists()
    operations = [op for op, _ in seen]
    assert "workspace-finish" not in operations
    assert "session-export" not in operations and "session-import" not in operations
    # 先问源节点，再问目标节点，都在文件落位之后。
    asked = [relay for op, _, relay in calls if op == "session-mirror-status"]
    assert asked == [old.id, target.id]
    assert operations.index("session-mirror-status") > max(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid and str(row.inherited_from) == sid
    # 目标上的下一轮开始前，会话从带过来的镜像恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, sid) == "restored"


async def test_a_pass_that_is_not_the_last_never_carries_the_mirror(
    db_session, monkeypatch, tmp_path
):
    """镜像只随最后一遍走：不是最后一遍的，调用方要了也不带（那时会话还可能在被重写）。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    await _mirrored_claude_session(db_session, bot, agents[old.id])
    moved = tmp_path / "destination" / bot.bot_key
    pings = [await workspace_transfer.call_agent(relay, None, "ping") for relay in (old, target)]
    assert all(ping["workspace_state"] == 1 for ping in pings)
    seen.clear()
    result = await workspace_delta.run_pass(
        bot,
        old,
        target,
        str(moved),
        None,
        transfer_id=str(uuid.uuid4()),
        source_ping=pings[0],
        target_ping=pings[1],
        final=False,
        with_state=True,
    )
    assert result.mirrors == frozenset() and result.files == 2
    assert not any("state_mirror" in p for _, p in seen)
    assert all(p.get("tolerant") is True for op, p in seen if op.startswith("workspace-"))
    assert not (moved / ".coreman-state").exists()


async def test_stale_mirror_on_the_target_is_cleared_even_when_no_mirror_travels(
    client, db_session, monkeypatch, tmp_path
):
    """镜像开关关着：增量同步也不留目标上次的镜像（整包复制会把它连目录一起换掉），会话照旧逐个搬。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude" / sid
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert not any("state_mirror" in p for _, p in seen)
    assert not (moved / ".coreman-state").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations
    await db_session.refresh(bot)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_files_that_change_or_vanish_while_packing_do_not_restart_the_switch(
    client, db_session, monkeypatch, tmp_path
):
    """隔离之后仍有后台进程在写文件：变了的只重取那几个，一遍增量做完，会话镜像照带。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    source = tmp_path / "source" / bot.bot_key
    (source / "gone.txt").write_text("马上就删")
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-pack" and (payload or {}).get("action") == "create":
            (source / "changed.txt").write_text("打包途中又改了一次")
            (source / "gone.txt").unlink(missing_ok=True)
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    exports = [p for op, p in seen if op == "workspace-export"]
    assert len(exports) == 1 and exports[0]["state_mirror"] is True
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "打包途中又改了一次"
    assert not (moved / "gone.txt").exists()


@pytest.mark.parametrize("delta", ["on", "off"])
@pytest.mark.parametrize("step", ["pack", "land"])
async def test_a_pass_cut_off_by_a_node_restart_is_done_again(
    client, db_session, monkeypatch, tmp_path, delta, step
):
    """节点接了命令之后重启：这一遍从头再做，仍是原来那种搬法，切换照样成功。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting=delta
    )
    cut = {
        ("pack", "on"): ("workspace-pack", "create"),
        ("pack", "off"): ("workspace-pack", "create"),
        ("land", "on"): ("workspace-delta", "apply"),
        ("land", "off"): ("workspace-unpack", "extract"),
    }[step, delta]
    real = workspace_transfer.call_agent
    broken: list[bool] = []

    async def call(relay, cipher, operation, payload=None):
        if (operation, (payload or {}).get("action")) == cut and not broken:
            broken.append(True)
            raise workspace_transfer.AgentError("连接中断", code="control_lost")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert broken == [True]
    exports = [p for op, p in seen if op == "workspace-export"]
    assert [p.get("delta") for p in exports] == [True if delta == "on" else None] * 2
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"
    assert not (moved / "stale.txt").exists()
    assert not list((tmp_path / "source").glob(".coreman-transfer-*"))
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))


async def test_direct_pull_goes_on_after_the_source_restarts(
    client, db_session, monkeypatch, tmp_path
):
    """目标正要拉时源节点重启，登记的包没了：请源节点重新开放后接着拉，不改走平台中转。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    (tmp_path / "source" / bot.bot_key / "big.bin").write_bytes(os.urandom(1024 * 1024))
    real = workspace_transfer.call_agent
    restarted: list[bool] = []

    async def call(relay, cipher, operation, payload=None):
        if (payload or {}).get("action") == "fetch" and not restarted:
            restarted.append(True)
            stage = next((tmp_path / "source").glob(".coreman-transfer-*"))
            agents[old.id].direct.withdraw(next(stage.glob("*.tar.gz"), stage / "pack.tar.gz"))
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    seen.clear()
    try:
        response = await _copy_switch(client, db_session, bot, target)
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert steps.count(("workspace-unpack", "fetch")) == 2
    assert steps.count(("workspace-pack", "serve")) == 1
    assert ("workspace-pack", "read") not in steps
    moved = tmp_path / "destination" / bot.bot_key / "big.bin"
    assert moved.read_bytes() == (tmp_path / "source" / bot.bot_key / "big.bin").read_bytes()


async def test_delta_sync_retries_without_the_mirror_when_it_changes_while_packing(
    client, db_session, monkeypatch, tmp_path
):
    """与整包复制同一条规则：带着镜像打包时节点报「源文件在复制时发生变化」，不带镜像重来一遍；
    重来的仍是增量，镜像没到目标，会话照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent
    raised: list[bool] = []

    async def call(relay, cipher, operation, payload=None):
        if (
            operation == "workspace-pack"
            and (payload or {}).get("action") == "create"
            and (payload or {}).get("state_mirror") is True
        ):
            seen.append((operation, payload))
            raised.append(True)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail="源文件在复制时发生变化，请重试",
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert raised == [True]
    exports = [p for op, p in seen if op == "workspace-export"]
    assert [p.get("delta") for p in exports] == [True, True]
    assert exports[0].get("state_mirror") is True and "state_mirror" not in exports[1]
    second = [i for i, (op, _) in enumerate(seen) if op == "workspace-export"][1]
    after = seen[second:]
    assert not any("state_mirror" in p for _, p in after)
    operations = [op for op, _ in after]
    assert "workspace-finish" not in operations and "workspace-delta" in operations
    # 两遍用的是不同的迁移标识，前一遍的暂存目录让目标节点删掉了。
    plans = [
        p["transfer_id"] for op, p in seen if op == "workspace-delta" and p["action"] == "plan"
    ]
    assert len(set(plans)) == 2
    assert ("workspace-delta", "abort") in _workspace_steps(seen[:second])
    assert "session-mirror-status" not in operations and "session-import" in operations
    moved = tmp_path / "destination" / bot.bot_key
    assert not (moved / ".coreman-state").exists()
    await db_session.refresh(bot)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_other_pack_failures_fall_back_to_the_full_copy_with_its_own_mirror_rule(
    client, db_session, monkeypatch, tmp_path
):
    """别的打包失败不重试增量：改走整包复制（镜像照整包复制的规矩带）。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-pack" and payload.get("delta") and payload["action"] == "create":
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="迁移超过大小限制"
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    exports = [p for op, p in seen if op == "workspace-export"]
    assert [p.get("delta") for p in exports] == [True, None]
    assert exports[1].get("state_mirror") is True
    operations = [op for op, _ in seen]
    assert "workspace-finish" in operations and "session-export" not in operations
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()


async def test_assistant_switch_ignores_delta_sync(client, db_session, tmp_path, monkeypatch):
    """个人助理换运行时不带目录内容：开关开着也一样，不出清单、不比对。"""
    from coreman.core.db.models import Setting

    bot, _, target, agents, seen = await _assistant_agents(
        client, db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    await db_session.commit()
    response = await _switch(client, bot, target)
    assert response.status_code == 200, response.text
    operations = {op for op, _ in seen}
    assert not operations & {"workspace-export", "workspace-delta", "workspace-skills"}


async def test_existing_mode_refuses_a_directory_left_half_synced(
    client, db_session, monkeypatch, tmp_path
):
    """「使用已有目录」要的是员工上次留下的样子：被没收尾的增量同步动过的目录不能直接用。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    source, moved = tmp_path / "source" / bot.bot_key, tmp_path / "destination" / bot.bot_key
    base = {"bot_id": str(bot.id), "delta": True}
    (source / "latest").symlink_to("same.txt")
    export = agents[old.id].dispatch(
        {"type": "workspace-export", "working_dir": str(source), **base}
    )
    here = {
        "type": "workspace-delta",
        "working_dir": str(moved),
        "transfer_id": str(uuid.uuid4()),
        **base,
    }
    # 一遍预同步只落了一个链接（文件没传到，宽容模式下跳过）之后切换被取消：目录标着同步到一半。
    agents[target.id].dispatch({**here, "action": "plan", "manifest": export["manifest"]})
    agents[target.id].dispatch({**here, "action": "apply", "tolerant": True})
    assert (moved / "latest").is_symlink() and (moved / "changed.txt").read_text() == "旧内容"
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is True
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await _switch(client, bot, target, workspace_mode="existing")
    assert response.status_code == 409, response.text
    assert "增量同步" in response.json()["message"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.workspace_state == "ready"
    # 复制当前文件仍然可以（增量或整包都会把它补齐），做完目录不再是半截的。
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert (moved / "added.txt").exists() and not (moved / "stale.txt").exists()
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(moved), "bot_id": str(bot.id)}
    )
    assert info["partial"] is False


@pytest.mark.parametrize("ending", ["done", "fallback", "failed"])
async def test_estimate_never_outlives_the_pass_it_was_made_for(
    db_engine, client, db_session, monkeypatch, tmp_path, ending
):
    """预计时间只在它估的那一遍进行时有：换成了、改走整包复制、切换失败，都撤掉。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    # 真的估计要有预同步的样本（任务 6）；这里直接给一个，只看它什么时候被撤掉。
    monkeypatch.setattr(workspace_delta, "estimate_seconds", lambda pending, sample: 30)
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)
    estimates: dict[str, object] = {}

    async def estimate():
        async with factory() as other:
            return (await other.get(Bot, bot.id)).workspace_eta

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "apply":
            estimates["pass"] = await estimate()
            if ending == "fallback":
                raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        if operation == "workspace-import":
            estimates["full-copy"] = await estimate()
        if operation == "ping" and ending == "failed" and "pass" in estimates:
            # 文件同步完了，之后部署记忆时节点连不上：这次切换失败。
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert (response.status_code == 200) is (ending != "failed"), response.text
    assert estimates["pass"] is not None
    if ending == "fallback":
        assert estimates["full-copy"] is None
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.workspace_eta is None
    assert bot.relay_server_id == (old.id if ending == "failed" else target.id)


async def test_estimate_is_withdrawn_when_the_switch_job_is_lost(db_session):
    from coreman.core.bots import workspace_transfer

    bot, old, _ = await seed_bot(db_session)
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    bot.workspace_eta = utcnow() + timedelta(seconds=90)
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is True
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.workspace_eta is None


async def test_delta_switch_fetches_a_session_still_held_by_an_earlier_instance(
    db_session, monkeypatch, tmp_path
):
    """只改绑定之后还没接过来的会话（原生记录在更早的实例上），再换到第三台时文件走的是增量：
    搬会话那一步原样照做——不从正要离开的实例导出它（那里至多是一份更旧的副本），从记号里的
    实例取、留着这个会话、去掉记号。"""
    from coreman.core.bots import switch_relay as domain
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, plain, actor = await _rebound_then(
        db_session, tmp_path, monkeypatch
    )
    await _stale_copy_on(agents, target, bot, plain)
    source_dir = bot.working_dir
    third = await _third_node(db_session, tmp_path, agents)
    # 第三台上有本员工上次留下的副本，增量同步开着。
    baseline = tmp_path / "third" / bot.bot_key
    agents[third.id].dispatch(
        {"type": "workspace-init", "working_dir": str(baseline), "bot_id": str(bot.id)}
    )
    (baseline / "stale.txt").write_text("源上已经删了")
    (Path(source_dir) / "added.txt").write_text("源上新加的")
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    await db_session.commit()
    original = workspace_transfer.call_agent
    exported: list[tuple[uuid.UUID, int]] = []

    async def noting(relay, cipher, operation, payload=None):
        if operation == "session-export" and plain in (payload or {}).get("sessions", []):
            exported.append((relay.id, len(seen)))
        return await original(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", noting)
    seen.clear()

    result = await domain.switch_relay(
        db_session, bot=bot, target=third, model=None, actor=actor, member_ids=set(), ip=None
    )
    await db_session.commit()

    assert result.rebind is False
    await db_session.refresh(bot)
    assert bot.relay_server_id == third.id and bot.working_dir == str(baseline)
    # 文件走的是增量，不是整包。
    steps = _workspace_steps(seen)
    assert ("workspace-delta", "apply") in steps and ("workspace-finish", None) not in steps
    assert (baseline / "added.txt").exists() and not (baseline / "stale.txt").exists()
    # 这个会话只导出了一次：从原生记录所在的 old，在文件落位之后；正要离开的 target 上那份
    # 旧的没被导出。
    ((holder, at),) = exported
    assert holder == old.id
    assert at > max(i for i, (op, _) in enumerate(seen) if op == "workspace-delta")
    copied = agents[third.id].claude_project_dir(bot.working_dir) / f"{plain}.jsonl"
    assert copied.read_text() == NEWEST
    # 留着原来的会话、原生续，记号去掉了。
    rows = await _sessions_by_key(db_session, bot)
    assert str(rows["u2"].relay_session_id) == plain and rows["u2"].lineage == []
    assert str(rows["u2"].inherited_from) == plain
    assert await _raw_note_is_null(db_session, bot, "u2") is True


@pytest.mark.parametrize(
    "case",
    ["delta", "full-copy", "setting-off", "old-target", "node-error", "garbled-answer"],
)
async def test_skills_whose_files_arrived_are_not_reinstalled(
    client, db_session, monkeypatch, tmp_path, case
):
    import shutil

    from coreman.core.bots import switch_relay as switch_module
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import BotSkill, Skill, SkillSource

    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting="off" if case == "setting-off" else "on"
    )
    if case == "full-copy":
        # 第一次换到这台：没有基准，走整包复制；文件一样是按哈希核对过才落位的。
        shutil.rmtree(tmp_path / "destination" / bot.bot_key)
    source_row = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source_row)
    await db_session.flush()
    skills = {
        name: Skill(name=name, source_id=source_row.id, enabled=True)
        for name in ("query", "gone", "broken")
    }
    # 需要 OAuth 的 MCP 技能：.mcp.json 里的服务名按员工取。
    skills["docs"] = Skill(
        name="docs", source_id=source_row.id, enabled=True, install_type="mcp", mcp_oauth=True
    )
    db_session.add_all(skills.values())
    await db_session.flush()
    db_session.add_all(
        [
            BotSkill(bot_id=bot.id, skill_id=skills["query"].id, status="installed"),
            BotSkill(bot_id=bot.id, skill_id=skills["gone"].id, status="installed"),
            # 之前就装坏了的：文件在也照旧重装。
            BotSkill(
                bot_id=bot.id,
                skill_id=skills["broken"].id,
                status="failed",
                installed_at=utcnow(),
                install_failures=5,
            ),
            BotSkill(bot_id=bot.id, skill_id=skills["docs"].id, status="installed"),
        ]
    )
    await db_session.commit()
    source = tmp_path / "source" / bot.bot_key
    for name in ("query", "broken"):
        (source / ".agents/skills" / name).mkdir(parents=True)
        (source / ".agents/skills" / name / "SKILL.md").write_text(f"# {name}\n")
    server = f"docs-{bot.id.hex[:8]}"
    (source / ".mcp.json").write_text(json.dumps({"mcpServers": {server: {"url": "https://x"}}}))
    reinstalled = []

    async def reinstall(session, cipher, *, bot, rows, actor):
        reinstalled.extend(row.skill_id for row in rows)

    monkeypatch.setattr(switch_module, "reinstall_after_switch", reinstall)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-skills" and case == "node-error":
            seen.append((operation, payload or {}))
            raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id and case == "old-target":
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        if operation == "workspace-skills" and case == "garbled-answer":
            result = {**result, "present": "all"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text

    async def status(name):
        row = await db_session.get(BotSkill, (bot.id, skills[name].id), populate_existing=True)
        return row.status, row.error_message

    asked = [p for op, p in seen if op == "workspace-skills"]
    if case in ("delta", "full-copy"):
        # 文件在、原来就装好的两个不动；文件没到的、之前就装坏了的照旧重装。
        assert await status("query") == ("installed", None)
        assert await status("docs") == ("installed", None)
        assert sorted(reinstalled) == sorted([skills["gone"].id, skills["broken"].id])
        # 只问原来装好的；MCP 型带上按员工取的服务名。
        (payload,) = asked
        assert payload["working_dir"] == str(tmp_path / "destination" / bot.bot_key)
        assert sorted((item["name"], item["kind"]) for item in payload["skills"]) == [
            ("docs", "mcp"),
            ("gone", "git"),
            ("query", "git"),
        ]
        assert next(i for i in payload["skills"] if i["name"] == "docs")["server"] == server
        # 问在文件落位之后。
        operations = [op for op, _ in seen]
        placed = "workspace-finish" if case == "full-copy" else "workspace-delta"
        assert operations.index("workspace-skills") > operations.index(placed)
    else:
        # 开关关着、目标不支持、问不到、答得不像样：和今天一样，装过的全部重装。
        assert (await status("query"))[0] == "failed"
        assert sorted(reinstalled) == sorted(skill.id for skill in skills.values())
        assert len(asked) == (0 if case in ("setting-off", "old-target") else 1)
    assert (await status("gone"))[0] == "failed"
    # 换了节点：上一台攒下的连续失败次数清零，自动重试从头算间隔。
    broken = await db_session.get(BotSkill, (bot.id, skills["broken"].id), populate_existing=True)
    assert broken.install_failures == 0


def _ticking_clock(monkeypatch):
    """每看一次钟走一秒：各段用时都是确定的正数，不依赖真实的时钟。"""
    from coreman.core.bots import workspace_delta

    ticks = iter(range(1, 100000))
    monkeypatch.setattr(workspace_delta, "clock", lambda: float(next(ticks)))


async def _background_switch(db_session, bot, target, **kw):
    """后台切换作业做的那一步（worker 里的 RelaySwitchHandler 就是这样调的）。"""
    from coreman.core.bots import switch_relay

    result = await switch_relay.switch_relay(
        db_session,
        bot=bot,
        target=target,
        model=None,
        actor=await db_session.get(User, bot.created_by),
        member_ids=set(),
        ip=None,
        cipher=None,
        drain=True,
        **kw,
    )
    await db_session.commit()
    return result


async def test_two_pass_sync_fences_only_for_the_second_pass(
    db_engine, db_session, monkeypatch, tmp_path
):
    """管理台发起的后台切换：第一遍员工照常工作（只增不删），隔离之后只补这期间的变化。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    _ticking_clock(monkeypatch)
    monkeypatch.setattr(workspace_delta, "MIN_SAMPLE_BYTES", 1)
    source = tmp_path / "source" / bot.bot_key
    moved = tmp_path / "destination" / bot.bot_key
    real = workspace_transfer.call_agent
    states: list[tuple[str, str, str | None, bool, object]] = []
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta":
            # 另开一个会话看库里此刻的状态（切换流程自己的事务还没提交的看不到）。
            async with factory() as other:
                row = await other.get(Bot, bot.id)
                states.append(
                    (
                        payload["action"],
                        row.workspace_state,
                        row.workspace_phase,
                        (moved / "stale.txt").exists(),
                        row.workspace_eta,
                    )
                )
        result = await real(relay, cipher, operation, payload)
        if operation == "workspace-delta" and payload["action"] == "apply":
            if not payload["final"]:
                # 第一遍做完之后员工又改了一个文件。
                (source / "late.txt").write_text("第一遍之后写的")
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    result = await _background_switch(db_session, bot, target, presync=True)
    assert result.new_relay_id == target.id
    assert [(action, state) for action, state, *_ in states] == [
        ("plan", "ready"),
        ("apply", "ready"),
        ("plan", "migrating"),
        ("apply", "migrating"),
    ]
    assert states[0][2] == workspace_delta.PRESYNC_PHASE
    assert states[2][2].startswith("同步改动的文件（预同步已用")
    # 第一遍不删东西：源上已经没有的文件到最后一遍比对时还在，最后一遍才删。
    assert states[2][3] is True and not (moved / "stale.txt").exists()
    packs = [
        sorted(e["path"] for e in p["manifest"])
        for op, p in seen
        if op == "workspace-pack" and p["action"] == "create"
    ]
    assert packs == [["added.txt", "changed.txt"], ["late.txt"]]
    for action in ("plan", "apply"):
        flags = [
            (p.get("tolerant"), p.get("final"))
            for op, p in seen
            if op == "workspace-delta" and p["action"] == action
        ]
        assert flags == [(True, False), (None, True)]
    assert (moved / "late.txt").read_text() == "第一遍之后写的"
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert bot.workspace_phase is None
    # 第二遍算出要传多少之后（落位之前）记下了预计时间；比对时还没有，换完就撤掉。
    assert [eta is not None for *_, eta in states] == [False, False, False, True]
    assert bot.workspace_eta is None


async def test_session_mirror_travels_with_the_second_pass_only(db_session, monkeypatch, tmp_path):
    """第一遍时会话还在跑、镜像还会被重写：镜像只随隔离之后那一遍走，问镜像状态也在那之后。"""
    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    moved = tmp_path / "destination" / bot.bot_key
    stale = moved / ".coreman-state/claude/22222222-2222-4222-8222-222222222222"
    stale.mkdir(parents=True)
    (stale / "manifest.json").write_text("{}")
    seen.clear()
    await _background_switch(db_session, bot, target, presync=True)
    first_apply = next(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    last_apply = max(
        i for i, (op, p) in enumerate(seen) if op == "workspace-delta" and p["action"] == "apply"
    )
    assert first_apply < last_apply
    # 第一遍的每一步都不带镜像参数。
    assert not any("state_mirror" in p for _, p in seen[: first_apply + 1])
    second = [p for op, p in seen[first_apply + 1 : last_apply + 1] if "delta" in p]
    assert second and all(p.get("state_mirror") is True for p in second)
    operations = [op for op, _ in seen]
    assert operations.index("session-mirror-status") > last_apply
    assert "session-export" not in operations
    assert (moved / ".coreman-state/claude" / sid / "manifest.json").exists()
    assert not stale.exists()


@pytest.mark.parametrize("case", ["automatic", "card", "setting-off"])
async def test_only_switches_started_from_the_console_presync(
    db_engine, db_session, monkeypatch, tmp_path, case
):
    """额度引发的切换（自动、限流卡片）不做预同步：一开始就隔离，只有隔离内那一遍。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting="off" if case == "setting-off" else "on"
    )
    real = workspace_transfer.call_agent
    states: list[str] = []
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-export":
            async with factory() as other:
                states.append((await other.get(Bot, bot.id)).workspace_state)
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    kw = {"automatic": {"automatic": True}, "card": {}, "setting-off": {"presync": True}}[case]
    await _background_switch(db_session, bot, target, **kw)
    assert states == ["migrating"]
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p["final"] for p in applies] == ([] if case == "setting-off" else [True])
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_eta is None


@pytest.mark.parametrize("outcome", ["rebound", "called-off"])
async def test_console_switch_to_an_instance_that_sees_the_same_directory_never_presyncs(
    db_session, monkeypatch, tmp_path, outcome
):
    """管理台发起的切换，目标看得到同一份工作目录：现场确认排在任何预同步之前，能只改绑定就只
    改绑定；锁住员工之后条件又不成立了（技能安装在排队）就照原来的流程换——还是同一份目录，
    没有东西可预同步。"""
    from coreman.core.bots import workspace_delta
    from coreman.core.db.models import Setting, Task

    bot, old, target, agents, seen, mirrored, plain = await _rebind_scene(
        db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    if outcome == "called-off":
        db_session.add(Task(bot_id=bot.id, kind="skill_install", status="queued", payload={}))
    await db_session.commit()
    asked: list[str] = []
    real = workspace_delta.presync

    async def presync(session, bot, source, target, directory, cipher, **kw):
        asked.append(directory)
        return await real(session, bot, source, target, directory, cipher, **kw)

    monkeypatch.setattr(workspace_delta, "presync", presync)
    result = await _background_switch(db_session, bot, target, presync=True)
    assert result.rebind is (outcome == "rebound")
    assert asked == []
    operations = [op for op, _ in seen]
    assert operations[: len(REBIND_OPERATIONS)] == REBIND_OPERATIONS
    assert not {"workspace-export", "workspace-delta", "workspace-pack"} & set(operations)
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    assert bot.workspace_phase is None


@pytest.mark.parametrize("automatic", [True, False])
async def test_quota_driven_switch_whose_incremental_pass_fails_completes_with_the_full_copy(
    db_session, monkeypatch, tmp_path, automatic
):
    """自动切换（与限流卡片）的作业：增量没做成，同一次隔离里改走今天的整包复制，照样换成。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-delta" and (payload or {}).get("action") == "plan":
            seen.append((operation, payload or {}))
            raise workspace_transfer.AgentError(
                "Agent 未完成操作",
                code="operation_failed",
                detail="目标目录里的文件过多，不能增量同步",
            )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    result = await _background_switch(db_session, bot, target, automatic=automatic)
    assert result.new_relay_id == target.id
    steps = _workspace_steps(seen)
    assert steps.index(("workspace-delta", "plan")) < steps.index(("workspace-finish", None))
    assert ("workspace-delta", "apply") not in steps
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容" and not (moved / "stale.txt").exists()
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_presync_can_be_cancelled_without_ever_fencing(db_session, monkeypatch, tmp_path):
    import asyncio

    from coreman.core.bots import workspace_transfer
    from coreman.core.errors import ApiError

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    cancelled = asyncio.Event()
    never = asyncio.Event()

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-export":
            cancelled.set()
            await never.wait()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    with pytest.raises(ApiError, match="切换已取消"):
        await asyncio.wait_for(
            workspace_transfer.prepare_switch(
                db_session,
                bot,
                target,
                None,
                directory=directory,
                drain=True,
                cancelled=cancelled,
                presync=True,
            ),
            30,
        )
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.relay_server_id == old.id
    assert bot.workspace_phase is None and bot.workspace_operation_id is None
    # 这一遍留在目标节点的暂存目录让它删掉了。
    assert ("workspace-delta", "abort") in _workspace_steps(seen)


async def test_a_switch_that_fails_after_presync_keeps_the_old_copy_registered(
    db_session, monkeypatch, tmp_path
):
    """预同步做完、进了隔离才失败：目标上那份旧副本换成了才算又在用，登记还在。"""
    from coreman.core.bots import stale_copies, switch_relay
    from coreman.core.db.models import WorkspaceCopy
    from coreman.core.errors import ApiError

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    directory = str(tmp_path / "destination" / bot.bot_key)
    await stale_copies.register(
        db_session, bot_id=bot.id, relay=target, working_dir=directory, now=utcnow()
    )
    await db_session.commit()

    async def deploy(*_args, **_kwargs):
        raise ApiError(502, 502, "记忆部署未完成，仍保留原运行时绑定")

    monkeypatch.setattr(memory_transfer, "deploy", deploy)
    with pytest.raises(switch_relay.SwitchError, match="记忆部署未完成"):
        await _background_switch(db_session, bot, target, presync=True)
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p["final"] for p in applies] == [False, True]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id and bot.workspace_state == "ready"
    kept = await db_session.scalars(select(WorkspaceCopy.working_dir))
    assert list(kept) == [directory]


@pytest.mark.parametrize("change", ["directory", "model", "busy", "deleted"])
async def test_presync_stops_when_the_employee_was_changed_meanwhile(
    db_engine, db_session, monkeypatch, tmp_path, change
):
    """预同步期间员工没被隔离，别的操作可以动它：动过就不接着换（换过去会盖掉那次改动）。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory
    from coreman.core.errors import ApiError

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    bot_id = bot.id
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "workspace-delta" and (payload or {}).get("action") == "apply":
            async with factory() as other:
                row = await other.get(Bot, bot_id)
                if change == "directory":
                    row.working_dir = row.working_dir + "-renamed"
                elif change == "model":
                    row.model = "claude-opus-5-6"
                elif change == "busy":
                    row.workspace_state = "busy"
                else:
                    await other.delete(row)
                await other.commit()
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    with pytest.raises(ApiError, match="迁移状态已变化"):
        await workspace_transfer.prepare_switch(
            db_session, bot, target, None, directory=directory, drain=True, presync=True
        )
    await db_session.rollback()
    assert sum(1 for op, p in seen if op == "workspace-delta") == 2  # 只有第一遍
    async with factory() as other:
        row = await other.get(Bot, bot_id)
        if change == "deleted":
            assert row is None
        else:
            # 没有隔离过，别人改的东西原样留着；「预同步」那句进度清掉了。
            assert row.relay_server_id == old.id and row.workspace_phase is None
            assert row.workspace_state == ("busy" if change == "busy" else "ready")
            assert row.workspace_operation_id is None


async def test_presync_node_calls_end_before_the_platform_stops_waiting(
    db_session, monkeypatch, tmp_path
):
    """预同步整体有 20 分钟，但每一条命令带的 deadline 都让节点在平台放弃等待之前停下：
    平台不等了节点却还占着操作锁，隔离之后的第一条命令就会排在它后面超时。"""
    from coreman.core.bots import workspace_transfer
    from coreman.core.relay import agent_client

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    directory = str(tmp_path / "destination" / bot.bot_key)
    await workspace_transfer.prepare_switch(
        db_session, bot, target, None, directory=directory, drain=True, presync=True
    )
    early = [p for _, p in seen if p.get("tolerant")]
    assert early and all(type(p.get("deadline")) is int for p in early)
    assert all(p["deadline"] <= agent_client.MAX_DEADLINE for p in early), early
    assert agent_client.MAX_DEADLINE + agent_client.DEADLINE_MARGIN < agent_client.SLOW_TIMEOUT


@pytest.mark.parametrize("failure", ["node-error", "timeout", "garbled"])
async def test_failed_presync_still_switches_with_one_fenced_pass(
    db_session, monkeypatch, tmp_path, failure
):
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    failed = []
    never = asyncio.Event()
    if failure == "timeout":
        monkeypatch.setattr(workspace_delta, "PRESYNC_TIMEOUT", 0.2)

    async def call(relay, cipher, operation, payload=None):
        # 只拦预同步的那一遍（tolerant）：它在 0.2 秒的时限里走到哪一步都一样，隔离之后那一遍
        # 永远照常。
        if operation == "workspace-delta" and (payload or {}).get("tolerant") and not failed:
            failed.append(operation)
            seen.append((operation, payload or {}))
            if failure == "node-error":
                raise workspace_transfer.AgentError("Agent 连接失败（ReadTimeout）")
            if failure == "timeout":
                await never.wait()
            return {"success": True, "need": [{"not": "a path"}]}
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    status, reused, _ = await workspace_transfer.prepare_switch(
        db_session, bot, target, None, directory=directory, drain=True, presync=True
    )
    assert reused is False
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p["final"] for p in applies] == [True]
    assert (tmp_path / "destination" / bot.bot_key / "added.txt").exists()
    # 没有可用的样本：不估时间。
    assert bot.workspace_eta is None


@pytest.mark.parametrize("why", ["not-ready", "assistant", "no-baseline", "old-node", "shared"])
async def test_presync_is_skipped_when_it_does_not_apply(
    client, db_session, monkeypatch, tmp_path, why
):
    """用不上预同步的几种情况：一个字节都不往目标写，接着照常进隔离。"""
    import shutil

    from coreman.core.bots import workspace_delta, workspace_transfer

    if why == "assistant":
        bot, old, target, agents, seen = await _assistant_agents(
            client, db_session, tmp_path, monkeypatch
        )
        from coreman.core.db.models import Setting

        db_session.add(Setting(key="workspace_delta_sync", value="on"))
        await db_session.commit()
    else:
        bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    directory = str(tmp_path / "destination" / bot.bot_key)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and why == "old-node" and relay.id == old.id:
            result = {k: v for k, v in result.items() if k != "workspace_delta"}
        if operation == "workspace-probe" and why == "shared" and payload["action"] == "check":
            # 目标说在它的目录里看得到源节点刚建的探测文件：两边是同一份目录。
            result = {**result, "found": True}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    if why == "not-ready":
        # 初始化失败的员工靠切换离开这个状态：不做预同步，直接进隔离。
        bot.workspace_state = "failed"
        await db_session.commit()
    if why == "no-baseline":
        shutil.rmtree(directory)
    seen.clear()
    assert await workspace_delta.presync(db_session, bot, old, target, directory, None) is None
    operations = [op for op, _ in seen]
    assert not {"workspace-export", "workspace-delta", "workspace-pack"} & set(operations)
    if why in ("not-ready", "assistant"):
        # 连节点都不问。
        assert operations == []
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_phase is None
    assert bot.workspace_state == ("failed" if why == "not-ready" else "ready")


async def test_presync_does_not_hold_the_employee_row_across_node_calls(
    db_engine, db_session, monkeypatch, tmp_path
):
    """预同步期间员工照常工作：节点调用发出去的时候，别的会话拿得到员工这一行的锁。"""
    from sqlalchemy import select

    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    factory = make_session_factory(db_engine)
    locked: list[str] = []

    async def call(relay, cipher, operation, payload=None):
        async with factory() as other:
            row = await other.scalar(
                select(Bot).where(Bot.id == bot.id).with_for_update(skip_locked=True)
            )
            if row is None:
                locked.append(operation)
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    await db_session.refresh(bot, with_for_update=True)
    directory = str(tmp_path / "destination" / bot.bot_key)
    result = await workspace_delta.presync(db_session, bot, old, target, directory, None)
    assert result is not None and result.files == 2 and not result.mirrors
    assert locked == []
    # 做完重新加了锁：调用方（switch_relay）接着在锁里进隔离。
    async with factory() as other:
        row = await other.scalar(
            select(Bot).where(Bot.id == bot.id).with_for_update(skip_locked=True)
        )
        assert row is None


async def test_release_fence_clears_the_presync_phase_left_without_a_live_deadline(db_session):
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, _ = await seed_bot(db_session)
    bot.workspace_phase = workspace_delta.PRESYNC_PHASE
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is False
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_state == "ready" and bot.relay_server_id == old.id
    assert bot.workspace_phase == "切换中断，原绑定已保留"
    assert bot.workspace_error == "切换中断，请重试"
    # 别的 ready 员工（没在预同步）不受影响。
    bot.workspace_phase, bot.workspace_error = None, None
    await db_session.commit()
    assert await workspace_transfer.release_fence(db_session, bot.id, "切换中断，请重试") is False
    await db_session.commit()
    await db_session.refresh(bot)
    assert bot.workspace_phase is None and bot.workspace_error is None


# ---- 增量同步单独限时，做不成时整包复制仍有完整的时间 ----


def _hang_on(real, seen, *steps):
    """`steps` 里的 (操作, action) 永远不回答（节点还占着操作锁）；别的照常转给真实节点。"""
    import asyncio

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if (operation, payload.get("action")) in steps:
            seen.append((operation, payload))
            await asyncio.Event().wait()
        return await real(relay, cipher, operation, payload)

    return call


@pytest.mark.parametrize("abort_hangs", [False, True])
async def test_delta_pass_that_never_answers_leaves_the_full_copy_its_whole_budget(
    client, db_session, monkeypatch, tmp_path, abort_hangs
):
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_delta, "DELTA_BUDGET", 0.3)
    monkeypatch.setattr(workspace_delta, "ABORT_TIMEOUT", 0.2)
    steps = [("workspace-delta", "plan")]
    if abort_hangs:
        steps.append(("workspace-delta", "abort"))
    call = _hang_on(workspace_transfer.call_agent, seen, *steps)
    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    restarted = []
    real_reschedule = asyncio.Timeout.reschedule

    def reschedule(self, when):
        # asyncio.timeout 进入时自己也调一次：只记增量这一遍开始之后、往后挪到 24 分钟以外的
        # 那一次（重新给满时限）。
        started = any(op == "workspace-delta" for op, _ in seen)
        if started and when is not None and when - asyncio.get_running_loop().time() > 24 * 60:
            restarted.append(when)
        return real_reschedule(self, when)

    monkeypatch.setattr(asyncio.Timeout, "reschedule", reschedule)
    # 回归时切换会一直等着：让测试失败，而不是挂住整个测试集。
    response = await asyncio.wait_for(_copy_switch(client, db_session, bot, target), 30)
    assert response.status_code == 200, response.text
    steps_seen = _workspace_steps(seen)
    assert steps_seen.count(("workspace-delta", "abort")) == 1
    assert ("workspace-finish", None) in steps_seen
    # 整包复制从现在起重新拿到完整的 25 分钟。
    assert len(restarted) == 1
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "新内容"


async def test_every_delta_call_carries_a_shrinking_deadline(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_delta

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    ticks = iter(range(0, 10_000, 7))
    monkeypatch.setattr(workspace_delta, "clock", lambda: float(next(ticks)))
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    calls = [
        (op, p)
        for op, p in seen
        if op in ("workspace-export", "workspace-delta", "workspace-pack", "workspace-unpack")
    ]
    assert calls and all(type(p.get("deadline")) is int and p["deadline"] >= 1 for _, p in calls)
    # 出清单、比对共用 DELTA_BUDGET；开始传之后改按整次切换的时限，单条命令仍不超过 MAX_DEADLINE。
    before = [p["deadline"] for _, p in calls[:2]]
    assert [op for op, _ in calls[:2]] == ["workspace-export", "workspace-delta"]
    assert workspace_delta.DELTA_BUDGET >= before[0] > before[1]
    after = [p["deadline"] for _, p in calls[2:]]
    assert after == sorted(after, reverse=True)
    assert after[0] == workspace_delta.MAX_DEADLINE


async def test_full_copy_after_a_failed_delta_pass_shows_its_own_first_step(
    db_session, monkeypatch, tmp_path
):
    """没做成改走整包复制：提示回到整包复制的第一步，不再说「同步改动的文件」。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if (payload or {}).get("action") == "plan":
            raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    capability = await real(target, None, "ping")
    restarted = []
    result = await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        directory,
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=None,
        with_state=False,
        restart=lambda: restarted.append(True),
    )
    assert result is None and restarted == [True]
    await db_session.refresh(bot)
    assert bot.workspace_phase == workspace_transfer.COPY_PHASE


async def test_fence_window_after_a_fallback_is_the_shared_constant(
    db_session, monkeypatch, tmp_path
):
    """增量没做成改走整包复制时，隔离期限用的是和隔离时同一个时长（一处定义）。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    monkeypatch.setattr(workspace_transfer, "FENCE_WINDOW", timedelta(hours=2))

    async def call(relay, cipher, operation, payload=None):
        if (payload or {}).get("action") == "plan":
            raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    directory = str(tmp_path / "destination" / bot.bot_key)
    capability = await real(target, None, "ping")
    result = await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        directory,
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=None,
        with_state=False,
        restart=lambda: None,
    )
    assert result is None
    await db_session.refresh(bot)
    assert bot.workspace_deadline > utcnow() + timedelta(minutes=100)


async def test_budget_expiring_during_the_estimate_commit_lets_the_commit_finish(
    db_session, monkeypatch, tmp_path
):
    """M4：这一遍的时限正好在提交估计时间时到：提交照样做完（不在中途被取消），随后照常改走
    整包复制，会话还能用。时限由提交自己拨到（不靠真实的时间赛跑）。"""
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real_timeout = asyncio.timeout
    budgets: list[asyncio.Timeout] = []

    def timeout(delay):
        made = real_timeout(delay)
        if delay == workspace_delta.DELTA_BUDGET:
            budgets.append(made)
        return made

    monkeypatch.setattr(asyncio, "timeout", timeout)
    real_commit = db_session.commit
    finished = []

    async def commit():
        if "预计" in (bot.workspace_phase or "") and not finished:
            # 时限就在这时到：先拨到现在，让出几轮事件循环（取消在这里落下），再真的提交。
            budgets[-1].reschedule(asyncio.get_running_loop().time())
            for _ in range(5):
                await asyncio.sleep(0)
            await real_commit()
            finished.append(True)
            return
        await real_commit()

    monkeypatch.setattr(db_session, "commit", commit)
    directory = str(tmp_path / "destination" / bot.bot_key)
    capability = await workspace_transfer.call_agent(target, None, "ping")
    sample = workspace_delta.Pass(
        files=1,
        size=10 * 1024 * 1024,
        removed=0,
        skipped=0,
        seconds=1.0,
        transfer_seconds=1.0,
        mirrors=frozenset(),
    )
    restarted = []
    result = await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        directory,
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=sample,
        with_state=False,
        restart=lambda: restarted.append(True),
    )
    # 开始传时一次、改走整包复制时一次。
    assert result is None and restarted == [True, True]
    assert finished == [True]
    await db_session.refresh(bot)
    assert bot.workspace_phase == workspace_transfer.COPY_PHASE


async def test_sync_fenced_never_runs_for_an_assistant(client, db_session, monkeypatch, tmp_path):
    from coreman.core.bots import workspace_delta
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _assistant_agents(
        client, db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    await db_session.commit()
    seen.clear()
    result = await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        str(tmp_path / "destination" / bot.bot_key),
        None,
        uuid.uuid4(),
        capability={"workspace_delta": 1, "workspace_pack": 1},
        baseline=True,
        presynced=None,
        with_state=False,
    )
    assert result is None and seen == []


async def test_plan_naming_a_path_outside_the_manifest_is_not_trusted(
    client, db_session, monkeypatch, tmp_path
):
    """目标说要一个源清单里没有的路径：这一遍不做，改走整包复制（落位本身其实做得成）。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if (payload or {}).get("action") == "plan":
            result = {**result, "need": [*result["need"], "ghost.txt"]}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert ("workspace-delta", "apply") not in steps and ("workspace-finish", None) in steps


async def test_delta_pass_reads_small_chunks_from_an_older_source(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == old.id:
            result = {k: v for k, v in result.items() if k != "workspace_read_raw"}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    reads = [p for op, p in seen if op == "workspace-pack" and p.get("action") == "read"]
    assert reads and all(
        p["delta"] and p["length"] <= workspace_transfer.LEGACY_READ_CHUNK for p in reads
    )


async def test_fault_on_the_direct_route_falls_back_to_the_full_copy(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if payload.get("delta") and payload.get("action") == "extract":
            seen.append((operation, payload))
            raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    try:
        response = await _copy_switch(client, db_session, bot, target)
    finally:
        for node in nodes:
            node.close()
    assert response.status_code == 200, response.text
    steps = _workspace_steps(seen)
    assert ("workspace-unpack", "fetch") in steps
    assert ("workspace-delta", "abort") in steps and ("workspace-finish", None) in steps


# ---- 预同步期间别的切换会被拒绝，预同步自己出任何错都不影响切换 ----


async def _paused_presync(db_engine, db_session, monkeypatch, tmp_path):
    """管理台发起的后台切换 A 停在预同步的落位之前（已经打好包、员工还在干活）。"""
    import asyncio

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    paused, resume = asyncio.Event(), asyncio.Event()
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "apply":
            if payload.get("tolerant"):
                paused.set()
                await resume.wait()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    job = asyncio.ensure_future(_background_switch(db_session, bot, target, presync=True))
    await asyncio.wait_for(paused.wait(), 30)
    return bot, old, target, job, resume, make_session_factory(db_engine)


async def _other_switch(factory, bot, target_id, *, kind, monkeypatch):
    """预同步期间另一条路上的切换（另开一个会话，就像另一个请求或作业）。"""
    from coreman.core.bots import rebind
    from coreman.core.bots import switch_relay as domain
    from coreman.core.db.models import Bot, RelayServer

    async with factory() as other:
        row = await other.get(Bot, bot.id)
        target = await other.get(RelayServer, target_id)
        actor = await other.get(User, row.created_by)
        kw: dict = {}
        if kind == "card":
            kw = {"drain": True}
        elif kind == "bind-only":
            # 只改绑定的条件都成立（取锁之前的现场确认说可以）。
            reached = []

            async def ready(*a, **k):
                return object()

            async def bound(*a, **k):
                reached.append(True)

            monkeypatch.setattr(rebind, "ready", ready)
            monkeypatch.setattr(domain, "rebind_bound", bound)
        try:
            await domain.switch_relay(
                other,
                bot=row,
                target=target,
                model="claude-opus-5-6" if kind == "model-only" else None,
                actor=actor,
                member_ids=set(),
                ip=None,
                cipher=None,
                **kw,
            )
        except domain.SwitchError:
            # 被拒绝时也要确认：只改绑定那一步根本没走到（别的地方拒绝的不算数）。
            if kind == "bind-only":
                assert reached == []
            raise
        finally:
            await other.rollback()
        if kind == "bind-only":
            assert reached == []


@pytest.mark.parametrize("kind", ["card", "sync", "bind-only", "model-only"])
async def test_switches_are_refused_while_a_presync_runs(
    db_engine, db_session, monkeypatch, tmp_path, kind
):
    """D1：A 在预同步、手里是旧版本的文件；这期间别的切换（限流卡片、同步切换、只改绑定、只换
    模型）都与隔离中的员工一样被拒绝，A 接着做完，目标目录里是最新的内容。"""
    import asyncio

    from coreman.core.bots import switch_relay as domain
    from coreman.core.bots import workspace_delta
    from coreman.core.db.models import Bot

    bot, old, target, job, resume, factory = await _paused_presync(
        db_engine, db_session, monkeypatch, tmp_path
    )
    source = tmp_path / "source" / bot.bot_key
    (source / "changed.txt").write_text("最新的内容")
    refused: domain.SwitchError | None = None
    try:
        try:
            await _other_switch(
                factory,
                bot,
                old.id if kind == "model-only" else target.id,
                kind=kind,
                monkeypatch=monkeypatch,
            )
        except domain.SwitchError as exc:
            refused = exc
        async with factory() as other:
            row = await other.get(Bot, bot.id)
            during = (row.workspace_phase, row.workspace_deadline, row.workspace_error)
    finally:
        resume.set()
    try:
        result = await asyncio.wait_for(job, 60)
    except domain.SwitchError:
        result = None
    # 先看文件：别的切换要是没被拒绝，A 落下的旧版本此刻就在已经在用的目录里。
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "changed.txt").read_text() == "最新的内容"
    assert refused is not None
    assert (refused.status, refused.message) == (409, "工作目录操作正在进行，请等待完成")
    assert during[0] == workspace_delta.PRESYNC_PHASE
    assert during[1] is not None and during[2] is None
    assert result is not None and result.new_relay_id == target.id
    await db_session.refresh(bot)
    assert bot.workspace_phase is None and bot.workspace_deadline is None


async def test_presync_marker_past_its_deadline_does_not_block(
    client, db_session, monkeypatch, tmp_path
):
    """D1：作业没了、时限也过了：标记不作数，下一个切换照常做（并覆盖掉那句进度）。"""
    from coreman.core.bots import workspace_delta

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    bot.workspace_phase = workspace_delta.PRESYNC_PHASE
    bot.workspace_deadline = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_phase is None


@pytest.mark.parametrize("caller", ["other-job", "owner", "expired"])
async def test_release_fence_leaves_a_live_presync_of_another_job_alone(db_session, caller):
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, _ = await seed_bot(db_session)
    deadline = utcnow() + timedelta(minutes=(-1 if caller == "expired" else 20))
    bot.workspace_phase, bot.workspace_deadline = workspace_delta.PRESYNC_PHASE, deadline
    await db_session.commit()
    released = await workspace_transfer.release_fence(
        db_session, bot.id, "切换中断，请重试", presync=caller == "owner"
    )
    await db_session.commit()
    await db_session.refresh(bot)
    assert released is False and bot.workspace_state == "ready"
    if caller == "other-job":
        assert bot.workspace_phase == workspace_delta.PRESYNC_PHASE
        assert bot.workspace_deadline is not None and bot.workspace_error is None
    else:
        assert bot.workspace_phase == "切换中断，原绑定已保留"
        assert bot.workspace_deadline is None and bot.workspace_error == "切换中断，请重试"


async def test_presync_failing_in_an_unexpected_way_still_switches(
    db_session, monkeypatch, tmp_path
):
    """D2：预同步里出了意料之外的错（这里是 AttributeError）：切换照常经隔离之后那一遍做完。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("tolerant"):
            seen.append((operation, payload))
            raise AttributeError("synthetic")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    result = await _background_switch(db_session, bot, target, presync=True)
    assert result.new_relay_id == target.id
    applies = [p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert [p.get("final") for p in applies] == [True]
    await db_session.refresh(bot)
    assert bot.workspace_phase is None and bot.workspace_deadline is None


# ---- 退回整包复制时隔离期限跟着延长；预同步期间不重新初始化 ----


async def test_fence_deadline_moves_with_the_fallback_full_copy(
    db_engine, db_session, monkeypatch, tmp_path
):
    """R5：增量这一遍用掉了 10 分钟才退回整包复制；整包复制做到原来那 30 分钟之后，另一个
    切换仍被拒绝（隔离没有作废）。"""
    import asyncio

    from coreman.core.bots import switch_relay as domain
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Bot
    from coreman.core.db.session import make_session_factory

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent
    paused, resume = asyncio.Event(), asyncio.Event()
    started = utcnow()
    real_now = workspace_transfer.utcnow

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if operation == "workspace-delta" and payload.get("action") == "plan":
            # 增量这一遍到第 10 分钟才失败。
            monkeypatch.setattr(
                workspace_delta, "utcnow", lambda: real_now() + timedelta(minutes=10)
            )
            raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
        if operation == "workspace-import":
            paused.set()
            await resume.wait()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    job = asyncio.ensure_future(_background_switch(db_session, bot, target))
    factory = make_session_factory(db_engine)
    refused = None
    deadline = None
    try:
        await asyncio.wait_for(paused.wait(), 30)
        async with factory() as other:
            row = await other.get(Bot, bot.id)
            deadline = row.workspace_deadline
        # 先看期限：没跟着延长的话，到第 31 分钟隔离就作废了，下面那个切换就不试了。
        assert row.workspace_state == "migrating"
        if deadline > started + timedelta(minutes=35):
            # 整包复制做到了第 31 分钟。
            monkeypatch.setattr(
                workspace_transfer, "utcnow", lambda: real_now() + timedelta(minutes=31)
            )
            try:
                await asyncio.wait_for(
                    _other_switch(factory, bot, target.id, kind="sync", monkeypatch=monkeypatch),
                    10,
                )
            except domain.SwitchError as exc:
                refused = exc
    finally:
        monkeypatch.setattr(workspace_transfer, "utcnow", real_now)
        resume.set()
        result = await asyncio.wait_for(job, 60)
    assert deadline is not None and deadline > started + timedelta(minutes=35)
    assert refused is not None
    assert (refused.status, refused.message) == (409, "工作目录操作正在进行，请等待完成")
    assert result.new_relay_id == target.id


async def test_initializing_is_refused_while_a_presync_runs(db_session):
    """M6：重新初始化会清掉预同步的进度与时限，让别的切换以为它不在了。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.errors import ApiError

    bot, old, _ = await seed_bot(db_session)
    deadline = utcnow() + timedelta(minutes=20)
    bot.workspace_phase, bot.workspace_deadline = workspace_delta.PRESYNC_PHASE, deadline
    await db_session.commit()
    with pytest.raises(ApiError) as refused:
        await workspace_transfer.initialize_workspace(db_session, bot, None)
    assert refused.value.status_code == 409
    assert bot.workspace_phase == workspace_delta.PRESYNC_PHASE
    assert bot.workspace_state == "ready"


async def _fenced(db_session, bot, old, target, tmp_path, restart):
    from coreman.core.bots import workspace_delta, workspace_transfer

    capability = await workspace_transfer.call_agent(target, None, "ping")
    return await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        str(tmp_path / "destination" / bot.bot_key),
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=None,
        with_state=False,
        restart=restart,
    )


async def test_the_callers_timeout_is_not_taken_for_the_delta_budget(
    db_session, monkeypatch, tmp_path
):
    """调用方的时限到了（不是这一遍自己的 DELTA_BUDGET）：照常往外抛，不当成「没做成」。"""
    import asyncio

    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    call = _hang_on(workspace_transfer.call_agent, seen, ("workspace-delta", "plan"))
    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    restarted = []
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):
            await _fenced(db_session, bot, old, target, tmp_path, lambda: restarted.append(1))
    assert restarted == []


async def test_restart_only_after_a_pass_was_attempted(db_session, monkeypatch, tmp_path):
    """源节点连 ping 都没通（一遍都没做）：退回整包复制，但不重新给满时限。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "ping" and relay.id == old.id:
            raise workspace_transfer.AgentError("Agent 连接失败（ConnectError）")
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    restarted = []
    result = await _fenced(db_session, bot, old, target, tmp_path, lambda: restarted.append(1))
    assert result is None and restarted == []


async def test_presync_clears_its_deadline_when_it_relocks(db_session, monkeypatch, tmp_path):
    from coreman.core.bots import workspace_delta

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    await db_session.refresh(bot, with_for_update=True)
    directory = str(tmp_path / "destination" / bot.bot_key)
    result = await workspace_delta.presync(db_session, bot, old, target, directory, None)
    assert result is not None
    assert bot.workspace_phase is None and bot.workspace_deadline is None


async def test_a_timeout_that_is_not_the_delta_budget_propagates(db_session, monkeypatch, tmp_path):
    """这一遍里某一步自己报了 TimeoutError（不是 DELTA_BUDGET 到点）：照旧往外抛。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _delta_agents(db_session, tmp_path, monkeypatch)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if (payload or {}).get("action") == "plan":
            raise TimeoutError
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    restarted = []
    with pytest.raises(TimeoutError):
        await _fenced(db_session, bot, old, target, tmp_path, lambda: restarted.append(1))
    assert restarted == []


# ---- 环境跟着走（workspace_env_carry）----


async def _declare_env(db_session, *relays, backend="claude"):
    """这些实例所在的节点声明能找出并带走依赖目录（心跳里的 workspace_env_v1）。"""
    from coreman.core.db.models import RuntimeNode

    for relay in relays:
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        node.capabilities = {
            **node.capabilities,
            backend: {**node.capabilities[backend], "workspace_env_v1": True},
        }
    await db_session.commit()


def _env_scene(source):
    """源目录里的一个 Node 项目和一个虚拟环境（都有锁文件）。"""
    import sys

    (source / "web/node_modules/left-pad").mkdir(parents=True)
    (source / "web/node_modules/left-pad/index.js").write_text("module.exports = 2\n")
    (source / "web/package-lock.json").write_text("{}")
    (source / "web/app.js").write_text("require('left-pad')\n")
    venv = source / "api/.venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (venv / "bin/python").symlink_to(sys.executable)
    (venv / "lib").mkdir()
    (venv / "lib/site.py").write_text("x = 1\n")
    (source / "api/uv.lock").write_text("version = 1\n")


ENV_CARRY = ["api/.venv", "web/node_modules"]


def _known_interpreter(monkeypatch):
    """测试用的解释器（sys.executable）所在的目录当作节点认得的解释器目录（同
    tests/unit/test_runtime_env_carry.py）。"""
    import sys

    from runtime_daemon import envsync

    folders = {os.path.dirname(sys.executable), os.path.dirname(os.path.realpath(sys.executable))}
    monkeypatch.setattr(
        envsync, "INTERPRETER_ROOTS", envsync.INTERPRETER_ROOTS + tuple(sorted(folders))
    )


async def _env_agents(
    db_session,
    tmp_path,
    monkeypatch,
    *,
    setting="on",
    delta="on",
    same_root=True,
    declare=True,
    known=True,
):
    """`_delta_agents` 加上 `_env_scene`；开关按 `setting` 设，两端节点都声明能力。

    一台机器上造不出「两台节点、同一个绝对路径」：`same_root` 为真时把目标节点对 probe 的回答里
    的目录路径改成源目录的，其余都是两个真实 Agent 自己的行为。`known` 为真时测试用的解释器
    算作节点认得的（见 `_known_interpreter`）。
    """
    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import Setting

    if known:
        _known_interpreter(monkeypatch)
    bot, old, target, agents, seen = await _delta_agents(
        db_session, tmp_path, monkeypatch, setting=delta
    )
    if setting is not None:
        db_session.add(Setting(key="workspace_env_carry", value=setting))
    await db_session.commit()
    if declare:
        await _declare_env(db_session, old, target)
    source = tmp_path / "source" / bot.bot_key
    _env_scene(source)
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if same_root and operation == "workspace-env" and (payload or {}).get("action") == "probe":
            result = {**result, "root": str(source)}
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    seen.clear()
    return bot, old, target, agents, seen


def _intercept(monkeypatch, handler):
    """在已经接好的假节点前面再套一层：`handler(relay, operation, payload, result)` 可以改回答，
    返回 None 表示不改；抛异常就是这一步失败。"""
    from coreman.core.bots import workspace_transfer

    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        early = handler(relay, operation, payload, None)
        if early is not None:
            return early
        result = await real(relay, cipher, operation, payload)
        changed = handler(relay, operation, payload, result)
        return result if changed is None else changed

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)


def _carries(seen):
    """带了 carry 的调用：（操作, 动作, carry）。"""
    return [(op, p.get("action"), p["carry"]) for op, p in seen if "carry" in p]


def _env_shapes(seen, bot, tmp_path):
    """与 `_call_shapes` 同样的写法，但不要求只有一个迁移标识（预同步与最后一遍各用各的）。"""
    places = {
        str(tmp_path / "source" / bot.bot_key): "source",
        str(tmp_path / "destination" / bot.bot_key): "target",
    }
    shapes = []
    for operation, payload in seen:
        kept = {key: payload[key] for key in _STABLE if key in payload}
        if "working_dir" in payload:
            kept["working_dir"] = places.get(payload["working_dir"], payload["working_dir"])
        if "manifest" in payload:
            kept["paths"] = sorted(entry["path"] for entry in payload["manifest"])
        shapes.append((operation, tuple(sorted(payload)), kept))
    return shapes


# `_env_scene` 这个场景下、没有本期改动时实际发给节点的每一次调用（写法同 FULL_COPY_CALLS）。
# 依赖目录不在里面：今天它们不随换运行时走。
_ENV_ALL = [
    ".claude/skills",
    ".gitignore",
    "AGENTS.md",
    "CLAUDE.md",
    "added.txt",
    "api/uv.lock",
    "big.bin",
    "changed.txt",
    "same.txt",
    "web/app.js",
    "web/package-lock.json",
]
_ENV_NEW = ["added.txt", "api/uv.lock", "changed.txt", "web/app.js", "web/package-lock.json"]
ENV_OFF_DELTA_CALLS = [
    ("ping", (), {}),
    ("workspace-info", ("bot_id", "working_dir"), {"working_dir": "target"}),
    ("ping", (), {}),
    ("ping", (), {}),
    ("workspace-probe", _PROBE, {"action": "create", "working_dir": "source"}),
    ("workspace-probe", _PROBE, {"action": "check", "working_dir": "target"}),
    ("workspace-probe", _PROBE, {"action": "remove", "working_dir": "source"}),
    ("ping", (), {}),
    ("read-memory", ("bot_id", "working_dir"), {"working_dir": "source"}),
    ("ping", (), {}),
    (
        "workspace-export",
        ("bot_id", "deadline", "delta", "working_dir", "worktree_uncommitted"),
        {"delta": True, "working_dir": "source"},
    ),
    (
        "workspace-delta",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "final",
            "manifest",
            "transfer_id",
            "working_dir",
        ),
        {
            "action": "plan",
            "delta": True,
            "final": True,
            "paths": _ENV_ALL,
            "working_dir": "target",
        },
    ),
    (
        "workspace-pack",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "manifest",
            "refresh",
            "transfer_id",
            "working_dir",
        ),
        {"action": "create", "delta": True, "paths": _ENV_NEW, "working_dir": "source"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "delta", "length", "offset", "transfer_id", "working_dir"),
        {"action": "read", "delta": True, "offset": 0, "working_dir": "source"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "data", "deadline", "delta", "offset", "transfer_id", "working_dir"),
        {"action": "write", "delta": True, "offset": 0, "working_dir": "target"},
    ),
    (
        "workspace-unpack",
        ("action", "bot_id", "deadline", "delta", "hash", "size", "transfer_id", "working_dir"),
        {"action": "extract", "delta": True, "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "delta", "transfer_id", "working_dir"),
        {"action": "remove", "delta": True, "working_dir": "source"},
    ),
    (
        "workspace-delta",
        ("action", "bot_id", "content", "deadline", "delta", "final", "transfer_id", "working_dir"),
        {"action": "apply", "delta": True, "final": True, "working_dir": "target"},
    ),
    ("ping", (), {}),
]
ENV_OFF_PRESYNC_CALLS = [
    ("ping", (), {}),
    ("ping", (), {}),
    ("workspace-info", ("bot_id", "working_dir"), {"working_dir": "target"}),
    ("ping", (), {}),
    ("ping", (), {}),
    ("workspace-probe", _PROBE, {"action": "create", "working_dir": "source"}),
    ("workspace-probe", _PROBE, {"action": "check", "working_dir": "target"}),
    ("workspace-probe", _PROBE, {"action": "remove", "working_dir": "source"}),
    (
        "workspace-export",
        ("bot_id", "deadline", "delta", "tolerant", "working_dir", "worktree_uncommitted"),
        {"delta": True, "tolerant": True, "working_dir": "source"},
    ),
    (
        "workspace-delta",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "final",
            "manifest",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {
            "action": "plan",
            "delta": True,
            "final": False,
            "paths": _ENV_ALL,
            "tolerant": True,
            "working_dir": "target",
        },
    ),
    (
        "workspace-pack",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "manifest",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {
            "action": "create",
            "delta": True,
            "paths": _ENV_NEW,
            "tolerant": True,
            "working_dir": "source",
        },
    ),
    (
        "workspace-pack",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "length",
            "offset",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {"action": "read", "delta": True, "offset": 0, "tolerant": True, "working_dir": "source"},
    ),
    (
        "workspace-unpack",
        (
            "action",
            "bot_id",
            "data",
            "deadline",
            "delta",
            "offset",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {"action": "write", "delta": True, "offset": 0, "tolerant": True, "working_dir": "target"},
    ),
    (
        "workspace-unpack",
        (
            "action",
            "bot_id",
            "deadline",
            "delta",
            "hash",
            "size",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {"action": "extract", "delta": True, "tolerant": True, "working_dir": "target"},
    ),
    (
        "workspace-pack",
        ("action", "bot_id", "deadline", "delta", "tolerant", "transfer_id", "working_dir"),
        {"action": "remove", "delta": True, "tolerant": True, "working_dir": "source"},
    ),
    (
        "workspace-delta",
        (
            "action",
            "bot_id",
            "content",
            "deadline",
            "delta",
            "final",
            "tolerant",
            "transfer_id",
            "working_dir",
        ),
        {
            "action": "apply",
            "delta": True,
            "final": False,
            "tolerant": True,
            "working_dir": "target",
        },
    ),
]


async def test_env_carry_brings_matching_dependency_directories_with_the_fenced_pass(
    client, db_session, monkeypatch, tmp_path
):
    import sys

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    # 先问源节点有哪些依赖目录，再问目标节点，然后才出清单。
    steps = [(op, p.get("action")) for op, p in seen if op.startswith("workspace-")]
    assert steps.index(("workspace-env", "scan")) < steps.index(("workspace-env", "probe"))
    assert steps.index(("workspace-env", "probe")) < steps.index(("workspace-export", None))
    assert steps.count(("workspace-env", "scan")) == steps.count(("workspace-env", "probe")) == 1
    # 带着依赖目录的这一遍，给节点的时限不超过隔离内时限的一部分（剩下的留给不带重做）。
    from coreman.core.bots import workspace_delta

    export = next(p for op, p in seen if op == "workspace-export")
    assert 0 < export["deadline"] <= workspace_delta.DELTA_BUDGET * workspace_delta.CARRY_SHARE
    probe = next(p for op, p in seen if op == "workspace-env" and p["action"] == "probe")
    assert probe["paths"] == ENV_CARRY and probe["interpreters"] == [sys.executable]
    # 这一遍的每一步都带着同一份名单，两端节点的排除规则才对得上。
    assert _carries(seen) == [
        ("workspace-export", None, ENV_CARRY),
        ("workspace-delta", "plan", ENV_CARRY),
        ("workspace-pack", "create", ENV_CARRY),
        ("workspace-pack", "read", ENV_CARRY),
        ("workspace-unpack", "write", ENV_CARRY),
        ("workspace-unpack", "extract", ENV_CARRY),
        ("workspace-pack", "remove", ENV_CARRY),
        ("workspace-delta", "apply", ENV_CARRY),
    ]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "web/node_modules/left-pad/index.js").read_text() == "module.exports = 2\n"
    assert os.readlink(moved / "api/.venv/bin/python") == sys.executable
    assert (moved / "api/.venv/lib/site.py").exists()
    # 没点名的依赖目录（基准自己的那个）原样留着。
    assert (moved / "node_modules/dep.js").exists()
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


@pytest.mark.parametrize(
    "why", ["setting-off", "no-setting", "old-target", "source-not-declared", "target-not-declared"]
)
async def test_env_carry_changes_nothing_without_the_setting_or_the_capability(
    client, db_session, monkeypatch, tmp_path, why
):
    """开关关着（默认）、目标节点不报 workspace_env、或任一端的心跳没声明：发给节点的每一次调用
    ——操作、顺序、字段、参数——和没有这项功能时完全一样。"""
    from coreman.core.db.models import RuntimeNode

    setting = {"setting-off": "off", "no-setting": None}.get(why, "on")
    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, setting=setting
    )
    if why == "old-target":
        _intercept(
            monkeypatch,
            lambda relay, operation, payload, result: (
                {k: v for k, v in result.items() if k not in ("workspace_env", "platform")}
                if result is not None and operation == "ping" and relay.id == target.id
                else None
            ),
        )
    elif why in ("source-not-declared", "target-not-declared"):
        relay = old if why == "source-not-declared" else target
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        node.capabilities = {
            **node.capabilities,
            "claude": {**node.capabilities["claude"], "workspace_env_v1": False},
        }
        await db_session.commit()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert _env_shapes(seen, bot, tmp_path) == ENV_OFF_DELTA_CALLS
    moved = tmp_path / "destination" / bot.bot_key
    assert not (moved / "web/node_modules").exists() and not (moved / "api/.venv").exists()


async def test_env_carry_asks_an_undeclared_source_only_once_more(
    client, db_session, monkeypatch, tmp_path
):
    """心跳说源节点支持、现问却不支持（刚在 config.json 里关掉）：现问的那条 ping 就是增量同步
    本来要发的那条（回答传过去，不再问一次），调用与没有这项功能时完全一样。"""
    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    _intercept(
        monkeypatch,
        lambda relay, operation, payload, result: (
            {**result, "workspace_env": 0}
            if result is not None and operation == "ping" and relay.id == old.id
            else None
        ),
    )
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert _env_shapes(seen, bot, tmp_path) == ENV_OFF_DELTA_CALLS


async def test_two_pass_switch_is_unchanged_while_env_carry_is_off(
    db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, setting="off"
    )
    await _background_switch(db_session, bot, target, presync=True)
    # 第一遍已经把变了的文件送到：最后一遍没有东西要打包，别的与只做一遍时相同。
    second = [
        call
        for call in ENV_OFF_DELTA_CALLS
        if call[0] not in ("workspace-pack", "workspace-unpack")
    ]
    assert _env_shapes(seen, bot, tmp_path) == ENV_OFF_PRESYNC_CALLS + second


async def test_full_copy_never_carries_but_still_looks_at_the_dependency_directories(
    client, db_session, monkeypatch, tmp_path
):
    """增量同步关着：照旧整包复制，依赖目录不带（带走是增量同步的一个参数）；源节点还是要问的，
    为的是之后告诉员工哪些没带过来，目标节点就不用问了（反正不带）。"""
    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, delta="off"
    )
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert _carries(seen) == []
    expected = [
        (operation, keys, {**kept, "paths": _ENV_ALL} if "paths" in kept else kept)
        for operation, keys, kept in FULL_COPY_CALLS
    ]
    at = [operation for operation, _, _ in expected].index("workspace-export")
    # 多出来的两条：现问源节点一次（就是原来出清单之前的那条 ping 的位置），再问它一次依赖目录，
    # 都在出清单之前。
    expected[at:at] = [
        (
            "workspace-env",
            ("action", "bot_id", "working_dir"),
            {"action": "scan", "working_dir": "source"},
        ),
        ("ping", (), {}),
    ]
    assert _env_shapes(seen, bot, tmp_path) == expected
    assert not (tmp_path / "destination" / bot.bot_key / "web/node_modules").exists()
    await db_session.refresh(bot)
    assert {item["path"]: item["state"] for item in bot.workspace_env_note["left"]} == {
        "api/.venv": "missing",
        "web/node_modules": "missing",
    }


async def test_when_delta_sync_cannot_run_only_the_source_is_asked_and_the_copy_keeps_its_time(
    db_session, monkeypatch, tmp_path
):
    """目标上没有可比对的副本（增量同步做不成，反正整包复制）：只问源节点有哪些依赖目录（为了
    告诉员工），不问目标；问的时间不从整包复制的时限里扣——整包复制重新拿到完整的时限，隔离的
    期限跟着延长（与增量没做成改走整包复制时同一条规则）。"""
    from coreman.core.bots import workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    capability = await workspace_transfer.call_agent(target, None, "ping")
    seen.clear()
    restarted = []
    before = utcnow()
    synced, outcome = await workspace_env.sync_fenced(
        db_session,
        bot,
        old,
        target,
        str(tmp_path / "destination" / bot.bot_key),
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=False,
        presynced=None,
        with_state=False,
        restart=lambda: restarted.append(True),
    )
    assert synced is None
    assert [(op, p.get("action")) for op, p in seen] == [("ping", None), ("workspace-env", "scan")]
    assert restarted == [True]
    assert bot.workspace_deadline >= before + workspace_transfer.FENCE_WINDOW
    left = outcome.left(replaced=True)
    assert {item["path"]: item["state"] for item in left["left"]} == {
        "api/.venv": "missing",
        "web/node_modules": "missing",
    }


@pytest.mark.parametrize("why", ["other-path", "other-platform", "other-interpreter"])
async def test_env_carry_only_carries_what_would_work_on_the_target(
    client, db_session, monkeypatch, tmp_path, why
):
    import sys

    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, same_root=why != "other-path"
    )

    def change(relay, operation, payload, result):
        if result is None or relay.id != target.id:
            return None
        if why == "other-platform" and operation == "ping":
            return {**result, "platform": {**result["platform"], "arch": "another"}}
        if why == "other-interpreter" and operation == "workspace-env":
            return {**result, "interpreters": {sys.executable: "/usr/bin/another-python"}}
        return None

    _intercept(monkeypatch, change)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    moved = tmp_path / "destination" / bot.bot_key
    if why == "other-interpreter":
        # 解释器不是同一个的虚拟环境不带，别的照带。
        assert {tuple(carry) for _, _, carry in _carries(seen)} == {("web/node_modules",)}
        assert (moved / "web/node_modules/left-pad/index.js").exists()
    else:
        assert _carries(seen) == []
        assert not (moved / "web/node_modules").exists()
    assert not (moved / "api/.venv").exists()
    # 仍是增量同步，没有因此改走整包复制。
    assert "workspace-finish" not in [op for op, _ in seen]


@pytest.mark.parametrize("step", ["export", "plan", "apply"])
async def test_a_pass_that_fails_with_dependency_directories_is_repeated_without_them(
    client, db_session, monkeypatch, tmp_path, step
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    operation, action = {
        "export": ("workspace-export", None),
        "plan": ("workspace-delta", "plan"),
        "apply": ("workspace-delta", "apply"),
    }[step]
    failed = []

    def fail(relay, op, payload, result):
        if (
            result is None
            and "carry" in payload
            and (op, payload.get("action")) == (operation, action)
        ):
            failed.append(op)
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
            )
        return None

    _intercept(monkeypatch, fail)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    operations = [op for op, _ in seen]
    # 不带依赖目录再做一遍增量就成了：没有退到整包复制。
    assert "workspace-finish" not in operations
    # 带着依赖目录的那一遍只试了一次；之后出的清单不再带名单。
    assert failed == [operation]
    exports = [p.get("carry") for op, p in seen if op == "workspace-export"]
    assert exports == ([None] if step == "export" else [ENV_CARRY, None])
    applied = ["carry" in p for op, p in seen if op == "workspace-delta" and p["action"] == "apply"]
    assert applied == [False]
    if step == "apply":
        # 重做的那一遍用的是另一个迁移标识：目标节点不会把它当成上一遍的重发。
        plans = [
            p["transfer_id"] for op, p in seen if op == "workspace-delta" and p["action"] == "plan"
        ]
        assert len(plans) == 2 and plans[0] != plans[1]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "added.txt").read_text() == "源上新加的"
    assert not (moved / "stale.txt").exists()
    assert not list((tmp_path / "destination").glob(".coreman-transfer-*"))
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


@pytest.mark.parametrize("failing", ["scan", "probe", "hang"])
async def test_switch_goes_on_as_before_when_the_dependency_question_gets_no_answer(
    client, db_session, monkeypatch, tmp_path, failing
):
    import asyncio

    from coreman.core.bots import workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    never = asyncio.Event()
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        if operation == "workspace-env":
            if failing == "hang":
                await never.wait()
            if (payload or {}).get("action") == failing:
                raise workspace_transfer.AgentError(
                    "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
                )
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    monkeypatch.setattr(workspace_env, "ASK_SECONDS", 0.01)
    # 外面套一个宽松得多的时限：里面的时限失效时用例失败，而不是挂住整个测试进程。
    response = await asyncio.wait_for(_copy_switch(client, db_session, bot, target), 60)
    assert response.status_code == 200, response.text
    assert _carries(seen) == []
    # 除了多问的那几句，别的调用和没有这项功能时一样。
    rest = [shape for shape in _env_shapes(seen, bot, tmp_path) if shape[0] != "workspace-env"]
    assert rest == ENV_OFF_DELTA_CALLS


@pytest.mark.parametrize("where", ["fenced", "presync"])
async def test_a_pass_stuck_on_dependency_directories_only_uses_its_share_of_the_budget(
    db_session, monkeypatch, tmp_path, where
):
    """带着依赖目录的一遍卡住不动：它只占所在时限的一部分，到点不带再做一遍，两遍合起来仍在
    同一个时限里——不等整个时限耗完，也不因此退到整包复制。"""
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    # 时限本身不动（十分钟、二十分钟），只把带着依赖目录那一遍的份额压到一秒上下：足够走到
    # 第一条带着名单的调用，结果不随机器快慢变。
    monkeypatch.setattr(
        workspace_delta,
        "CARRY_SHARE",
        1
        / (workspace_delta.DELTA_BUDGET if where == "fenced" else workspace_delta.PRESYNC_TIMEOUT),
    )
    if where == "presync":
        monkeypatch.setattr(workspace_env, "FENCED_MAX_FILES", 0)
    never = asyncio.Event()
    real = workspace_transfer.call_agent
    stuck = []

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        if "carry" in payload:
            # 带着名单的第一条调用（出清单）就卡住。
            stuck.append(operation)
            await never.wait()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    # 外面套一个宽松的时限：份额失效时用例失败，而不是等上十分钟。
    await asyncio.wait_for(
        _background_switch(db_session, bot, target, presync=where == "presync"), 120
    )
    assert stuck == ["workspace-export"]
    assert "workspace-finish" not in [op for op, _ in seen]
    applied = [
        (p["final"], "carry" in p)
        for op, p in seen
        if op == "workspace-delta" and p["action"] == "apply"
    ]
    assert applied == ([(True, False)] if where == "fenced" else [(False, False), (True, False)])
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_inside_the_fence_large_dependency_directories_are_not_carried(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_env

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    # 两个目录各两三项：把上限压到只放得下小的那个。
    monkeypatch.setattr(workspace_env, "FENCED_MAX_FILES", 2)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert {tuple(carry) for _, _, carry in _carries(seen)} == {("web/node_modules",)}
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "web/node_modules").exists() and not (moved / "api/.venv").exists()


@pytest.mark.parametrize("fence_limit", [None, 2, 0])
async def test_presync_carries_dependency_directories_outside_the_fence(
    db_session, monkeypatch, tmp_path, fence_limit
):
    """管理台发起的切换：依赖目录第一遍就带（隔离之外）。最后一遍再带一次预同步带过的，但目标
    要把带的目录重新列一遍、算一遍哈希，所以合计也不能超过隔离之内的上限：放不下的这一遍不带，
    目标上留着预同步那份（可能不全），记下来让员工核对。"""
    from coreman.core.bots import workspace_env

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    if fence_limit is not None:
        # 2：只放得下项数少的 node_modules；0：一个都放不下。
        monkeypatch.setattr(workspace_env, "FENCED_MAX_FILES", fence_limit)
    await _background_switch(db_session, bot, target, presync=True)
    plans = [
        (p["final"], p.get("tolerant"), p.get("carry"))
        for op, p in seen
        if op == "workspace-delta" and p["action"] == "plan"
    ]
    fenced = {None: ENV_CARRY, 2: ["web/node_modules"], 0: None}[fence_limit]
    assert plans == [(False, True, ENV_CARRY), (True, None, fenced)]
    await db_session.refresh(bot)
    note = bot.workspace_env_note
    stale = {
        None: [],
        2: [{"path": "api/.venv", "manager": "uv", "lock": "uv.lock", "state": "stale"}],
        0: [
            {"path": "api/.venv", "manager": "uv", "lock": "uv.lock", "state": "stale"},
            {
                "path": "web/node_modules",
                "manager": "npm",
                "lock": "package-lock.json",
                "state": "stale",
            },
        ],
    }[fence_limit]
    assert (note["left"] if note is not None else []) == stale
    packs = [
        sorted(e["path"] for e in p["manifest"])
        for op, p in seen
        if op == "workspace-pack" and p["action"] == "create"
    ]
    # 依赖目录里的文件在第一遍就到了；最后一遍没有东西要传。
    assert len(packs) == 1 and "web/node_modules/left-pad/index.js" in packs[0]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "web/node_modules/left-pad/index.js").exists()
    assert (moved / "api/.venv/lib/site.py").exists()
    # 两遍各问一次（隔离前后目录可能变了）。
    asked = [p["action"] for op, p in seen if op == "workspace-env"]
    assert asked == ["scan", "probe", "scan", "probe"]


async def test_presync_that_fails_with_dependency_directories_still_presyncs_the_rest(
    db_session, monkeypatch, tmp_path
):
    """带着依赖目录的第一遍没做成：不带再做一遍，不能因为它丢掉预同步、把活都压进隔离里。"""
    from coreman.core.bots import workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_env, "FENCED_MAX_FILES", 0)
    failed = []

    def fail(relay, op, payload, result):
        if result is None and "carry" in payload and op == "workspace-delta":
            failed.append(payload["action"])
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
            )
        return None

    _intercept(monkeypatch, fail)
    await _background_switch(db_session, bot, target, presync=True)
    steps = [
        (p["action"], p["final"], "carry" in p)
        for op, p in seen
        if op == "workspace-delta" and p["action"] in ("plan", "apply")
    ]
    # 带着名单的比对被拒绝了一次；之后第一遍不带名单重做，最后一遍照常。
    assert failed == ["plan"]
    assert steps == [
        ("plan", False, False),
        ("apply", False, False),
        ("plan", True, False),
        ("apply", True, False),
    ]
    packs = [
        sorted(e["path"] for e in p["manifest"])
        for op, p in seen
        if op == "workspace-pack" and p["action"] == "create"
    ]
    # 变了的文件仍是在第一遍（隔离之外）传的。
    assert packs == [_ENV_NEW]
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_assistant_switch_ignores_env_carry(client, db_session, tmp_path, monkeypatch):
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _assistant_agents(
        client, db_session, tmp_path, monkeypatch
    )
    db_session.add(Setting(key="workspace_delta_sync", value="on"))
    db_session.add(Setting(key="workspace_env_carry", value="on"))
    await db_session.commit()
    await _declare_env(db_session, old, target)
    response = await _switch(client, bot, target)
    assert response.status_code == 200, response.text
    assert "workspace-env" not in {op for op, _ in seen}
    assert _carries(seen) == []


async def test_env_carry_is_never_wanted_for_an_assistant(db_session, monkeypatch, tmp_path):
    """`wanted` 自己就拒绝个人助理，不靠调用方先把它们分出去（预检也经过这里）。"""
    from types import SimpleNamespace

    from coreman.core.bots import workspace_env

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    assert await workspace_env.wanted(db_session, bot, old, target) is True
    assert await workspace_env.wanted(
        db_session, SimpleNamespace(kind="assistant"), old, target
    ) is (False)
    assert seen == []


@pytest.mark.parametrize("how", ["shared-storage", "existing-directory"])
async def test_switch_that_copies_nothing_does_not_look_at_dependency_directories(
    client, db_session, monkeypatch, tmp_path, how
):
    """同一份目录（共享盘）或「使用已有目录」：没有东西要带，一句都不多问。"""
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=how == "shared-storage"
    )
    for key in ("workspace_delta_sync", "workspace_env_carry"):
        db_session.add(Setting(key=key, value="on"))
    await db_session.commit()
    await _declare_env(db_session, old, target)
    _env_scene(tmp_path / "source" / bot.bot_key)
    if how == "existing-directory":
        agents[target.id].dispatch(
            {
                "type": "workspace-init",
                "working_dir": str(tmp_path / "destination" / bot.bot_key),
                "bot_id": str(bot.id),
            }
        )
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={
            "relay_server_id": str(target.id),
            "workspace_mode": "copy" if how == "shared-storage" else "existing",
        },
        headers={"If-Match": str(bot.version)},
    )
    assert response.status_code == 200, response.text
    assert "workspace-env" not in {op for op, _ in seen}
    assert _carries(seen) == []


async def test_rebind_only_switch_does_not_look_at_dependency_directories(
    client, db_session, monkeypatch, tmp_path
):
    """只改绑定换的是同一份目录：环境本来就在，本期的东西一样都不发生。"""
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, _, _ = await _rebind_scene(db_session, tmp_path, monkeypatch)
    for key in ("workspace_delta_sync", "workspace_env_carry"):
        db_session.add(Setting(key=key, value="on"))
    await db_session.commit()
    await _declare_env(db_session, old, target)
    _env_scene(tmp_path / "source" / bot.bot_key)
    seen.clear()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert [op for op, _ in seen] == REBIND_OPERATIONS


# ---- 环境跟着走：没带过去的依赖目录随绑定记到员工身上 ----


async def test_switch_records_the_dependency_directories_it_left_behind(
    client, db_session, monkeypatch, tmp_path
):
    """一个带到了、一个没带（解释器不是同一个）：没带的那个随绑定记下，带着换到的实例与目录。"""
    import sys

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    _intercept(
        monkeypatch,
        lambda relay, operation, payload, result: (
            {**result, "interpreters": {sys.executable: None}}
            if result is not None and operation == "workspace-env" and relay.id == target.id
            else None
        ),
    )
    before = utcnow()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    note = bot.workspace_env_note
    assert note["left"] == [
        {"path": "api/.venv", "manager": "uv", "lock": "uv.lock", "state": "missing"}
    ]
    assert (note["more"], note["truncated"]) == (0, False)
    assert note["relay"] == str(target.id) == str(bot.relay_server_id)
    assert note["dir"] == bot.working_dir == str(tmp_path / "destination" / bot.bot_key)
    from datetime import datetime

    assert before <= datetime.fromisoformat(note["at"]) <= utcnow()


async def test_switch_that_carried_everything_clears_an_older_note(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    bot.workspace_env_note = {"relay": str(old.id), "dir": bot.working_dir, "left": []}
    await db_session.commit()
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.workspace_env_note is None


@pytest.mark.parametrize("route", ["retried-without", "full-copy"])
async def test_note_says_whether_an_old_copy_is_still_on_the_target(
    client, db_session, monkeypatch, tmp_path, route
):
    """带着依赖目录的一遍没做成：增量不带再做的，目标上原有的那份还在（可能对不上）；最后走了
    整包复制的，目标目录整个换掉了，一份都不在。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    baseline = tmp_path / "destination" / bot.bot_key
    (baseline / "web/node_modules/left-pad").mkdir(parents=True)
    (baseline / "web/node_modules/left-pad/index.js").write_text("module.exports = 1\n")

    def fail(relay, op, payload, result):
        if result is None and op == "workspace-delta" and payload["action"] == "plan":
            if "carry" in payload or route == "full-copy":
                raise workspace_transfer.AgentError(
                    "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
                )
        return None

    _intercept(monkeypatch, fail)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    states = {item["path"]: item["state"] for item in bot.workspace_env_note["left"]}
    if route == "full-copy":
        assert states == {"api/.venv": "missing", "web/node_modules": "missing"}
        assert not (baseline / "web/node_modules").exists()
    else:
        # 两个都试过带、那一遍没成：都按「可能留着半截」算。
        assert states == {"api/.venv": "stale", "web/node_modules": "stale"}
        assert (baseline / "web/node_modules/left-pad/index.js").read_text() == (
            "module.exports = 1\n"
        )


@pytest.mark.parametrize("why", ["setting-off", "question-unanswered"])
async def test_switch_leaves_the_note_alone_when_it_did_not_look(
    client, db_session, monkeypatch, tmp_path, why
):
    """开关关着、或这次没问到：员工身上那一列不动（不清也不写）。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, setting="off" if why == "setting-off" else "on"
    )
    earlier = {"relay": str(old.id), "dir": bot.working_dir, "left": [], "at": "x"}
    bot.workspace_env_note = earlier
    await db_session.commit()
    if why == "question-unanswered":

        def fail(relay, op, payload, result):
            if result is None and op == "workspace-env":
                raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
            return None

        _intercept(monkeypatch, fail)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.workspace_env_note == earlier


async def test_rebind_only_switch_leaves_the_note_alone(client, db_session, monkeypatch, tmp_path):
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, _, _ = await _rebind_scene(db_session, tmp_path, monkeypatch)
    for key in ("workspace_delta_sync", "workspace_env_carry"):
        db_session.add(Setting(key=key, value="on"))
    earlier = {"relay": str(old.id), "dir": bot.working_dir, "left": [], "at": "x"}
    bot.workspace_env_note = earlier
    await db_session.commit()
    await _declare_env(db_session, old, target)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    # 记的是上一个实例：留着也不作数（见 workspace_env.current_note）。
    assert bot.workspace_env_note == earlier


# ---- 预检：换过去之后要重新授权的 MCP 技能、依赖目录预计怎么处理 ----


async def _preview(client, db_session, bot, target, **body):
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    response = await client.post(
        f"/api/admin/bots/{bot.id}/workspace/switch-preview",
        json={"relay_server_id": str(target.id), **body},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _oauth_skills(db_session, bot, old, target):
    """五个装着的技能：两个 MCP（需要 OAuth）分别授权在当前实例和别处，一个 MCP 没授权过，
    一个 MCP 不需要 OAuth（却留着一条授权记录），一个不是 MCP。"""
    from coreman.core.db.models import BotSkill, Skill, SkillSource

    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source)
    await db_session.flush()
    skills = {
        name: Skill(
            name=name,
            source_id=source.id,
            enabled=True,
            install_type="git" if name == "query" else "mcp",
            mcp_oauth=name not in ("query", "plain"),
        )
        for name in ("docs", "board", "wiki", "plain", "query")
    }
    db_session.add_all(skills.values())
    await db_session.flush()
    authorized = {"docs": old.id, "board": target.id, "plain": old.id}
    db_session.add_all(
        [
            BotSkill(
                bot_id=bot.id,
                skill_id=skill.id,
                status="installed",
                mcp_authorized_at=utcnow() if name in authorized else None,
                mcp_authorized_relay_id=authorized.get(name),
            )
            for name, skill in skills.items()
        ]
    )
    await db_session.commit()
    return skills


async def test_preview_lists_the_mcp_skills_authorized_on_the_instance_being_left(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    skills = await _oauth_skills(db_session, bot, old, target)
    seen.clear()
    data = await _preview(client, db_session, bot, target)
    # 只列按平台的记录此刻授权在当前实例上的：换过去之后平台就不再认它（授权按实例记）。
    assert data["reauthorize"] == [{"skill_id": str(skills["docs"].id), "name": "docs"}]
    assert data["reauthorize_console"] is True
    # 只读库里的状态：预检发给节点的命令和原来一样，一条不多。
    assert [op for op, _ in seen] == ["ping", "workspace-info", "ping"]
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id


async def test_preview_says_when_reauthorizing_cannot_be_started_from_the_console(
    client, db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    await _oauth_skills(db_session, bot, old, target)
    _intercept(
        monkeypatch,
        lambda relay, operation, payload, result: (
            {**result, "mcp_oauth": 0}
            if result is not None and operation == "ping" and relay.id == target.id
            else None
        ),
    )
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    data = await _preview(client, db_session, bot, target)
    assert [item["name"] for item in data["reauthorize"]] == ["docs"]
    assert data["reauthorize_console"] is False


async def test_preview_of_a_rebind_only_switch_still_lists_reauthorization(
    client, db_session, monkeypatch, tmp_path
):
    """只改绑定不搬文件，但实例换了：MCP 授权照样要重新做；依赖目录不涉及。"""
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen, _, _ = await _rebind_scene(db_session, tmp_path, monkeypatch)
    db_session.add(Setting(key="workspace_env_carry", value="on"))
    await db_session.commit()
    await _declare_env(db_session, old, target)
    await _oauth_skills(db_session, bot, old, target)
    data = await _preview(client, db_session, bot, target, target_directory=bot.working_dir)
    assert data["rebind"] is True and data["env"] == "off"
    assert [item["name"] for item in data["reauthorize"]] == ["docs"]


@pytest.mark.parametrize("setting", ["on", "off", None])
async def test_preview_predicts_what_happens_to_dependency_directories(
    client, db_session, monkeypatch, tmp_path, setting
):
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, setting=setting
    )
    monkeypatch.setattr(agent_client, "call_agent", workspace_transfer.call_agent)
    seen.clear()
    data = await _preview(client, db_session, bot, target)
    # 两台节点上的目录路径不同（这里是两个临时目录）：预计不带，员工换过去之后重装。
    assert data["env"] == ("reinstall" if setting == "on" else "off")
    assert data["reauthorize"] == []
    # 预检不为这件事多问节点一句（有哪些依赖目录要到切换时才问）。
    assert "workspace-env" not in [op for op, _ in seen]


LINUX_TAG = {"os": "linux", "arch": "x86_64", "libc": "glibc-2.39"}


@pytest.mark.parametrize(
    "case,expected",
    [
        ("all-match", "carry"),
        ("other-platform", "reinstall"),
        ("other-path", "reinstall"),
        ("no-baseline", "reinstall"),
        ("delta-off", "reinstall"),
        ("setting-off", "off"),
        ("source-offline", "off"),
        ("old-target", "off"),
        ("not-declared", "off"),
    ],
)
async def test_dependency_prediction_matrix(db_session, monkeypatch, tmp_path, case, expected):
    """预计能带：开关都开着、两端都支持、平台标签相同、目录路径相同、目标上有可比对的副本。
    少一样就是预计不带；这项功能用不上时不提。"""
    from coreman.core.bots import workspace_env

    bot, old, target, agents, seen = await _env_agents(
        db_session,
        tmp_path,
        monkeypatch,
        setting="off" if case == "setting-off" else "on",
        delta="off" if case == "delta-off" else "on",
        declare=case != "not-declared",
    )
    ping = {"workspace_env": 1, "workspace_delta": 1, "workspace_pack": 1, "platform": LINUX_TAG}
    target_ping = dict(ping)
    if case == "other-platform":
        target_ping["platform"] = LINUX_TAG | {"arch": "aarch64"}
    if case == "old-target":
        target_ping.pop("workspace_env")
    seen.clear()
    result = await workspace_env.preview(
        db_session,
        bot,
        old,
        target,
        "/srv/elsewhere" if case == "other-path" else bot.working_dir,
        source_ping=None if case == "source-offline" else ping,
        target_ping=target_ping,
        baseline=case != "no-baseline",
    )
    assert result == expected
    assert seen == []


async def _env_fenced(db_session, bot, old, target, tmp_path, *, with_state=False, presynced=None):
    """直接做隔离之后那一遍，带着 ENV_CARRY。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    capability = await workspace_transfer.call_agent(target, None, "ping")
    return await workspace_delta.sync_fenced(
        db_session,
        bot,
        old,
        target,
        str(tmp_path / "destination" / bot.bot_key),
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=presynced,
        with_state=with_state,
        carry=ENV_CARRY,
    )


async def test_a_mirror_change_while_carrying_drops_the_carry_too(
    db_session, monkeypatch, tmp_path
):
    """带着镜像和依赖目录的一遍碰上源文件途中变了：重来的那一遍两样都不带——依赖目录不会因此
    再拿一份时限，把整个 DELTA_BUDGET 用完。"""
    import asyncio

    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_delta, "CARRY_SHARE", 1 / workspace_delta.DELTA_BUDGET)
    real = workspace_delta.run_pass
    passes = []

    async def run_pass(*args, **kw):
        passes.append((list(kw["carry"]), kw["with_state"]))
        if kw["carry"]:
            if len(passes) == 1:
                raise workspace_transfer.MirrorChanged
            # 再带一次就卡住：只有份额到点才放得开。
            await asyncio.Event().wait()
        return await real(*args, **kw)

    monkeypatch.setattr(workspace_delta, "run_pass", run_pass)
    synced = await asyncio.wait_for(
        _env_fenced(db_session, bot, old, target, tmp_path, with_state=True), 60
    )
    assert synced is not None
    assert passes == [(ENV_CARRY, True), ([], False)]
    assert "workspace-finish" not in [op for op, _ in seen]


async def test_the_pass_without_dependency_directories_gets_the_whole_budget(
    db_session, monkeypatch, tmp_path
):
    """带着依赖目录的一遍卡到自己的时间窗用完：不带重做的那一遍从开始起有完整的 DELTA_BUDGET，
    不只是剩下的那一点——没有这项功能时做得成的增量，不会因此变成整包复制。"""
    import asyncio

    from coreman.core.bots import workspace_delta

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    # 时限压到三秒（带着依赖目录的时间窗一秒半）。不带的那一遍做完之后，拖到原来整个时限的终点
    # 之后才交回：比原来留给它的长，比一个完整的时限短。
    monkeypatch.setattr(workspace_delta, "DELTA_BUDGET", 3.0)
    loop = asyncio.get_running_loop()
    real = workspace_delta.run_pass
    passes, started = [], []

    async def run_pass(*args, **kw):
        passes.append(list(kw["carry"]))
        if kw["carry"]:
            started.append(loop.time())
            await asyncio.Event().wait()
        result = await real(*args, **kw)
        await asyncio.sleep(started[0] + workspace_delta.DELTA_BUDGET + 0.1 - loop.time())
        return result

    monkeypatch.setattr(workspace_delta, "run_pass", run_pass)
    synced = await asyncio.wait_for(_env_fenced(db_session, bot, old, target, tmp_path), 60)
    assert passes == [ENV_CARRY, []]
    assert synced is not None
    assert "workspace-finish" not in [op for op, _ in seen]


async def test_presync_retry_without_dependency_directories_stays_within_the_presync_limit(
    db_session, monkeypatch, tmp_path
):
    """预同步在隔离之外、只为省时间：不带重做的那一遍仍在同一个 PRESYNC_TIMEOUT 里（节点拿到的
    时限是剩下的那些），不另外拿一份——到点就进隔离，由隔离之内那一遍补齐。"""
    from coreman.core.bots import workspace_delta, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    now = [0.0]
    monkeypatch.setattr(workspace_delta, "clock", lambda: now[0])

    def fail(relay, op, payload, result):
        if (
            result is None
            and "carry" in payload
            and op == "workspace-delta"
            and payload.get("action") == "plan"
            and not payload["final"]
        ):
            # 带着依赖目录的那一遍用掉了预同步时限的九成才没做成。
            now[0] += workspace_delta.PRESYNC_TIMEOUT * 0.9
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
            )
        return None

    _intercept(monkeypatch, fail)
    await _background_switch(db_session, bot, target, presync=True)
    exports = [p for op, p in seen if op == "workspace-export" and p.get("tolerant")]
    assert ["carry" in p for p in exports] == [True, False]
    assert exports[1]["deadline"] == round(workspace_delta.PRESYNC_TIMEOUT * 0.1)


@pytest.mark.parametrize("why", ["question-unanswered", "setting-off"])
async def test_presynced_dependency_directories_are_noted_when_the_fence_cannot_look(
    db_session, monkeypatch, tmp_path, why
):
    """预同步带过依赖目录，隔离之后那一遍却没法再看（问不到节点、开关刚被关掉）：目标上留着
    预同步那份，没人再管它，可能不全——记下来让员工核对。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.db.models import Setting

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    if why == "question-unanswered":
        scans = []

        def fail(relay, op, payload, result):
            if result is None and op == "workspace-env" and payload["action"] == "scan":
                scans.append(True)
                if len(scans) > 1:
                    raise workspace_transfer.AgentError("Agent 未完成操作", code="operation_failed")
            return None

        _intercept(monkeypatch, fail)
    else:
        real = workspace_delta.run_pass

        async def run_pass(*args, **kw):
            result = await real(*args, **kw)
            if not kw["final"]:
                # 预同步做完之后有人把开关关了（随预同步收尾的提交一起生效）。
                (await db_session.get(Setting, "workspace_env_carry")).value = "off"
            return result

        monkeypatch.setattr(workspace_delta, "run_pass", run_pass)
    await _background_switch(db_session, bot, target, presync=True)
    carries = [
        (bool(p.get("tolerant")), p.get("carry")) for op, p in seen if op == "workspace-export"
    ]
    assert carries == [(True, ENV_CARRY), (False, None)]
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "web/node_modules/left-pad/index.js").exists()
    await db_session.refresh(bot)
    assert bot.workspace_env_note["left"] == [
        {"path": "api/.venv", "manager": "uv", "lock": "uv.lock", "state": "stale"},
        {
            "path": "web/node_modules",
            "manager": "npm",
            "lock": "package-lock.json",
            "state": "stale",
        },
    ]


async def test_presync_retry_without_dependency_directories_uses_a_new_stage(
    db_session, monkeypatch, tmp_path
):
    """带着依赖目录的第一遍没做成：丢掉的是那一遍的暂存，不带重做的那一遍换一个迁移标识——晚到的
    丢弃不会把重做的暂存删掉。"""
    from coreman.core.bots import workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    monkeypatch.setattr(workspace_env, "FENCED_MAX_FILES", 0)
    failed = []

    def fail(relay, op, payload, result):
        if (
            result is None
            and "carry" in payload
            and op == "workspace-delta"
            and payload.get("action") == "plan"
        ):
            failed.append(payload["transfer_id"])
            raise workspace_transfer.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
            )
        return None

    _intercept(monkeypatch, fail)
    await _background_switch(db_session, bot, target, presync=True)
    aborted = [
        p["transfer_id"] for op, p in seen if op == "workspace-delta" and p["action"] == "abort"
    ]
    plans = [
        p["transfer_id"]
        for op, p in seen
        if op == "workspace-delta" and p["action"] == "plan" and not p["final"]
    ]
    assert len(failed) == 1 and aborted == failed
    assert len(plans) == 1 and plans[0] != failed[0]
    applied = [
        p["transfer_id"] for op, p in seen if op == "workspace-delta" and p["action"] == "apply"
    ]
    assert applied[0] == plans[0]
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id and bot.workspace_state == "ready"


async def test_dropping_the_carry_resets_the_progress_shown(db_session, monkeypatch, tmp_path):
    """带着依赖目录的一遍估过时间又没做成：不带重做之前，估的时间去掉、提示回到这一遍开头的
    样子，并且已经提交。"""
    from coreman.core.bots import workspace_delta, workspace_transfer
    from coreman.core.bots.workspace_delta import Pass

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)

    def fail(relay, op, payload, result):
        if result is None and "carry" in payload and op == "workspace-delta":
            if payload.get("action") == "apply":
                raise workspace_transfer.AgentError(
                    "Agent 未完成操作", code="operation_failed", detail="工作区操作失败"
                )
        return None

    _intercept(monkeypatch, fail)
    real = workspace_delta.run_pass
    shown = []

    async def run_pass(*args, **kw):
        if not kw["carry"]:
            shown.append((bot.workspace_eta, bot.workspace_phase, bot in db_session.dirty))
        return await real(*args, **kw)

    monkeypatch.setattr(workspace_delta, "run_pass", run_pass)
    presynced = Pass(
        files=1,
        size=1024 * 1024,
        removed=0,
        skipped=0,
        seconds=3.0,
        transfer_seconds=1.0,
        mirrors=frozenset(),
    )
    synced = await _env_fenced(db_session, bot, old, target, tmp_path, presynced=presynced)
    assert synced is not None
    assert shown == [(None, "同步改动的文件（预同步已用 3 秒）", False)]


async def test_no_transaction_stays_open_while_the_nodes_are_asked(
    db_session, monkeypatch, tmp_path
):
    from coreman.core.bots import workspace_env, workspace_transfer

    bot, old, target, agents, seen = await _env_agents(db_session, tmp_path, monkeypatch)
    open_while_asking = []

    def watch(relay, op, payload, result):
        if result is None and op == "workspace-env":
            open_while_asking.append(db_session.in_transaction())
        return None

    _intercept(monkeypatch, watch)
    capability = await workspace_transfer.call_agent(target, None, "ping")
    await db_session.commit()
    synced, outcome = await workspace_env.sync_fenced(
        db_session,
        bot,
        old,
        target,
        str(tmp_path / "destination" / bot.bot_key),
        None,
        uuid.uuid4(),
        capability=capability,
        baseline=True,
        presynced=None,
        with_state=False,
    )
    assert synced is not None and outcome is not None
    assert open_while_asking == [False, False]


async def test_a_venv_whose_interpreter_the_nodes_do_not_know_is_never_carried(
    client, db_session, monkeypatch, tmp_path
):
    """虚拟环境的解释器不在节点认得的目录里：从头到尾都不带它，node_modules 照带。"""
    bot, old, target, agents, seen = await _env_agents(
        db_session, tmp_path, monkeypatch, known=False
    )
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    carries = [carry for _, _, carry in _carries(seen)]
    assert carries and all(carry == ["web/node_modules"] for carry in carries)
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / "web/node_modules/left-pad/index.js").exists()
    assert not (moved / "api/.venv").exists()


async def test_preview_says_which_tier_it_is_and_how_sessions_continue(
    app, client, db_session, monkeypatch
):
    """预检：这次切换属于候选分层里的哪一层，各会话换过去之后预计怎么接上（只看库里的状态）。"""
    from pydantic import SecretStr

    from coreman.core.bots import workspace_transfer
    from coreman.core.db.models import ChatSession

    bot, old, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    codex = await add_node_relay(db_session, name="other", provider="codex")
    db_session.add(
        ChatSession(
            bot_id=bot.id, session_key="zs", relay_session_id=uuid.uuid4(), backend="claude"
        )
    )
    await db_session.commit()
    seen: list[str] = []

    async def call(relay, cipher, operation, payload=None):
        assert operation in agent_client.OPERATIONS, operation
        seen.append(operation)
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        if operation == "workspace-info":
            return {"success": True, "exists": False, "empty": True, "owned": False}
        raise AssertionError(operation)

    monkeypatch.setattr(agent_client, "call_agent", call)
    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    async def preview(relay):
        response = await client.post(
            f"/api/admin/bots/{bot.id}/workspace/switch-preview",
            json={"relay_server_id": str(relay.id)},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]

    # 同一种 AI、另一台节点上的空目录：第 3 层，会话文件预计跟着搬过去。
    data = await preview(target)
    assert data["tier"] == 3
    assert data["sessions"] == {"native": 1, "summary": 0, "text": 0}
    # 这两项只看库里的状态，没有为它们多连节点：目标一次 ping、一次目录信息，原运行时一次 ping。
    assert seen == ["ping", "workspace-info", "ping"]
    # 另一种 AI：第 5 层，会话换新；没配摘要模型时首轮带对话原文，配了预计带接续摘要。
    data = await preview(codex)
    assert data["tier"] == 5
    assert data["sessions"] == {"native": 0, "summary": 0, "text": 1}
    cfg = app.state.settings
    cfg.handoff_summary_base_url = "https://llm.example.com/v1"
    cfg.handoff_summary_model = "demo-model"
    cfg.handoff_summary_api_key = SecretStr("k")
    assert (await preview(codex))["sessions"] == {"native": 0, "summary": 1, "text": 0}
    # 预检不改任何东西。
    await db_session.refresh(bot)
    assert bot.relay_server_id == old.id
