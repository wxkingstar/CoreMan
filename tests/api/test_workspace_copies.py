"""员工换走之后留在原节点上的旧副本：换机时登记、到期瘦身、到期删除（stale_copies）。"""

from __future__ import annotations

import asyncio
import subprocess
import time
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from coreman.core.bots import stale_copies, workspace_transfer
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting, User, WorkspaceCopy
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import memory_transfer
from coreman.core.relay import agent_client
from coreman.core.timeutils import utcnow
from runtime_daemon import retire
from runtime_daemon.agent import Agent, OperationError
from tests.api.conftest import login_as, login_existing
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot


def git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


class Stage:
    """两台节点（各自的工作目录根）上的一位员工，节点调用直接交给真的守护进程代码。"""

    def __init__(self, bot, cipher, old, target, agents, src_root, dst_root):
        self.bot, self.cipher, self.old, self.target = bot, cipher, old, target
        self.agents, self.src_root, self.dst_root = agents, src_root, dst_root
        self.calls: list[tuple[object, str]] = []
        self.down: set[object] = set()
        self.ping: dict[object, dict] = {}

    async def call(self, relay, _cipher, operation, payload=None):
        self.calls.append((relay.id, operation))
        assert operation in agent_client.OPERATIONS, operation
        if relay.id in self.down:
            raise workspace_transfer.AgentError("node offline")
        try:
            result = self.agents[relay.id].dispatch({"type": operation, **(payload or {})})
        except OperationError as exc:
            raise workspace_transfer.AgentError(str(exc)) from exc
        assert result["success"], result
        if operation == "ping":
            result = {**result, **self.ping.get(relay.id, {})}
        return result

    @property
    def source_dir(self):
        return self.src_root / self.bot.bot_key

    @property
    def target_dir(self):
        return self.dst_root / self.bot.bot_key


@pytest.fixture
async def stage(client, db_session, monkeypatch, tmp_path):
    bot, old, cipher = await seed_bot(db_session, model="claude-sonnet-5-5")
    src_root, dst_root = tmp_path / "source", tmp_path / "destination"
    src_root.mkdir()
    dst_root.mkdir()
    node = await db_session.get(RuntimeNode, old.runtime_node_id)
    node.workspace_root = str(src_root)
    bot.working_dir = str(src_root / bot.bot_key)
    target = await add_node_relay(db_session, name="target", workspace_root=str(dst_root))
    await db_session.commit()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    agents = {
        relay.id: Agent(
            root=root, home=tmp_path / home, api_url="http://test", token="x" * 32, relay_id="r"
        )
        for relay, root, home in [(old, src_root, "home1"), (target, dst_root, "home2")]
    }
    agents[old.id].dispatch(
        {"type": "workspace-init", "working_dir": bot.working_dir, "bot_id": str(bot.id)}
    )
    made = Stage(bot, cipher, old, target, agents, src_root, dst_root)
    folder = made.source_dir
    git(folder, "init", "-q", "-b", "main")
    (folder / "app.py").write_text("print(1)\n")
    (folder / ".gitignore").write_text("node_modules/\n.env\n")
    git(folder, "add", "app.py", ".gitignore")
    git(folder, "commit", "-q", "-m", "init")
    (folder / ".env").write_text("TOKEN=synthetic\n")
    (folder / "node_modules" / "pkg").mkdir(parents=True)
    (folder / "node_modules" / "pkg" / "index.js").write_text("x")
    (folder / "notes.txt").write_text("untracked notes")
    for module in (workspace_transfer, memory_transfer, stale_copies):
        monkeypatch.setattr(module, "call_agent", made.call)
    return made


async def switch(client, db_session, stage, relay, mode="copy", directory=None):
    await db_session.refresh(stage.bot)
    body = {"relay_server_id": str(relay.id), "workspace_mode": mode}
    if directory is not None:
        body["target_directory"] = str(directory)
    response = await client.post(
        f"/api/admin/bots/{stage.bot.id}/switch-relay",
        json=body,
        headers={"If-Match": str(stage.bot.version)},
    )
    assert response.status_code == 200, response.text
    await db_session.refresh(stage.bot)


