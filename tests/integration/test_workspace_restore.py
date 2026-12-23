"""原节点断了、接着用员工现成的一份工作目录：规则文档从备份取回来，记忆用平台存的，任务接着做。

目标节点是真的节点程序；原节点一律连不上。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import rules_backup, stale_copies, switch_relay, workspace_transfer
from coreman.core.bots.rules_backup import Stored
from coreman.core.bots.workspace_restore import Place, bring_rules
from coreman.core.config import reset_settings_cache
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotSkill,
    Memory,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillSource,
    Task,
    User,
    UserIdentity,
    WorkspaceCopy,
)
from coreman.core.db.session import make_session_factory
from coreman.core.errors import ApiError
from coreman.core.knowledge import memory_transfer
from coreman.core.relay import agent_client
from coreman.core.relay.agent_client import OFFLINE, AgentError
from coreman.core.settings_store import SettingsStore
from coreman.core.work_tasks import failover, service, wakeups
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from runtime_daemon.agent import Agent, OperationError
from tests.integration.auto_switch_helpers import other_relay, set_mode
from tests.integration.evacuate_helpers import crew, events, switch_tasks
from tests.integration.worker_helpers import MASTER, build_ctx

pytestmark = pytest.mark.usefixtures("runtime_settings")

NOW = datetime.now(UTC)
# 他三天前离开 node-2；备份里的规则一天前又变过。
LEFT = NOW - timedelta(days=3)
CHANGED = NOW - timedelta(days=1)


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """路径短的临时目录：Claude Code 按工作目录的路径给会话目录起名，太长时节点推算不出来。"""
    with tempfile.TemporaryDirectory(prefix="cm-") as raw:
        yield Path(raw).resolve()


class Nodes:
    """断了的 node-1，和在线的、跑着真的节点程序的 node-2。"""

    def __init__(self, bot: Bot, old: RelayServer, target: RelayServer, root: Path, home: Path):
        self.bot, self.old, self.target = bot, old, target
        self.agent = Agent(
            root=root, home=home, api_url="http://test", token="x" * 32, relay_id=str(target.id)
        )
        self.folder = root / bot.bot_key
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # 这些操作做到一半断开。
        self.lost: set[str] = set()

    async def __call__(
        self, relay: RelayServer, _cipher: object, operation: str, payload: dict | None = None
    ) -> dict[str, Any]:
        assert operation in agent_client.OPERATIONS, operation
        if relay.id != self.target.id:
            raise AgentError("Agent 连接失败（ConnectError）", code=OFFLINE)
        self.calls.append((operation, dict(payload or {})))
        if operation in self.lost:
            raise AgentError("Agent 连接失败（ReadError）", code="connection_lost")
        try:
            result = await asyncio.to_thread(
                self.agent.dispatch, {"type": operation, **(payload or {})}
            )
        except OperationError as exc:
            raise AgentError("节点没做成", code="operation_failed", detail=str(exc)) from exc
        except Exception as exc:
            raise AgentError("节点出错", code="execution_failed") from exc
        if result["success"] is not True:
            raise AgentError("节点没做成", code=result.get("code"))
        return result

    async def run(self, operation: str, **payload: Any) -> dict[str, Any]:
        where = {"working_dir": str(self.folder), "bot_id": str(self.bot.id)}
        return await self(self.target, None, operation, {**where, **payload})

    def written(self) -> list[str]:
        return [payload["path"] for name, payload in self.calls if name == "workspace-write"]

    async def rules(self, place: Place) -> None:
        self.calls.clear()
        await bring_rules(self.bot, self.target, None, str(self.folder), place)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
async def nodes(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Nodes:
    """员工原来在 node-1；几天前在 node-2 待过，那里留着整份的旧目录。"""
    (bot,), old, node = await crew(db_session)
    here, there = tmp_path / "source", tmp_path / "skills"
    here.mkdir()
    there.mkdir()
    node.workspace_root = str(here)
    bot.platform, bot.working_dir = "feishu", str(here / bot.bot_key)
    target = await other_relay(db_session, "node-2")
    spare = await db_session.get(RuntimeNode, target.runtime_node_id)
    assert spare is not None
    spare.workspace_root = str(there)
    made = Nodes(bot, old, target, there, tmp_path / "home")
    for module in (workspace_transfer, memory_transfer, agent_client):
        monkeypatch.setattr(module, "call_agent", made)
    await made.run("workspace-init", content="# 旧的说明\n")
    (made.folder / "docs").mkdir()
    (made.folder / "docs/guide.md").write_text("旧的指南\n")
    (made.folder / "docs/keys.md").write_text("真的密钥\n")
    (made.folder / "docs/gone.md").write_text("后来删掉的\n")
    await stale_copies.register(
        db_session, bot_id=bot.id, relay=target, working_dir=str(made.folder), now=LEFT
    )
    await db_session.commit()
    return made


@pytest.fixture
def backup(runtime_settings: None, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """备份仓库里这位员工的文档；改返回的字典就改了备份。"""
    monkeypatch.setenv("RULES_BACKUP_REPO", "company/rules")
    monkeypatch.setenv("RULES_BACKUP_TOKEN", "synthetic")
    reset_settings_cache()
    files = {
        "AGENTS.md": "# 新的说明\n",
        "docs/guide.md": "新的指南\n",
        "docs/keys.md": f"密钥 {rules_backup.REDACTED}\n",
        "docs/sub/more.md": "新加的\n",
    }

    async def stored(repo: str, token: str, bot_key: str) -> Stored:
        assert (repo, token) == ("company/rules", "synthetic")
        return Stored(dict(files), CHANGED if files else None)

    monkeypatch.setattr(rules_backup, "stored", stored)
    return files


# ---- 工作说明与文档 ----


async def test_an_old_copy_gets_the_rules_changed_since_the_employee_left(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    await nodes.rules(Place(live=False, left_at=LEFT))
    folder = nodes.folder
    assert (folder / "AGENTS.md").read_text() == "# 新的说明\n"
    assert os.readlink(folder / "CLAUDE.md") == "AGENTS.md"
    assert (folder / "docs/guide.md").read_text() == "新的指南\n"
    assert (folder / "docs/sub/more.md").read_text() == "新加的\n"
    # 备份时抹掉过密钥的不盖已有的；备份里没有的不动。
    assert (folder / "docs/keys.md").read_text() == "真的密钥\n"
    assert (folder / "docs/gone.md").read_text() == "后来删掉的\n"
    # 再来一次：内容一样的不重写。
    assert sorted(nodes.written()) == ["AGENTS.md", "docs/guide.md", "docs/sub/more.md"]
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert nodes.written() == []


async def test_a_backup_older_than_the_copy_only_fills_the_gaps(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    # 他离开之后规则没再变过：目录里的那一份就是最新的。
    await nodes.rules(Place(live=False, left_at=NOW))
    assert (nodes.folder / "AGENTS.md").read_text() == "# 旧的说明\n"
    assert (nodes.folder / "docs/guide.md").read_text() == "旧的指南\n"
    assert nodes.written() == ["docs/sub/more.md"]
    # 说不准什么时候离开的：以备份为准。
    await nodes.rules(Place(live=False, left_at=None))
    assert sorted(nodes.written()) == ["AGENTS.md", "docs/guide.md"]


async def test_the_directory_in_use_is_left_alone(nodes: Nodes, backup: dict[str, str]) -> None:
    await nodes.rules(Place(live=True))
    assert nodes.calls == []


async def test_a_slimmed_copy_gets_everything_back(nodes: Nodes, backup: dict[str, str]) -> None:
    for name in ("AGENTS.md", "CLAUDE.md"):
        (nodes.folder / name).unlink()
    for item in (nodes.folder / "docs").iterdir():
        item.unlink()
    (nodes.folder / "docs").rmdir()
    # 哪怕备份比他离开还早：缺的一样要补。
    await nodes.rules(Place(live=False, left_at=NOW, full=False))
    assert sorted(nodes.written()) == sorted(backup)
    assert (nodes.folder / "AGENTS.md").read_text() == "# 新的说明\n"
    assert rules_backup.REDACTED in (nodes.folder / "docs/keys.md").read_text()
    # 初始化接着补上另一个名字，不改已经写好的。
    await nodes.run("workspace-init", content="# 默认的说明\n")
    assert os.readlink(nodes.folder / "CLAUDE.md") == "AGENTS.md"
    assert (nodes.folder / "AGENTS.md").read_text() == "# 新的说明\n"


async def test_rules_kept_under_the_other_name_are_written_in_place(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    # 旧目录以 CLAUDE.md 为正本、AGENTS.md 链接过去；备份里只有正本。
    folder = nodes.folder
    (folder / "CLAUDE.md").unlink()
    (folder / "AGENTS.md").rename(folder / "CLAUDE.md")
    (folder / "AGENTS.md").symlink_to("CLAUDE.md")
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert os.readlink(folder / "AGENTS.md") == "CLAUDE.md"
    assert (folder / "CLAUDE.md").read_text() == "# 新的说明\n"
    # 旧目录里只有 CLAUDE.md：备份里叫什么都写到它上面，不多出一份内容不同的 AGENTS.md。
    (folder / "AGENTS.md").unlink()
    for name in ("AGENTS.md", "CLAUDE.md"):
        for old in ("AGENTS.md", "CLAUDE.md"):
            backup.pop(old, None)
        backup[name] = f"# {name} 里的说明\n"
        await nodes.rules(Place(live=False, left_at=LEFT))
        assert (folder / "CLAUDE.md").read_text() == f"# {name} 里的说明\n"
        assert not (folder / "AGENTS.md").exists()
    # 初始化照样认得，补上链接。
    await nodes.run("workspace-init", content="# 默认的说明\n")
    assert os.readlink(folder / "AGENTS.md") == "CLAUDE.md"


async def test_no_rules_anywhere_stops_the_move(
    nodes: Nodes, backup: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 没有备份（根目录自己是仓库的员工、没开备份的部署）：目录里有工作说明就用它。
    backup.clear()
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert nodes.written() == []
    monkeypatch.delenv("RULES_BACKUP_REPO")
    reset_settings_cache()
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert nodes.written() == []
    # 目录里也没有：初始化会写一份默认的，他就不认识自己的规矩了。
    for name in ("AGENTS.md", "CLAUDE.md"):
        (nodes.folder / name).unlink()
    with pytest.raises(ApiError) as stopped:
        await nodes.rules(Place(live=False, left_at=LEFT))
    assert stopped.value.status_code == 409 and "没有工作说明" in stopped.value.message


async def test_an_unreadable_backup_stops_the_move(
    nodes: Nodes, backup: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stored(*_args: object) -> Stored:
        raise rules_backup.BackupError("GitHub 返回 502")

    monkeypatch.setattr(rules_backup, "stored", stored)
    with pytest.raises(ApiError) as stopped:
        await nodes.rules(Place(live=False, left_at=LEFT))
    assert stopped.value.status_code == 502 and "GitHub 返回 502" in stopped.value.message
    assert nodes.calls == []


async def test_one_doc_that_cannot_be_written_does_not_stop_the_rest(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    # 上级目录的位置上现在是个文件；路径不允许访问的、目录不让写的也一样。
    (nodes.folder / "docs/sub").write_text("占着位置")
    backup["docs/.env"] = "不允许"
    locked = nodes.folder / "docs/locked"
    locked.mkdir()
    locked.chmod(0o500)
    backup["docs/locked/a.md"] = "写不进"
    await nodes.rules(Place(live=False, left_at=LEFT))
    locked.chmod(0o700)
    assert (nodes.folder / "docs/guide.md").read_text() == "新的指南\n"
    assert (nodes.folder / "docs/sub").read_text() == "占着位置"
    assert not (nodes.folder / "docs/.env").exists() and list(locked.iterdir()) == []


async def test_losing_the_node_half_way_stops_the_move(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    nodes.lost.add("workspace-write")
    with pytest.raises(AgentError) as stopped:
        await nodes.rules(Place(live=False, left_at=LEFT))
    assert stopped.value.code == "connection_lost"
    # 工作说明没变、文档变了：写文档时断开也一样停。
    backup["AGENTS.md"] = "# 旧的说明\n"
    with pytest.raises(AgentError):
        await nodes.rules(Place(live=False, left_at=LEFT))
    # 看不到有没有这个文件：不当成没有去写。
    nodes.lost = {"workspace-read"}
    with pytest.raises(AgentError) as stopped:
        await nodes.rules(Place(live=False, left_at=LEFT))
    assert stopped.value.code == "connection_lost" and nodes.written() == []


# ---- 记忆 ----


def _memory(bot: Bot, name: str, text: str, at: datetime, **values: Any) -> Memory:
    digest = hashlib.sha256(text.encode()).hexdigest()
    return Memory(
        bot_id=bot.id, file_name=name, content=text, content_hash=digest, file_mtime=at, **values
    )


async def test_memory_that_is_newer_on_the_target_is_kept(
    db_session: AsyncSession, nodes: Nodes
) -> None:
    folder = nodes.folder / ".coreman-memory"
    for name, age in {"newer.md": 0, "older.md": 9, "deleted.md": 9, "revived.md": 0}.items():
        (folder / name).write_text("目录里的")
        at = (NOW - timedelta(days=age)).timestamp()
        os.utime(folder / name, (at, at))
    stored = NOW - timedelta(days=5)
    db_session.add_all(
        [
            _memory(nodes.bot, "newer.md", "平台存的", stored),
            _memory(nodes.bot, "older.md", "平台存的", stored),
            _memory(nodes.bot, "missing.md", "平台存的", stored),
            _memory(nodes.bot, "deleted.md", "平台存的", stored, deleted_at=NOW),
            _memory(nodes.bot, "revived.md", "平台存的", stored, deleted_at=NOW),
        ]
    )
    await db_session.commit()
    where = {"target_directory": str(nodes.folder), "overwrite": True}
    await memory_transfer.deploy(
        db_session, nodes.bot, nodes.target, None, **where, keep_newer=True
    )
    held = {p.name: p.read_text() for p in folder.glob("*.md")}
    assert held == {
        "newer.md": "目录里的",
        "older.md": "平台存的",
        "missing.md": "平台存的",
        "revived.md": "目录里的",
    }
    # 平常换机不看这个：以平台刚从原节点收上来的为准。
    await memory_transfer.deploy(db_session, nodes.bot, nodes.target, None, **where)
    held = {p.name: p.read_text() for p in folder.glob("*.md")}
    assert held == {"newer.md": "平台存的", "older.md": "平台存的", "missing.md": "平台存的"}


# ---- 从断开到接着做 ----


async def _away(session: AsyncSession, nodes: Nodes) -> Any:
    """node-1 断了，员工手上的一件事停在等它。"""
    creator = await session.get(User, nodes.bot.created_by)
    node = await session.get(RuntimeNode, nodes.old.runtime_node_id)
    assert creator is not None and node is not None
    session.add(UserIdentity(user_id=creator.id, platform="feishu", platform_user_id="ou_creator"))
    row = await service.create(
        session, creator, title="改接口", assignee=service.Assignee("bot", nodes.bot.id)
    )
    wakeups._wait_node(session, row, node, failure="断了", error_code="run_interrupted", now=NOW)
    node.heartbeat_at = NOW - timedelta(minutes=2)
    nodes.bot.memory_snapshot_at = node.heartbeat_at
    await set_mode(session, "on")
    return row


async def _fail_over(engine: AsyncEngine, session: AsyncSession) -> Task:
    """节点断满十分钟，排上切换作业并执行它。"""
    factory = make_session_factory(engine)
    store, watch = SettingsStore(factory), failover.Watch()
    looked = [
        await failover.tick(factory, store, Cipher(MASTER), watch, NOW + timedelta(minutes=m))
        for m in (0, 4, 8, 11)
    ]
    assert looked == [0, 0, 0, 1]
    (task,) = await switch_tasks(session)
    task.status = "claimed"
    await session.commit()
    await RelaySwitchHandler().run(build_ctx(engine, task))
    done = await session.get(Task, task.id, populate_existing=True)
    assert done is not None
    return done


async def test_the_task_goes_on_from_a_slimmed_copy(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    nodes: Nodes,
    backup: dict[str, str],
) -> None:
    bot, folder = nodes.bot, nodes.folder
    # 旧目录里有一个仓库，瘦身之后只剩它和凭据。
    _git(folder, "init", "-q", "-b", "main")
    (folder / "app.py").write_text("print(1)\n")
    _git(folder, "add", "app.py")
    _git(folder, "commit", "-q", "-m", "init")
    slimmed = await nodes.run(
        "workspace-retire", stage="slim", left_at=time.time() + 60, confirmed=True
    )
    assert slimmed["done"] is True and not (folder / "AGENTS.md").exists()
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None
    copy.stage = "slim"
    source = SkillSource(key="tools", label="Tools", git_url="https://github.com/example/s.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="query", source_id=source.id, enabled=True)
    db_session.add(skill)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"))
    db_session.add(_memory(bot, "MEMORY.md", "记住交付日期", NOW - timedelta(hours=1)))
    row = await _away(db_session, nodes)
    reinstalled: list[tuple[uuid.UUID | None, list[uuid.UUID]]] = []

    async def reinstall(_session: object, _cipher: object, *, bot: Bot, rows: Any, actor: User):
        reinstalled.append((bot.relay_server_id, [r.skill_id for r in rows]))

    monkeypatch.setattr(switch_relay, "reinstall_after_switch", reinstall)
    done = await _fail_over(db_engine, db_session)

    assert done.status == "succeeded" and done.result["ok"] is True, done.result
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.working_dir) == (nodes.target.id, str(folder))
    assert bot.workspace_state == "ready" and bot.workspace_phase is None
    assert (folder / "app.py").read_text() == "print(1)\n"
    assert (folder / "AGENTS.md").read_text() == "# 新的说明\n"
    assert os.readlink(folder / "CLAUDE.md") == "AGENTS.md"
    assert (folder / "docs/sub/more.md").read_text() == "新加的\n"
    assert (folder / ".coreman-memory/MEMORY.md").read_text() == "记住交付日期"
    assert reinstalled == [(nodes.target.id, [skill.id])]
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("node_offline", "switched")
    assert await db_session.scalar(select(WorkspaceCopy.id)) is None

    # 换好了：那件事在新节点上接着做，说清楚哪些东西不在这边。
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    queued = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}", Task.status == "queued")
    )
    assert queued is not None and queued.payload["work_trigger"] == "runtime"
    assert "已经换到节点 node-2 上" in queued.payload["work_note"]
    assert "git fetch" in queued.payload["work_note"]


async def test_the_shared_directory_keeps_what_was_written_last(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    nodes: Nodes,
    backup: dict[str, str],
) -> None:
    """两台节点挂着同一块盘：目录里的就是断开前最后的样子，比备份和平台存的记忆都新。"""
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None
    copy.source, copy.stage, copy.left_at = "node", "found", None
    copy.error_code = stale_copies.SHARED
    memory = nodes.folder / ".coreman-memory/MEMORY.md"
    memory.write_text("断开前刚记的")
    db_session.add(_memory(nodes.bot, "MEMORY.md", "一小时前的", NOW - timedelta(hours=1)))
    await _away(db_session, nodes)

    done = await _fail_over(db_engine, db_session)

    assert done.result["ok"] is True, done.result
    await db_session.refresh(nodes.bot)
    assert nodes.bot.relay_server_id == nodes.target.id
    assert (nodes.folder / "AGENTS.md").read_text() == "# 旧的说明\n"
    assert (nodes.folder / "docs/guide.md").read_text() == "旧的指南\n"
    assert memory.read_text() == "断开前刚记的"


async def test_a_directory_that_turns_out_to_be_shared_is_left_alone(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    nodes: Nodes,
    backup: dict[str, str],
) -> None:
    """作业做到一半原节点又连上了，一探两边是同一份目录：里面就是最新的，不拿备份去换。"""

    async def shared(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(workspace_transfer, "shared_directory", shared)
    await _away(db_session, nodes)
    done = await _fail_over(db_engine, db_session)
    assert done.result["ok"] is True, done.result
    assert nodes.written() == []
    assert (nodes.folder / "AGENTS.md").read_text() == "# 旧的说明\n"


async def test_a_move_that_fails_leaves_the_employee_where_it_was(
    db_engine: AsyncEngine, db_session: AsyncSession, nodes: Nodes
) -> None:
    # 目录里没有工作说明，也没配备份。
    for name in ("AGENTS.md", "CLAUDE.md"):
        (nodes.folder / name).unlink()
    row = await _away(db_session, nodes)
    done = await _fail_over(db_engine, db_session)
    assert done.status == "succeeded" and done.result["ok"] is False
    assert "没有工作说明" in done.result["message"]
    await db_session.refresh(nodes.bot)
    assert nodes.bot.relay_server_id == nodes.old.id and nodes.bot.workspace_state == "ready"
    # 没有写进去一份默认的说明。
    assert not (nodes.folder / "AGENTS.md").exists()
    (event,) = await events(db_session)
    assert (event.trigger, event.outcome) == ("node_offline", "failed")
    # 照旧等节点。
    await db_session.refresh(row)
    assert wakeups.waiting_node(row)
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 0
