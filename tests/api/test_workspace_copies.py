"""员工换走之后留在原节点上的旧副本：换机时登记、到期瘦身、到期删除（stale_copies）。"""

from __future__ import annotations

import asyncio
import subprocess
import time
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from coreman.core.bots import stale_copies, workspace_transfer
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting, User, WorkspaceCopy
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import memory_transfer
from coreman.core.relay import agent_client, node_links
from coreman.core.timeutils import utcnow
from runtime_daemon import retire
from runtime_daemon.agent import Agent, OperationError
from tests.api.conftest import login_as, login_existing
from tests.fakes.runtime_node import add_node, add_node_relay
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
    bot, old, cipher = await seed_bot(db_session, model="claude-sonnet-5-6")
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


async def ask(client, db_session, stage, relay, mode="copy", directory=None):
    await db_session.refresh(stage.bot)
    body = {"relay_server_id": str(relay.id), "workspace_mode": mode}
    if directory is not None:
        body["target_directory"] = str(directory)
    return await client.post(
        f"/api/admin/bots/{stage.bot.id}/switch-relay",
        json=body,
        headers={"If-Match": str(stage.bot.version)},
    )


async def switch(client, db_session, stage, relay, mode="copy", directory=None):
    response = await ask(client, db_session, stage, relay, mode, directory)
    assert response.status_code == 200, response.text
    await db_session.refresh(stage.bot)


async def init(stage, relay, directory):
    """在 `relay` 上给这位员工建好一份工作目录。"""
    where = {"working_dir": str(directory), "bot_id": str(stage.bot.id)}
    stage.agents[relay.id].dispatch({"type": "workspace-init", **where})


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


async def test_using_an_existing_directory_leaves_the_old_one_for_a_person(
    client, db_session, db_engine, stage
):
    """「使用已有目录」没有复制：原目录里可能有别处没有的内容，不自己清理，也不许复制回去盖掉。"""
    await init(stage, stage.target, stage.target_dir)
    await switch(client, db_session, stage, stage.target, mode="existing")
    assert stage.bot.relay_server_id == stage.target.id
    (row,) = await copies(db_session)
    assert (row.relay_server_id, row.working_dir) == (stage.old.id, str(stage.source_dir))
    assert (row.stage, row.source, row.error_code) == ("found", "switch", stale_copies.UNCOPIED)
    assert row.left_at is not None and row.next_attempt_at is None
    refused = await ask(client, db_session, stage, stage.old)
    assert refused.status_code == 409 and "没有把文件带过去" in refused.json()["message"]
    # 只针对这个位置：换到那台节点的别的目录照常。
    await switch(client, db_session, stage, stage.old, directory=stage.src_root / "beside")
    left = {item.working_dir: item.error_code for item in await copies(db_session)}
    assert left == {str(stage.source_dir): stale_copies.UNCOPIED, str(stage.target_dir): None}
    assert (stage.source_dir / "notes.txt").read_text() == "untracked notes"


async def test_the_first_instance_an_employee_gets_leaves_nothing_behind(client, db_session, stage):
    """还没绑过实例的员工用现成的目录：没有旧副本，会话里也没有「没带过来」可说。"""
    await init(stage, stage.target, stage.target_dir)
    stage.bot.relay_server_id = None
    await db_session.commit()
    await switch(client, db_session, stage, stage.target, mode="existing")
    assert stage.bot.workspace_env_note is None and await copies(db_session) == []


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
    # 正要回到的就是这份：没换成还要用，登记不作废。
    stage.bot.workspace_target_relay_id = stage.old.id
    stage.bot.workspace_target_dir = str(stage.source_dir)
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
    for beside, left in (("beside", 1), (f"{stage.bot.bot_key}/inside", 0)):
        await reserve_workspace(db_session, stage.old.id, str(stage.src_root / beside))
        await db_session.commit()
        assert len(await copies(db_session)) == left