async def copies(db_session) -> list[WorkspaceCopy]:
    return list(
        await db_session.scalars(select(WorkspaceCopy).execution_options(populate_existing=True))
    )


async def tick(db_engine, stage, after: timedelta) -> dict[str, int]:
    return await stale_copies.tick(make_session_factory(db_engine), stage.cipher, utcnow() + after)


def settle(root, seconds=5.0):
    folder = root / retire.RETIRED_DIR
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not folder.exists() or not any(folder.iterdir()):
            return
        time.sleep(0.02)
    raise AssertionError("moved entries were not removed")


async def test_copy_switch_registers_the_old_copy_then_slims_and_removes_it(
    client, db_session, db_engine, stage
):
    await switch(client, db_session, stage, stage.target)
    assert (stage.target_dir / "notes.txt").read_text() == "untracked notes"
    (row,) = await copies(db_session)
    assert (row.bot_id, row.relay_server_id) == (stage.bot.id, stage.old.id)
    assert (row.working_dir, row.stage, row.source) == (str(stage.source_dir), "full", "switch")

    # 没到期：什么都不做，节点一次都不问。
    stage.calls.clear()
    assert await tick(db_engine, stage, timedelta(days=6)) == {
        "slimmed": 0,
        "removed": 0,
        "retry": 0,
        "checked": 0,
    }
    assert stage.calls == [] and (stage.source_dir / "node_modules").exists()

    # 离开 7 天：瘦身，只留 Git 仓库本身、凭据文件和标记。
    counts = await tick(db_engine, stage, timedelta(days=7, minutes=1))
    assert counts == {"slimmed": 1, "removed": 0, "retry": 0, "checked": 0}
    assert not (stage.source_dir / "node_modules").exists()
    assert not (stage.source_dir / "notes.txt").exists()
    assert (stage.source_dir / "app.py").read_text() == "print(1)\n"
    assert (stage.source_dir / ".git").is_dir()
    assert (stage.source_dir / ".env").read_text() == "TOKEN=synthetic\n"
    (row,) = await copies(db_session)
    assert row.stage == "slim" and row.next_attempt_at == row.left_at + stale_copies.REMOVE_AFTER
    # 新目录一点没动。
    assert (stage.target_dir / "notes.txt").read_text() == "untracked notes"
    settle(stage.src_root)

    # 离开 30 天：整个删掉，登记跟着删。
    counts = await tick(db_engine, stage, timedelta(days=30, minutes=1))
    assert counts == {"slimmed": 0, "removed": 1, "retry": 0, "checked": 0}
    assert not stage.source_dir.exists()
    assert await copies(db_session) == []
    assert (stage.target_dir / "app.py").exists()


async def test_using_an_existing_directory_registers_nothing(client, db_session, stage):
    """「使用已有目录」没有复制：原目录里可能有别处没有的内容，不登记。"""
    stage.agents[stage.target.id].dispatch(
        {
            "type": "workspace-init",
            "working_dir": str(stage.target_dir),
            "bot_id": str(stage.bot.id),
        }
    )
    await switch(client, db_session, stage, stage.target, mode="existing")
    assert stage.bot.relay_server_id == stage.target.id
    assert await copies(db_session) == []


async def test_switching_back_voids_the_registration(client, db_session, db_engine, stage):
    await switch(client, db_session, stage, stage.target)
    await switch(client, db_session, stage, stage.old)
    (row,) = await copies(db_session)
    # 原目录又在用了；这回留下的是目标节点上的那份。
    assert (row.relay_server_id, row.working_dir) == (stage.target.id, str(stage.target_dir))
    await tick(db_engine, stage, timedelta(days=40))
    assert stage.source_dir.exists() and not stage.target_dir.exists()


async def test_a_directory_in_use_again_is_never_touched(client, db_session, db_engine, stage):
    """登记还在、目录却又是某个员工的当前目录（同一节点同一路径）：登记作废，不动目录。"""
    await switch(client, db_session, stage, stage.target)
    stage.bot.relay_server_id, stage.bot.working_dir = stage.old.id, str(stage.source_dir)
    await db_session.commit()
    stage.calls.clear()
    assert await tick(db_engine, stage, timedelta(days=40)) == {
        "slimmed": 0,
        "removed": 0,
        "retry": 0,
        "checked": 0,
    }
    assert stage.calls == [] and (stage.source_dir / "notes.txt").exists()
    assert await copies(db_session) == []


