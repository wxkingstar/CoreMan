"""原节点断了、接着用员工现成的一份工作目录：规则文档从备份取回来，记忆用平台存的，任务接着做。

两台节点跑的都是真的节点程序；原节点一开始连不上。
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
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import (
    auto_switch_act,
    rules_backup,
    stale_copies,
    switch_relay,
    workspace_env,
    workspace_transfer,
)
from coreman.core.bots.rules_backup import Stored
from coreman.core.bots.workspace_restore import Place, bring_rules
from coreman.core.bus import tasks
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
from tests.fakes.runtime_node import add_node
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    bring_online,
    other_relay,
    set_mode,
)
from tests.integration.evacuate_helpers import crew, events, switch_tasks
from tests.integration.worker_helpers import MASTER, build_ctx

pytestmark = pytest.mark.usefixtures("runtime_settings")

NOW = datetime.now(UTC)
# 他三天前离开 node-2；一天前的备份里，规则和文档又变过。
LEFT = NOW - timedelta(days=3)
CHANGED = NOW - timedelta(days=1)


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """路径短的临时目录：Claude Code 按工作目录的路径给会话目录起名，太长时节点推算不出来。"""
    with tempfile.TemporaryDirectory(prefix="cm-") as raw:
        yield Path(raw).resolve()


class Nodes:
    """断了的 node-1 和在线的 node-2，跑的都是真的节点程序。"""

    def __init__(self, bot: Bot, old: RelayServer, target: RelayServer, roots: tuple[Path, Path]):
        self.bot, self.old, self.target = bot, old, target
        self.agents = {
            relay.id: Agent(
                root=root,
                home=root.with_name(f"{root.name}-home"),
                api_url="http://test",
                token="x" * 32,
                relay_id=str(relay.id),
            )
            for relay, root in zip((old, target), roots, strict=True)
        }
        # 员工在 node-1、node-2 上的目录。
        self.source, self.folder = (root / bot.bot_key for root in roots)
        # 连不上的实例。
        self.down = {old.id}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # 这些操作做到一半断开。
        self.lost: set[str] = set()
        # 写这些文件时，它们已经不是刚才看到的样子。
        self.changed: set[str] = set()

    async def __call__(
        self, relay: RelayServer, _cipher: object, operation: str, payload: dict | None = None
    ) -> dict[str, Any]:
        assert operation in agent_client.OPERATIONS, operation
        if relay.id in self.down:
            raise AgentError("Agent 连接失败（ConnectError）", code=OFFLINE)
        self.calls.append((operation, dict(payload or {})))
        if operation in self.lost:
            raise AgentError("Agent 连接失败（ReadError）", code="connection_lost")
        if operation == "workspace-write" and (payload or {})["path"] in self.changed:
            raise AgentError("节点没做成", code="conflict")
        try:
            result = await asyncio.to_thread(
                self.agents[relay.id].dispatch, {"type": operation, **(payload or {})}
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


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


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
    made = Nodes(bot, old, target, (here, there))
    for module in (workspace_transfer, memory_transfer, agent_client):
        monkeypatch.setattr(module, "call_agent", made)
    await made.run("workspace-init", content="# 旧的说明\n")
    (made.folder / "docs").mkdir()
    (made.folder / "docs/guide.md").write_text("旧的指南\n")
    (made.folder / "docs/keys.md").write_text("真的密钥\n")
    (made.folder / "docs/gone.md").write_text("后来删掉的\n")
    (made.folder / "docs/same.md").write_text("离开前刚改的\n")
    await stale_copies.register(
        db_session, bot_id=bot.id, relay=target, working_dir=str(made.folder), now=LEFT
    )
    await db_session.commit()
    return made


@pytest.fixture
def backup(runtime_settings: None, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """备份仓库里这位员工的文档，除了 `docs/same.md` 都是一天前改的；改返回的字典就改了备份。"""
    monkeypatch.setenv("RULES_BACKUP_REPO", "company/rules")
    monkeypatch.setenv("RULES_BACKUP_TOKEN", "synthetic")
    reset_settings_cache()
    files = {
        "AGENTS.md": "# 新的说明\n",
        "docs/guide.md": "新的指南\n",
        "docs/keys.md": f"密钥 {rules_backup.REDACTED}\n",
        "docs/same.md": "上次备份的\n",
        "docs/sub/more.md": "新加的\n",
    }

    async def stored(repo: str, token: str, bot_key: str, since: datetime | None = None) -> Stored:
        assert (repo, token) == ("company/rules", "synthetic")
        later = set(files) - {"docs/same.md"} if since is not None and since < CHANGED else set()
        return Stored(dict(files), frozenset(later))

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
    # 他离开之后没变过的也不盖：这里可能是还没来得及备份的改动。
    assert (folder / "docs/same.md").read_text() == "离开前刚改的\n"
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
    assert sorted(nodes.written()) == ["AGENTS.md", "docs/guide.md", "docs/same.md"]


async def test_a_copy_that_is_a_repo_of_its_own_keeps_its_rules(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    """旧目录自己就是带远端的仓库：那时起规则随仓库走，不再备份，备份里的只会更旧。"""
    folder, unsure = nodes.folder, Place(live=False, left_at=None)
    _git(folder, "init", "-q", "-b", "main")
    _git(folder, "remote", "add", "origin", "https://example.com/company/demo.git")
    await nodes.rules(unsure)
    assert (folder / "AGENTS.md").read_text() == "# 旧的说明\n"
    # 缺的照补。
    assert nodes.written() == ["docs/sub/more.md"]
    # 仓库的配置节点不让执行 git：也当它是。
    _git(folder, "config", "credential.helper", "store")
    await nodes.rules(unsure)
    assert nodes.written() == []
    # 连不上就停，不当成有没有仓库。
    nodes.lost.add("workspace-git-status")
    with pytest.raises(AgentError) as stopped:
        await nodes.rules(unsure)
    assert stopped.value.code == "connection_lost"
    # 知道他什么时候离开的只比时间。
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert sorted(nodes.written()) == ["AGENTS.md", "docs/guide.md"]


async def test_a_local_repo_is_backed_up_like_any_other_directory(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    # 没有远端的仓库照常每天备份：以备份为准。
    _git(nodes.folder, "init", "-q", "-b", "main")
    await nodes.rules(Place(live=False, left_at=None))
    assert (nodes.folder / "AGENTS.md").read_text() == "# 新的说明\n"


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


async def test_two_docs_that_are_one_file_on_the_target_do_not_stop_the_rest(
    nodes: Nodes, backup: dict[str, str]
) -> None:
    # 名字只差大小写的两个文档，在不分大小写的盘上是同一个文件：后写的会发现它又变了。
    backup["docs/Guide.md"] = "另一份指南\n"
    nodes.changed.add("docs/Guide.md")
    await nodes.rules(Place(live=False, left_at=LEFT))
    assert (nodes.folder / "docs/guide.md").read_text() == "新的指南\n"
    assert (nodes.folder / "docs/sub/more.md").read_text() == "新加的\n"
    # 工作说明写不进去的不算个别文档，这次不换过去。
    backup["AGENTS.md"] = "# 又改过的说明\n"
    nodes.changed.add("AGENTS.md")
    with pytest.raises(AgentError):
        await nodes.rules(Place(live=False, left_at=LEFT))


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


async def _installed_again(session: AsyncSession, nodes: Nodes) -> RelayServer:
    """node-1 断着，那台机器重新安装了 Runtime：平台上多出一个在线的节点，看到的还是原来的目录。"""
    old = await session.get(RuntimeNode, nodes.old.runtime_node_id)
    assert old is not None
    old.heartbeat_at = NOW - timedelta(minutes=2)
    fresh = await add_node(session, name="node-1-again", workspace_root=old.workspace_root)
    fresh.hostname, fresh.username = old.hostname, old.username
    await bring_online(session, fresh, {"claude": backend()})
    relay = await other_relay(session, "node-1-again", node=fresh)
    nodes.agents[relay.id] = nodes.agents[nodes.old.id]
    await session.commit()
    return relay


async def _queue(engine: AsyncEngine, start: int = 0) -> int:
    """节点断满十分钟（从 `start` 分钟起看），返回排上了几个切换作业。"""
    factory = make_session_factory(engine)
    store, watch = SettingsStore(factory), failover.Watch()
    looked = [
        await failover.tick(
            factory, store, Cipher(MASTER), watch, NOW + timedelta(minutes=start + m)
        )
        for m in (0, 4, 8, 11)
    ]
    assert looked[:3] == [0, 0, 0]
    return looked[3]


async def _fail_over(engine: AsyncEngine, session: AsyncSession) -> Task:
    """节点断满十分钟，排上切换作业并执行它。"""
    assert await _queue(engine) == 1
    return await _work(engine, session)


async def _work(engine: AsyncEngine, session: AsyncSession) -> Task:
    """执行排着的那个切换作业。"""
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
    # 用上的那份不再是旧副本；留在原节点上的那份等管理员确认，不自己清理。
    (kept,) = await _copies(db_session)
    assert (kept.relay_server_id, kept.working_dir) == (nodes.old.id, str(nodes.source))
    assert (kept.stage, kept.error_code) == ("found", stale_copies.UNCOPIED)
    # 换过来之后每个会话的第一轮都会说：文件没带过来，从已经推送的接着做。
    note = workspace_env.current_note(bot, datetime.now(UTC))
    assert note is not None and "git fetch" in (workspace_env.note_text(note) or "")

    # 换好了：那件事在新节点上接着做。
    assert await wakeups.tick(db_session, datetime.now(UTC)) == 1
    await db_session.commit()
    queued = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}", Task.status == "queued")
    )
    assert queued is not None and queued.payload["work_trigger"] == "runtime"
    assert "已经换到节点 node-2 上" in queued.payload["work_note"]


async def _copies(session: AsyncSession) -> list[WorkspaceCopy]:
    rows = await session.scalars(select(WorkspaceCopy).execution_options(populate_existing=True))
    return list(rows)


async def test_the_shared_directory_keeps_what_was_written_last(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    nodes: Nodes,
    backup: dict[str, str],
) -> None:
    """两台节点挂着同一块盘：目录里的就是断开前最后的样子，比备份和平台存的记忆都新。"""
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None
    copy.source, copy.stage, copy.left_at = "node", "found", None
    copy.error_code = stale_copies.SHARED
    memory, steady = (nodes.folder / ".coreman-memory" / n for n in ("MEMORY.md", "steady.md"))
    memory.write_text("断开前刚记的")
    steady.write_text("没变过的")
    hour_ago = NOW - timedelta(hours=1)
    os.utime(steady, (hour_ago.timestamp(), hour_ago.timestamp()))
    db_session.add(_memory(nodes.bot, "MEMORY.md", "一小时前的", hour_ago))
    db_session.add(_memory(nodes.bot, "steady.md", "没变过的", hour_ago))
    await _away(db_session, nodes)
    nodes.calls.clear()

    async def needless(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("就是那份目录：技能不用重装，也不用再探一遍")

    monkeypatch.setattr(switch_relay, "reinstall_after_switch", needless)
    monkeypatch.setattr(workspace_transfer, "shared_directory", needless)
    done = await _fail_over(db_engine, db_session)

    assert done.result["ok"] is True, done.result
    await db_session.refresh(nodes.bot)
    assert nodes.bot.relay_server_id == nodes.target.id
    assert (nodes.folder / "AGENTS.md").read_text() == "# 旧的说明\n"
    assert (nodes.folder / "docs/guide.md").read_text() == "旧的指南\n"
    assert memory.read_text() == "断开前刚记的"
    # 记忆不经平台再搬一遍：文件多的一次搬不过去，换机会跟着失败。
    assert "deploy-memory" not in {name for name, _ in nodes.calls}
    # 还是同一份目录：原节点上没有留下什么，也没有要交代的。
    assert await _copies(db_session) == [] and nodes.bot.workspace_env_note is None


async def test_the_machine_installed_again_goes_on_where_it_stopped(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    nodes: Nodes,
    backup: dict[str, str],
) -> None:
    """原来那台机器重新安装成了新节点：目录里的就是断开前最后的样子，先去那里，不去留着旧目录的
    node-2；什么都不用恢复，也没有留下什么。"""
    nodes.down.clear()
    where = {"working_dir": str(nodes.source), "bot_id": str(nodes.bot.id)}
    await nodes(nodes.old, None, "workspace-init", {**where, "content": "# 断开前刚改的\n"})
    nodes.down.add(nodes.old.id)
    db_session.add(_memory(nodes.bot, "MEMORY.md", "一小时前的", NOW - timedelta(hours=1)))
    await _away(db_session, nodes)
    again = await _installed_again(db_session, nodes)
    nodes.calls.clear()

    async def needless(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("就是那份目录：技能不用重装，也不用再探一遍")

    monkeypatch.setattr(switch_relay, "reinstall_after_switch", needless)
    monkeypatch.setattr(workspace_transfer, "shared_directory", needless)
    done = await _fail_over(db_engine, db_session)
    assert done.result["ok"] is True, done.result
    await db_session.refresh(nodes.bot)
    assert (nodes.bot.relay_server_id, nodes.bot.working_dir) == (again.id, str(nodes.source))
    assert (nodes.source / "AGENTS.md").read_text() == "# 断开前刚改的\n"
    assert nodes.written() == [] and "deploy-memory" not in {name for name, _ in nodes.calls}
    # 只有 node-2 上那份早就在的旧副本。
    (kept,) = await _copies(db_session)
    assert (kept.relay_server_id, kept.stage) == (nodes.target.id, "full")
    assert nodes.bot.workspace_env_note is None


async def _by_hand(
    engine: AsyncEngine, session: AsyncSession, nodes: Nodes, directory: Path | None = None
) -> None:
    """node-1 断着，管理员没等平台，自己选「使用已有目录」、用平台存的记忆把他换到 node-2。"""
    node = await session.get(RuntimeNode, nodes.old.runtime_node_id)
    assert node is not None
    nodes.bot.memory_snapshot_at = node.heartbeat_at = NOW - timedelta(minutes=2)
    admin = User(login_name="ops-1", display_name="运维", role="platform_admin")
    session.add(admin)
    await session.flush()
    payload = {
        "origin": "admin",
        "user_id": str(admin.id),
        "target_relay_server_id": str(nodes.target.id),
        "workspace_mode": "existing",
        "allow_stored_memory": True,
        "target_directory": str(directory) if directory else None,
    }
    await tasks.enqueue(
        session,
        tasks.NewTask(bot_id=nodes.bot.id, kind="relay_switch", user_id=admin.id, payload=payload),
    )
    await session.commit()
    done = await _work(engine, session)
    assert done.result["ok"] is True, done.result
    await session.refresh(nodes.bot)
    assert nodes.bot.relay_server_id == nodes.target.id


async def test_moving_by_hand_keeps_what_is_newer_there_and_what_was_left(
    db_engine: AsyncEngine, db_session: AsyncSession, nodes: Nodes
) -> None:
    memory, stale = (nodes.folder / ".coreman-memory" / n for n in ("MEMORY.md", "stale.md"))
    memory.write_text("这边后来记的")
    stale.write_text("很久以前的")
    os.utime(stale, (LEFT.timestamp(), LEFT.timestamp()))
    for name in ("MEMORY.md", "stale.md"):
        db_session.add(_memory(nodes.bot, name, "平台存的", NOW - timedelta(days=1)))
    await _by_hand(db_engine, db_session, nodes)
    assert (memory.read_text(), stale.read_text()) == ("这边后来记的", "平台存的")
    # 断着的那台上的文件同样没带过来：留着等人确认。
    (kept,) = await _copies(db_session)
    assert (kept.relay_server_id, kept.error_code) == (nodes.old.id, stale_copies.UNCOPIED)
    note = workspace_env.current_note(nodes.bot, datetime.now(UTC))
    assert note is not None and "git fetch" in (workspace_env.note_text(note) or "")


@pytest.mark.parametrize("again", [False, True])
async def test_moving_by_hand_to_the_same_directory_changes_nothing_in_it(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    nodes: Nodes,
    again: bool,
) -> None:
    """node-1 断着探不了，以前探明过两边是同一份，或者那台机器重新安装成了新节点：不重装技能，也不拿
    平台存的记忆去换。"""
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None
    if again:
        await db_session.delete(copy)
        where = {"working_dir": str(nodes.source), "bot_id": str(nodes.bot.id)}
        nodes.agents[nodes.old.id].dispatch({"type": "workspace-init", **where})
        nodes.target = await _installed_again(db_session, nodes)
    else:
        copy.source, copy.stage, copy.left_at = "node", "found", None
        copy.error_code = stale_copies.SHARED
    db_session.add(_memory(nodes.bot, "MEMORY.md", "一小时前的", NOW - timedelta(hours=1)))
    nodes.calls.clear()

    async def needless(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("就是那份目录：技能不用重装")

    monkeypatch.setattr(switch_relay, "reinstall_after_switch", needless)
    await _by_hand(db_engine, db_session, nodes)
    assert "deploy-memory" not in {name for name, _ in nodes.calls}
    assert await _copies(db_session) == [] and nodes.bot.workspace_env_note is None


async def test_moving_by_hand_to_another_directory_there_is_not_the_same_one(
    db_engine: AsyncEngine, db_session: AsyncSession, nodes: Nodes
) -> None:
    """探明过是同一份的只有工作区里位置一样的那个目录；管理员指定了别的，照常部署记忆。"""
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None
    copy.source, copy.stage, copy.left_at = "node", "found", None
    copy.error_code = stale_copies.SHARED
    db_session.add(_memory(nodes.bot, "MEMORY.md", "一小时前的", NOW - timedelta(hours=1)))
    other = nodes.folder.with_name("another")
    await nodes.run("workspace-init", working_dir=str(other), content="# 另一份说明\n")
    await _by_hand(db_engine, db_session, nodes, other)
    assert nodes.bot.working_dir == str(other)
    assert (other / ".coreman-memory" / "MEMORY.md").read_text() == "一小时前的"
    # 从共用盘上看到的那份就是他刚离开的，和登记在 node-1 上的一样留着等人确认。
    assert {row.error_code for row in await _copies(db_session)} == {stale_copies.UNCOPIED}
    assert nodes.bot.workspace_env_note is not None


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
    # 目标上那份旧目录还登记着：过了半小时可以再试。
    (kept,) = await _copies(db_session)
    assert (kept.relay_server_id, kept.stage) == (nodes.target.id, "full")
    assert await _queue(db_engine, start=15) == 0
    assert await _queue(db_engine, start=30) == 1


@pytest.mark.parametrize("again", [False, True])
async def test_work_left_on_the_node_is_not_overwritten_later(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    nodes: Nodes,
    backup: dict[str, str],
    again: bool,
) -> None:
    """换走之后原节点恢复（或者那台机器重新安装成了新节点），换到的那台额度又用完了：平台不把文件复制
    回去、盖掉没推送的改动。"""
    nodes.down.clear()
    where = {"working_dir": str(nodes.source), "bot_id": str(nodes.bot.id)}
    await nodes(nodes.old, None, "workspace-init", {**where, "content": "# 说明\n"})
    app = nodes.source / "app"
    app.mkdir()
    _git(app, "init", "-q", "-b", "feature")
    (app / "feature.py").write_text("三天的活\n")
    _git(app, "add", ".")
    _git(app, "commit", "-q", "-m", "local only")
    unpushed = _git(app, "rev-parse", "HEAD")
    (nodes.source / "report.txt").write_text("还没交付的报告\n")
    nodes.down.add(nodes.old.id)
    # node-2 上的记忆比平台存的还新。
    memory = nodes.folder / ".coreman-memory/MEMORY.md"
    memory.write_text("这边后来记的")
    db_session.add(_memory(nodes.bot, "MEMORY.md", "五天前的", NOW - timedelta(days=5)))
    await _away(db_session, nodes)
    done = await _fail_over(db_engine, db_session)
    assert done.result["ok"] is True, done.result
    assert memory.read_text() == "这边后来记的"

    now, back = datetime.now(UTC), nodes.old
    if again:
        back = await _installed_again(db_session, nodes)
    else:
        nodes.down.clear()
        node = await db_session.get(RuntimeNode, nodes.old.runtime_node_id)
        assert node is not None
        node.heartbeat_at = now
    await account_quota(db_session, "claude", "a@example.com", used=(3, 3))
    nodes.target.rate_limit_5h_used_pct = Decimal(100)
    nodes.target.rate_limit_5h_resets_at = now + timedelta(hours=3)
    nodes.target.rate_limit_probed_at = now
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def out_of_quota() -> auto_switch_act.Act:
        return await auto_switch_act.ensure_capacity(
            factory,
            SettingsStore(factory),
            Cipher(MASTER),
            bot_id=nodes.bot.id,
            trigger="limit_hit",
            now=datetime.now(UTC),
            hit=True,
            hit_relay_id=nodes.target.id,
        )

    # 原节点账号还有余量，也不回去：等额度恢复。
    assert (await out_of_quota()).kind == "wait"
    assert len(await switch_tasks(db_session)) == 1
    assert (nodes.source / "report.txt").read_text() == "还没交付的报告\n"
    assert _git(app, "rev-parse", "HEAD") == unpushed
    # 管理员看过、确认不要了，才照常换回去。
    (kept,) = await _copies(db_session)
    stale_copies.confirm(kept, left_at=now, now=now)
    await db_session.commit()
    act = await out_of_quota()
    assert (act.kind, act.started) == ("relay", True)
    task = (await switch_tasks(db_session))[-1]
    assert task.payload["target_relay_server_id"] == str(back.id)