async def test_a_directory_on_the_way_in_keeps_its_registration(client, db_session, stage):
    """还在换过来的路上：没换成的话这份旧副本还得有人管，登记先留着。"""
    from coreman.core.bots.workspace import reserve_workspace

    await switch(client, db_session, stage, stage.target)
    await reserve_workspace(
        db_session, stage.old.id, str(stage.source_dir), bot_id=stage.bot.id, moving=True
    )
    await db_session.commit()
    assert len(await copies(db_session)) == 1


async def left_offline(db_session, stage) -> WorkspaceCopy:
    """员工在 old 上时那台断了，换到 target 上已有的目录接着做；old 又恢复了。"""
    await init(stage, stage.target, stage.target_dir)
    stage.bot.relay_server_id = stage.target.id
    stage.bot.working_dir = str(stage.target_dir)
    await stale_copies.moved(
        db_session, stage.bot, stage.old, str(stage.source_dir), copied=False, now=utcnow()
    )
    await db_session.commit()
    (row,) = await copies(db_session)
    return row


async def test_what_was_left_on_a_node_that_went_down_waits_for_a_person(
    client, db_session, db_engine, stage
):
    """断线换走的没有复制，没推送的改动可能只在那里：不自己清理，也不因为节点没报就忘掉。"""
    row = await left_offline(db_session, stage)
    assert (row.stage, row.error_code) == ("found", stale_copies.UNCOPIED)
    stage.calls.clear()
    await tick(db_engine, stage, timedelta(days=40))
    assert stage.calls == [] and (stage.source_dir / "notes.txt").exists()
    # 节点刚恢复时还当他在那里，不会报上来；报上来的只更新占用。
    await stale_copies.report_found(db_session, stage.old, [])
    item = {"working_dir": str(stage.source_dir), "bot_id": stage.bot.id, "bytes": 77}
    await stale_copies.report_found(db_session, stage.old, [item])
    await db_session.commit()
    (listed,) = await stale_copies.listing(db_session)
    assert listed["id"] == str(row.id) and listed["size_bytes"] == 77
    assert (listed["error_code"], listed["next_step"]) == (stale_copies.UNCOPIED, None)
    # 过了很久才确认的，期限也从确认这一刻算：里面可能有要找回来的改动。
    row.left_at = utcnow() - timedelta(days=20)
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    confirmed = await client.post(f"/api/admin/workspace-copies/{row.id}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    assert (await tick(db_engine, stage, timedelta(days=6)))["slimmed"] == 0
    assert (stage.source_dir / "notes.txt").exists()
    # 之后照常瘦身。
    assert (await tick(db_engine, stage, timedelta(days=8)))["slimmed"] == 1
    assert not (stage.source_dir / "notes.txt").exists()


async def test_going_back_to_what_was_left_uses_it_as_it_is(client, db_session, stage):
    """回到断线时留下的那份：不许把文件复制过去盖掉，用「使用已有目录」。"""
    await left_offline(db_session, stage)
    refused = await ask(client, db_session, stage, stage.old)
    assert refused.status_code == 409 and "使用已有目录" in refused.json()["message"]
    assert len(await copies(db_session)) == 1

    await switch(client, db_session, stage, stage.old, mode="existing")
    assert stage.bot.relay_server_id == stage.old.id
    assert (stage.source_dir / "notes.txt").read_text() == "untracked notes"
    # 他又在用了，不再是旧副本；这回留在 target 上的那份同样没有复制。
    (row,) = await copies(db_session)
    assert (row.relay_server_id, row.error_code) == (stage.target.id, stale_copies.UNCOPIED)
    # 文件没跟着过来，会话里要告诉他。
    assert stage.bot.workspace_env_note["old"] is True


@pytest.mark.parametrize("hops", [1, 2])
async def test_going_back_over_a_shared_disk_counts_as_being_back(client, db_session, stage, hops):
    """没带走文件的那份在共用盘上，从挂着同一块盘的另一台回到它也算回来了：盘在各台上挂的路径可以
    不同，两台之间也不一定直接探明过。"""
    await left_offline(db_session, stage)
    beside = await add_node_relay(db_session, name="beside", workspace_root="/mnt/disk")
    between = await add_node_relay(db_session, name="between", workspace_root="/mnt/between")

    async def arrive(directory) -> list[str | None]:
        stage.bot.relay_server_id, stage.bot.working_dir = beside.id, directory
        await stale_copies.moved(db_session, stage.bot, None, "", copied=False, now=utcnow())
        return [row.error_code for row in await copies(db_session)]

    there = f"/mnt/disk/{stage.bot.bot_key}"
    # 不是同一块盘：换到的是另一份，留下的那份照旧等人确认。
    assert await arrive(there) == [stale_copies.UNCOPIED]
    chain = [stage.old, beside] if hops == 1 else [stage.old, between, beside]
    for one, other in zip(chain, chain[1:], strict=False):
        await node_links.record(
            db_session, one.runtime_node_id, other.runtime_node_id, True, utcnow()
        )
    assert await arrive("/mnt/disk/elsewhere") == [stale_copies.UNCOPIED]
    assert await arrive(there) == []


async def installed_again(db_session, stage, renamed=False) -> RelayServer:
    """old 断着的时候，同一台机器重新安装了 Runtime：平台上多出一个节点，看到的还是原来那份目录。"""
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    node.heartbeat_at = utcnow() - timedelta(hours=1)
    fresh = await add_node(db_session, name="old-again", workspace_root=node.workspace_root)
    fresh.hostname = "another" if renamed else node.hostname
    fresh.username = node.username
    relay = await add_node_relay(db_session, node=fresh)
    stage.agents[relay.id] = stage.agents[stage.old.id]
    await db_session.commit()
    return relay


@pytest.mark.parametrize("renamed", [False, True])
async def test_a_machine_installed_again_still_holds_what_was_left(
    client, db_session, stage, renamed
):
    """从重新安装出来的节点看到的是同一份，一样不许盖掉。两边都没报过本机指纹时，主机名对得上，他到了那里
    才算回来了；对不上的可能是换上来的另一台，原来那份仍旧护着。"""
    await left_offline(db_session, stage)
    again = await installed_again(db_session, stage, renamed)
    refused = await ask(client, db_session, stage, again)
    assert refused.status_code == 409 and "使用已有目录" in refused.json()["message"]
    await switch(client, db_session, stage, again, mode="existing")
    assert stage.bot.working_dir == str(stage.source_dir)
    assert (stage.source_dir / "notes.txt").read_text() == "untracked notes"
    kept = {row.relay_server_id for row in await copies(db_session)}
    assert kept == {stage.target.id} | ({stage.old.id} if renamed else set())
    if renamed:
        assert (await ask(client, db_session, stage, stage.old)).status_code == 409


async def test_a_machine_installed_again_through_the_real_endpoints(client, db_session, stage):
    """新节点由真的安装链接、注册、心跳接口产生，本机指纹一样：平台认得出是同一台。"""
    await left_offline(db_session, stage)
    old = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    old.machine_fingerprint, old.heartbeat_at = "a" * 64, utcnow() - timedelta(minutes=1)
    await db_session.commit()
    root = str(stage.src_root)
    link = await client.post(
        "/api/admin/runtime-nodes/install-links", json={"workspace_root": root, "name": "again"}
    )
    assert link.status_code == 200, link.text
    body = {
        "install_token": link.json()["data"]["url"].split("/install/")[1].split("/")[0],
        "node_id": str(uuid.uuid4()),
        "node_token": "n" * 43,
        "hostname": "renamed",
        "username": old.username,
        "platform": old.platform,
        "architecture": old.architecture,
        "version": "test",
        "workspace_root": root,
    }
    assert (await client.post("/api/runtime/enroll", json=body)).status_code == 200
    beat = await client.post(
        "/api/runtime/heartbeat",
        headers={"X-Runtime-ID": body["node_id"], "Authorization": f"Bearer {body['node_token']}"},
        json={
            "claude": {"installed": True, "login": "ready"},
            "codex": {},
            "version": "test",
            "service_status": "foreground",
            "machine": "a" * 64,
        },
    )
    assert beat.status_code == 200, beat.text
    seen = await node_links.seen_at(db_session, old, str(stage.source_dir), sure=True)
    assert (uuid.UUID(body["node_id"]), str(stage.source_dir)) in seen
    again = await db_session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == uuid.UUID(body["node_id"]),
            RelayServer.model_provider == "claude",
        )
    )
    stage.agents[again.id] = stage.agents[stage.old.id]
    assert (await ask(client, db_session, stage, again)).status_code == 409