async def test_a_directory_shared_with_the_current_one_is_never_touched(
    client, db_session, db_engine, stage, monkeypatch
):
    """旧副本与员工当前目录是共享盘上的同一份（现场探测）：登记作废，不动目录。"""
    await switch(client, db_session, stage, stage.target)

    async def shared(bot, current, relay, working_dir, cipher):
        assert (current.id, relay.id) == (stage.target.id, stage.old.id)
        assert working_dir == str(stage.source_dir)
        return True

    monkeypatch.setattr(stale_copies, "_same_directory", shared)
    await tick(db_engine, stage, timedelta(days=40))
    assert (stage.source_dir / "notes.txt").exists()
    assert await copies(db_session) == []


@pytest.mark.parametrize("offline", ["old", "target"])
async def test_nothing_happens_while_either_node_is_unreachable(
    client, db_session, db_engine, stage, offline
):
    """旧副本所在的节点不在线删不了；员工当前节点不在线探测不了是不是同一份，也不删。"""
    await switch(client, db_session, stage, stage.target)
    stage.down.add(getattr(stage, offline).id)
    counts = await tick(db_engine, stage, timedelta(days=40))
    assert counts == {"slimmed": 0, "removed": 0, "retry": 1, "checked": 0}
    assert (stage.source_dir / "notes.txt").exists()
    (row,) = await copies(db_session)
    assert row.attempts == 1 and row.error_code


async def test_nodes_that_cannot_retire_are_left_for_later(client, db_session, db_engine, stage):
    await switch(client, db_session, stage, stage.target)
    stage.ping[stage.old.id] = {"workspace_retire": 0}
    await tick(db_engine, stage, timedelta(days=40))
    (row,) = await copies(db_session)
    assert row.error_code == "node_outdated" and (stage.source_dir / "notes.txt").exists()
    assert (stage.old.id, "workspace-retire") not in stage.calls


async def test_a_directory_marked_for_someone_else_voids_the_registration(
    client, db_session, db_engine, stage
):
    await switch(client, db_session, stage, stage.target)
    (stage.source_dir / ".coreman-workspace.json").write_text('{"bot_id": "someone-else"}')
    await tick(db_engine, stage, timedelta(days=40))
    assert (stage.source_dir / "notes.txt").exists()
    assert await copies(db_session) == []


async def test_a_moving_employee_is_left_alone(client, db_session, db_engine, stage):
    await switch(client, db_session, stage, stage.target)
    stage.bot.workspace_state = "migrating"
    await db_session.commit()
    stage.calls.clear()
    await tick(db_engine, stage, timedelta(days=40))
    assert stage.calls == [] and (stage.source_dir / "notes.txt").exists()
    (row,) = await copies(db_session)
    assert row.attempts == 0


async def test_the_platform_switch_turns_cleanup_off(client, db_session, db_engine, stage):
    await switch(client, db_session, stage, stage.target)
    db_session.add(Setting(key=stale_copies.SETTING_KEY, value="off"))
    await db_session.commit()
    stage.calls.clear()
    await tick(db_engine, stage, timedelta(days=40))
    assert stage.calls == [] and (stage.source_dir / "notes.txt").exists()
    assert len(await copies(db_session)) == 1


async def test_nodes_report_copies_the_platform_has_no_record_of(db_session, stage):
    """节点报上来的目录只列出来（found），管理员确认之后才按期限处理。"""
    stray = str(stage.src_root / "left-behind")
    items = [
        {"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1234},
        # 现在有员工在用的不算旧副本。
        {"working_dir": stage.bot.working_dir, "bot_id": stage.bot.id, "bytes": 99},
    ]
    await stale_copies.report_found(db_session, stage.old, items)
    await db_session.commit()
    (row,) = await copies(db_session)
    assert (row.working_dir, row.stage, row.source, row.size_bytes) == (
        stray,
        "found",
        "node",
        1234,
    )
    assert row.next_attempt_at is None and row.left_at is None

    now = utcnow()
    stale_copies.confirm(row, left_at=now - timedelta(days=10), now=now)
    await db_session.commit()
    (row,) = await copies(db_session)
    assert row.stage == "full" and row.next_attempt_at == now

    # 再报一次只更新占用；确认过的不会因为这次没报而消失。
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 5}]
    )
    await stale_copies.report_found(db_session, stage.old, [])
    await db_session.commit()
    (row,) = await copies(db_session)
    assert row.size_bytes == 5 and row.stage == "full"


@pytest.mark.parametrize("shared", [True, False])
async def test_found_copies_on_a_shared_disk_are_probed_and_hidden(
    client, db_session, db_engine, stage, monkeypatch, shared
):
    """几个节点挂同一块共享盘：一台把员工在另一台上正用着的目录报上来。探测出是同一份的不列给管理员，
    隔天再探；不是的照常等管理员确认。"""
    await switch(client, db_session, stage, stage.target)
    probes = []

    async def same(bot, current, relay, working_dir, cipher):
        probes.append((current.id, relay.id, working_dir))
        return shared

    monkeypatch.setattr(stale_copies, "_same_directory", same)
    stray = str(stage.src_root / "on-shared-disk")
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1}]
    )
    await db_session.execute(delete(WorkspaceCopy).where(WorkspaceCopy.working_dir != stray))
    await db_session.commit()
    counts = await tick(db_engine, stage, timedelta(0))
    assert counts["checked"] == 1
    assert probes == [(stage.target.id, stage.old.id, stray)]
    (row,) = await copies(db_session)
    assert row.stage == "found" and row.next_attempt_at is not None
    assert (row.error_code == stale_copies.SHARED) is shared
    listed = [item["working_dir"] for item in await stale_copies.listing(db_session)]
    assert listed == ([] if shared else [stray])
    # 没到再探的时间不探；到了再探一次。
    await tick(db_engine, stage, timedelta(hours=1))
    assert len(probes) == 1
    await tick(db_engine, stage, stale_copies.FOUND_RECHECK + timedelta(hours=1))
    assert len(probes) == 2


async def test_found_copies_disappear_when_the_node_stops_reporting_them(db_session, stage):
    stray = str(stage.src_root / "left-behind")
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1}]
    )
    await db_session.commit()
    await stale_copies.report_found(db_session, stage.old, [])
    await db_session.commit()
    assert await copies(db_session) == []


async def test_instances_of_one_node_reporting_together_register_a_directory_once(
    db_session, db_engine, stage
):
    """同一节点的几个实例同时报同一份目录，只登记一条。"""
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    sibling = await add_node_relay(db_session, provider="codex", node=node)
    await db_session.commit()
    stray = str(stage.src_root / "left-behind")
    factory = make_session_factory(db_engine)

    async def report(relay_id):
        async with factory() as session:
            relay = await session.get(RelayServer, relay_id)
            await stale_copies.report_found(
                session, relay, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 7}]
            )
            await asyncio.sleep(0.2)
            await session.commit()

    await asyncio.gather(report(stage.old.id), report(sibling.id))
    (row,) = await copies(db_session)
    assert row.working_dir == stray and row.stage == "found"


async def test_duplicates_registered_earlier_are_merged_on_the_next_report(db_session, stage):
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    sibling = await add_node_relay(db_session, provider="codex", node=node)
    third = await add_node_relay(db_session, provider="opencode", node=node)
    stray = str(stage.src_root / "left-behind")
    for relay in (stage.old, sibling, third):
        db_session.add(
            WorkspaceCopy(
                bot_id=stage.bot.id,
                relay_server_id=relay.id,
                working_dir=stray,
                stage="found",
                source="node",
            )
        )
    await db_session.commit()
    await stale_copies.report_found(
        db_session, sibling, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 9}]
    )
    await db_session.commit()
    (row,) = await copies(db_session)
    assert (row.stage, row.size_bytes) == ("found", 9)