@pytest.mark.parametrize("known", [None, "found", stale_copies.SHARED])
async def test_what_was_left_is_reported_again_by_the_new_node(client, db_session, stage, known):
    """重新安装出来的节点把那份报上来，同样标成没带走文件：管理员把原来的节点删掉之后，它接着护着。"""
    left = await left_offline(db_session, stage)
    # 那份目录里的一个子目录，他后来也用过、也没带走：离开的时间以最后一次为准。
    last = left.left_at + timedelta(hours=1)
    await stale_copies.register(
        db_session,
        bot_id=stage.bot.id,
        relay=stage.old,
        working_dir=str(stage.source_dir / "sub"),
        now=last,
        held=stale_copies.UNCOPIED,
    )
    again = await installed_again(db_session, stage)
    where = {"bot_id": stage.bot.id, "working_dir": str(stage.source_dir)}
    if known is not None:
        code = known if known == stale_copies.SHARED else None
        row = WorkspaceCopy(
            **where, relay_server_id=again.id, stage="found", source="node", error_code=code
        )
        row.next_attempt_at = utcnow()
        db_session.add(row)
    await stale_copies.report_found(db_session, again, [{**where, "bytes": 3}])
    await db_session.commit()
    (mine,) = [row for row in await copies(db_session) if row.relay_server_id == again.id]
    assert (mine.stage, mine.size_bytes) == ("found", 3)
    if known == stale_copies.SHARED:
        # 探明过就是他正在用的那一份：不是留下来的。
        assert (mine.source, mine.error_code) == ("node", stale_copies.SHARED)
        return
    assert (mine.source, mine.error_code) == ("switch", stale_copies.UNCOPIED)
    assert (mine.left_at, mine.next_attempt_at) == (last, None)
    await db_session.execute(
        delete(WorkspaceCopy).where(WorkspaceCopy.relay_server_id == stage.old.id)
    )
    await db_session.commit()
    assert (await ask(client, db_session, stage, again)).status_code == 409