async def test_a_directory_overlapping_an_employee_directory_is_never_touched(
    client, db_session, db_engine, stage
):
    """别的员工的工作目录建在旧副本里面（或旧副本在它里面）：登记作废，什么都不动。"""
    await switch(client, db_session, stage, stage.target)
    other = Bot(
        bot_key="other",
        platform="wecom",
        name="other",
        created_by=stage.bot.created_by,
        relay_server_id=stage.old.id,
        working_dir=str(stage.source_dir / "sub"),
        credentials_enc="",
        model=stage.bot.model,
    )
    db_session.add(other)
    await db_session.commit()
    (stage.source_dir / "sub").mkdir()
    (stage.source_dir / "sub" / "work.txt").write_text("in use")
    stage.calls.clear()
    await tick(db_engine, stage, timedelta(days=40))
    assert (stage.old.id, "workspace-retire") not in stage.calls
    assert (stage.source_dir / "sub" / "work.txt").exists()
    assert await copies(db_session) == []


async def test_reserving_a_directory_voids_the_copies_it_overlaps(client, db_session, stage):
    from coreman.core.bots.workspace import reserve_workspace

    await switch(client, db_session, stage, stage.target)
    assert len(await copies(db_session)) == 1
    await reserve_workspace(db_session, stage.old.id, str(stage.source_dir / "inside"))
    await db_session.commit()
    assert await copies(db_session) == []


async def test_reserving_waits_for_a_cleanup_in_flight(
    client, db_session, db_engine, stage, monkeypatch
):
    """正在清理的登记锁着行：这时要用这份目录的换机等不到就报 409，不会和清理交错。"""
    from coreman.core.bots.workspace import reserve_workspace
    from coreman.core.errors import ApiError

    await switch(client, db_session, stage, stage.target)
    (row,) = await copies(db_session)
    monkeypatch.setattr(stale_copies, "VOID_WAIT", "200ms")
    async with make_session_factory(db_engine)() as holder:
        await holder.scalar(
            select(WorkspaceCopy).where(WorkspaceCopy.id == row.id).with_for_update()
        )
        with pytest.raises(ApiError) as raised:
            await reserve_workspace(db_session, stage.old.id, str(stage.source_dir))
        assert raised.value.status_code == 409
        await holder.rollback()
    await db_session.rollback()
    assert len(await copies(db_session)) == 1


@pytest.mark.parametrize("origin", [None, "adopted"])
async def test_directories_the_platform_did_not_create_wait_for_a_confirmation(
    client, db_session, db_engine, stage, origin
):
    """接管来的现成目录、升级前建的目录：节点不动，登记改成待确认；管理员确认之后才清。"""
    import json

    marker = stage.source_dir / ".coreman-workspace.json"
    data = {k: v for k, v in json.loads(marker.read_text()).items() if k != "origin"}
    marker.write_text(json.dumps({**data, **({"origin": origin} if origin else {})}))
    await switch(client, db_session, stage, stage.target)

    await tick(db_engine, stage, timedelta(days=8))

    (row,) = await copies(db_session)
    assert (row.stage, row.error_code) == ("found", "unverified")
    assert (stage.source_dir / "notes.txt").exists()
    # 待确认的不再自动处理。
    stage.calls.clear()
    await tick(db_engine, stage, timedelta(days=40))
    assert stage.calls == []

    await login_as(client, db_session, role="platform_admin")
    confirmed = await client.post(f"/api/admin/workspace-copies/{row.id}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    counts = await tick(db_engine, stage, timedelta(days=8))
    assert counts["slimmed"] == 1
    assert not (stage.source_dir / "notes.txt").exists()
    assert (stage.source_dir / ".env").exists()


async def test_a_copy_used_after_the_recorded_leave_waits_for_a_confirmation(
    client, db_session, db_engine, stage
):
    """登记之后目录又被对话用过（员工经别的路径写法回来过）：不动，改成待确认、离开时间作废。"""
    from runtime_daemon import workspace as node_workspace

    await switch(client, db_session, stage, stage.target)
    (row,) = await copies(db_session)
    row.left_at = utcnow() - timedelta(days=9)
    row.next_attempt_at = utcnow()
    await db_session.commit()
    node_workspace.touch_marker(stage.source_dir)

    await tick(db_engine, stage, timedelta(seconds=1))

    (row,) = await copies(db_session)
    assert (row.stage, row.error_code, row.left_at) == ("found", "used_since", None)
    assert (stage.source_dir / "notes.txt").exists()