async def same_disk(db_session, stage) -> RelayServer:
    """与 old 挂着同一块盘的另一台节点，已经探明。"""
    beside = await add_node_relay(db_session, name="beside", workspace_root=str(stage.src_root))
    stage.agents[beside.id] = stage.agents[stage.old.id]
    await node_links.record(
        db_session, stage.old.runtime_node_id, beside.runtime_node_id, True, utcnow()
    )
    await db_session.commit()
    return beside


@pytest.mark.parametrize("days", [8, 31])
async def test_an_earlier_leave_does_not_clean_up_what_was_left_later(
    client, db_session, db_engine, stage, days
):
    """共用盘上的同一份目录，他从两台节点各离开过一次：前一次带走了文件，后一次没有。前一次登记的
    到期时不清理，等管理员确认。"""
    beside = await same_disk(db_session, stage)
    await switch(client, db_session, stage, stage.target)
    await switch(client, db_session, stage, beside)
    assert stage.bot.working_dir == str(stage.source_dir)
    report = stage.source_dir / "report.txt"
    report.write_text("还没交付的报告\n")
    await switch(client, db_session, stage, stage.target, mode="existing")
    assert {row.relay_server_id: row.error_code for row in await copies(db_session)} == {
        stage.old.id: None,
        beside.id: stale_copies.UNCOPIED,
    }
    counts = await tick(db_engine, stage, timedelta(days=days))
    assert (counts["slimmed"], counts["removed"]) == (0, 0) and report.exists()
    (row,) = await copies(db_session)
    assert (row.relay_server_id, row.error_code) == (beside.id, stale_copies.UNCOPIED)
    # 确认之后照常清理。
    await login_as(client, db_session, role="platform_admin")
    confirmed = await client.post(f"/api/admin/workspace-copies/{row.id}/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    assert (await tick(db_engine, stage, timedelta(days=8)))["slimmed"] == 1
    assert not report.exists()


async def test_a_later_leave_that_took_the_files_is_cleaned_up_on_time(
    client, db_session, db_engine, stage
):
    """反过来，后一次把文件都带走了：到期照常清理，不等前一次的确认。"""
    beside = await same_disk(db_session, stage)
    await left_offline(db_session, stage)
    await stale_copies.register(
        db_session,
        bot_id=stage.bot.id,
        relay=beside,
        working_dir=str(stage.source_dir),
        now=utcnow() + timedelta(minutes=1),
    )
    item = {"working_dir": str(stage.source_dir), "bot_id": stage.bot.id, "bytes": 1}
    await stale_copies.report_found(db_session, beside, [item])
    await db_session.commit()
    assert (await tick(db_engine, stage, timedelta(days=8)))["slimmed"] == 1
    assert not (stage.source_dir / "notes.txt").exists()


async def test_places_he_left_one_after_another_are_cleaned_up_separately(
    client, db_session, db_engine, stage
):
    """先后离开的是两处不同的目录：各按各的时间清理。"""
    await switch(client, db_session, stage, stage.target)
    await switch(client, db_session, stage, stage.old, directory=stage.src_root / "beside")
    assert (await tick(db_engine, stage, timedelta(days=8)))["slimmed"] == 2


async def test_a_report_in_flight_while_he_leaves_is_labelled_too(
    client, db_session, db_engine, stage, monkeypatch
):
    """同一节点的另一个实例正在上报他的目录，他这时用「使用已有目录」换走：报上来的那条也标着没带走
    文件，下次上报并成一条之后还护着。"""
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    sibling = await add_node_relay(db_session, provider="codex", node=node)
    await db_session.commit()
    await init(stage, stage.target, stage.target_dir)
    item = {"working_dir": str(stage.source_dir), "bot_id": stage.bot.id, "bytes": 1}
    look, left = stale_copies.occupied, []

    async def occupied(session, relay, directory):
        if not left:
            left.append(True)
            await switch(client, db_session, stage, stage.target, mode="existing")
        return await look(session, relay, directory)

    monkeypatch.setattr(stale_copies, "occupied", occupied)
    factory = make_session_factory(db_engine)
    for found in (2, 1):
        async with factory() as other:
            relay = await other.get(RelayServer, sibling.id)
            await stale_copies.report_found(other, relay, [item])
            await other.commit()
        rows = [(row.source, row.error_code) for row in await copies(db_session)]
        assert rows == [("switch", stale_copies.UNCOPIED)] * found
    assert (await ask(client, db_session, stage, stage.old)).status_code == 409


@pytest.mark.parametrize("known", [True, False])
async def test_a_directory_chosen_by_hand_says_nothing_about_the_shared_disk(
    client, db_session, stage, monkeypatch, known
):
    """两台节点共不共用工作区，只有默认会用的那个目录看得出来；指定了别的，探到什么都不改记录。"""
    beside = await same_disk(db_session, stage)
    ends = (stage.old.runtime_node_id, beside.runtime_node_id)
    await node_links.record(db_session, *ends, known, utcnow())
    await db_session.commit()

    async def shared(*_args, **_kwargs):
        return not known

    monkeypatch.setattr(workspace_transfer, "shared_directory", shared)
    other = stage.src_root / "another"
    await init(stage, beside, other)
    await switch(client, db_session, stage, beside, mode="existing", directory=other)
    assert await node_links.shared_with(db_session, ends[0]) == ({ends[1]} if known else set())
    if known:
        # 留在共用盘上的那份仍旧护着。
        refused = await ask(client, db_session, stage, beside, directory=stage.source_dir)
        assert refused.status_code == 409


async def test_what_was_left_outside_the_workspace_is_only_known_on_its_own_node(
    client, db_session, stage
):
    """项目主目录后来改过，留下的那份在外面了：说不出它在共用盘的另一台上是哪里。"""
    row = await left_offline(db_session, stage)
    beside = await add_node_relay(db_session, name="beside", workspace_root="/mnt/disk")
    node = await db_session.get(RuntimeNode, stage.old.runtime_node_id)
    await node_links.record(db_session, node.id, beside.runtime_node_id, True, utcnow())
    node.workspace_root = str(stage.src_root / "projects")
    left = await stale_copies.uncopied(db_session, stage.bot)
    assert left == [(row.id, node.id, str(stage.source_dir))]


async def test_another_directory_on_the_same_instance_is_a_move_too(client, db_session, stage):
    """同一个实例上换目录：原来那份没带走文件，再把文件复制过去一样会盖掉。"""
    other = stage.src_root / "other"
    await init(stage, stage.old, other)
    await switch(client, db_session, stage, stage.old, mode="existing", directory=other)
    refused = await ask(client, db_session, stage, stage.old, directory=stage.source_dir)
    assert refused.status_code == 409 and "使用已有目录" in refused.json()["message"]
    # 在它里面、把它包在里面的目录也一样。
    refused = await ask(client, db_session, stage, stage.old, directory=stage.source_dir / "sub")
    assert refused.status_code == 409
    assert (stage.source_dir / "notes.txt").read_text() == "untracked notes"
    await switch(client, db_session, stage, stage.old, mode="existing", directory=stage.source_dir)
    (row,) = await copies(db_session)
    assert row.working_dir == str(other)


@pytest.mark.parametrize(("same", "planned"), [(True, True), (True, False), (False, True)], ids=str)
async def test_finding_the_same_directory_remembers_that_the_nodes_share_a_disk(
    client, db_session, db_engine, stage, monkeypatch, same, planned
):
    """探测出两台节点上是同一份：在两边工作区里位置也一样的，说明共用的是整个工作区，记下来；
    位置不一样的说明不了。"""
    await switch(client, db_session, stage, stage.target)
    seen = stage.source_dir if planned else stage.src_root / "elsewhere"
    await db_session.execute(delete(WorkspaceCopy))
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": str(seen), "bot_id": stage.bot.id, "bytes": 1}]
    )
    await db_session.commit()

    async def shared(*_args, **_kwargs):
        return same

    monkeypatch.setattr(workspace_transfer, "shared_directory", shared)
    assert (await tick(db_engine, stage, timedelta(0)))["checked"] == 1
    (row,) = await copies(db_session)
    assert row.error_code == (stale_copies.SHARED if same else None)
    known = await node_links.shared_with(db_session, stage.target.runtime_node_id)
    assert known == ({stage.old.runtime_node_id} if same and planned else set())


@pytest.mark.parametrize("change", ["moved", "moving", "confirmed"])
async def test_a_probe_does_not_hold_up_or_undo_what_happens_meanwhile(
    client, db_session, db_engine, stage, monkeypatch, change
):
    """探测可能要几分钟：期间他换走了、管理员确认了，都不用等它，探到的结论也不作数。"""
    await switch(client, db_session, stage, stage.target)
    stray = str(stage.src_root / "left-behind")
    await db_session.execute(delete(WorkspaceCopy))
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1}]
    )
    await db_session.commit()
    factory, finishing = make_session_factory(db_engine), []

    async def probe(*_args):
        if change == "confirmed":
            (row,) = await copies(db_session)
            stale_copies.confirm(row, left_at=utcnow(), now=utcnow())
            await db_session.commit()
            return True
        if change == "moved":
            await switch(client, db_session, stage, stage.old)
            return True
        # 他正在换走，还差最后提交。
        other = factory()
        bot = await other.get(Bot, stage.bot.id)
        bot.relay_server_id, bot.working_dir = stage.old.id, str(stage.source_dir)
        await stale_copies.moved(
            other, bot, stage.target, str(stage.target_dir), copied=True, now=utcnow()
        )

        async def finish():
            await asyncio.sleep(0.3)
            await other.commit()
            await other.close()

        finishing.append(asyncio.create_task(finish()))
        return True

    monkeypatch.setattr(stale_copies, "_same_directory", probe)
    async with asyncio.timeout(20):
        counts = await tick(db_engine, stage, timedelta(0))
        await asyncio.gather(*finishing)
    assert (counts["checked"], counts["retry"]) == (0, 0)
    (row,) = [row for row in await copies(db_session) if row.working_dir == stray]
    assert (row.error_code, row.attempts) == (None, 0)
    if change == "confirmed":
        assert (row.stage, row.source) == ("full", "manual")
    else:
        # 换到别处了，和现在这份是不是同一份要重新探。
        assert (row.stage, row.source, row.next_attempt_at) == ("found", "node", None)


async def test_a_probe_that_fails_is_tried_again_later(client, db_session, db_engine, stage):
    await switch(client, db_session, stage, stage.target)
    stray = str(stage.src_root / "left-behind")
    await db_session.execute(delete(WorkspaceCopy))
    await stale_copies.report_found(
        db_session, stage.old, [{"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1}]
    )
    await db_session.commit()
    stage.down.add(stage.old.id)
    before = utcnow()
    for attempt in (1, 2):
        assert (await tick(db_engine, stage, timedelta(days=attempt)))["retry"] == 1
        (row,) = await copies(db_session)
        assert (row.stage, row.error_code, row.attempts) == ("found", None, attempt)
        assert row.next_attempt_at > before + timedelta(days=attempt)


async def test_a_moving_employee_keeps_what_the_nodes_reported(db_session, db_engine, stage):
    """员工正在换：节点报上来的那几份先不删（没换成还要用），也先不探是不是同一份。"""
    stray, gone = (str(stage.src_root / name) for name in ("left-behind", "not-reported"))
    for directory in (stray, gone):
        await stale_copies.register(
            db_session, bot_id=stage.bot.id, relay=stage.old, working_dir=directory, now=utcnow()
        )
    for row in await copies(db_session):
        row.source, row.stage, row.next_attempt_at = "node", "found", None
    stage.bot.workspace_state = "migrating"
    stage.bot.workspace_target_relay_id, stage.bot.workspace_target_dir = stage.old.id, stray
    await db_session.commit()
    item = {"working_dir": stray, "bot_id": stage.bot.id, "bytes": 1}
    await stale_copies.report_found(db_session, stage.old, [item])
    await db_session.commit()
    stage.calls.clear()
    assert (await tick(db_engine, stage, timedelta(0)))["retry"] == 2
    assert stage.calls == []
    assert {(row.stage, row.attempts) for row in await copies(db_session)} == {("found", 1)}
    # 没换成：两份都还在；这时才按节点报的删掉不在了的。
    stage.bot.workspace_state = "ready"
    stage.bot.workspace_target_relay_id = stage.bot.workspace_target_dir = None
    await db_session.commit()
    await stale_copies.report_found(db_session, stage.old, [item])
    await db_session.commit()
    assert [row.working_dir for row in await copies(db_session)] == [stray]


@pytest.mark.parametrize("moving", [False, True])
async def test_reserving_waits_for_a_cleanup_in_flight(
    client, db_session, db_engine, stage, monkeypatch, moving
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
            await reserve_workspace(db_session, stage.old.id, str(stage.source_dir), moving=moving)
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
