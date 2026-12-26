"""换运行时途中出岔子：被别的操作接走、直连不通、文件在变、节点断开、一个会话搬不过去。

两端都是真实的节点代码，只在平台发出命令的那一层插进故障；看的是员工最后绑在哪、文件在不在、
给人看的原因说没说清。
"""

import asyncio
import base64
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from coreman.core.bots import workspace_transfer
from coreman.core.bots.workspace_transfer import AgentError
from coreman.core.chat import sessions
from coreman.core.db.models import Bot, User
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import memory_transfer
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.test_workspace_migration import (
    _assistant_agents,
    _copy_switch,
    _direct,
    _git,
    _mirrored_claude_session,
    _real_agents,
    _switch,
)


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """路径短的临时目录：工作目录的路径太长时节点推算不出 Claude 的会话目录，会话搬不过去
    （同 test_workspace_migration）。"""
    with tempfile.TemporaryDirectory(prefix="cm-") as raw:
        yield Path(raw).resolve()


def _wrap(monkeypatch, handler) -> list[tuple[str, str | None]]:
    """平台发给节点的每条命令先交给 `handler(relay, operation, payload, send)`；返回发出过的
    （命令，动作）。`send()` 才真的交给节点。"""
    real = workspace_transfer.call_agent
    steps: list[tuple[str, str | None]] = []

    async def call(relay, cipher, operation, payload=None):
        payload = payload or {}
        steps.append((operation, payload.get("action")))

        async def send(**extra: Any) -> dict[str, Any]:
            return await real(relay, cipher, operation, {**payload, **extra})

        return await handler(relay, operation, payload, send)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    return steps


async def _still_working_on(db_session, bot, relay_id, working_dir) -> None:
    """换机没成：绑定与目录原样，员工接着在原来的运行时上干活。"""
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.working_dir) == (relay_id, working_dir)
    assert bot.workspace_state == "ready"
    assert bot.workspace_operation_id is None and bot.workspace_target_relay_id is None


# ---- 被另一次操作接走 ----------------------------------------------------


async def _take_over(db_engine, bot_id, target_id, by) -> uuid.UUID | None:
    """这次切换还在搬文件时，看护把它收走了，或管理员等过期后又发起了一次。"""
    async with make_session_factory(db_engine)() as session:
        if by == "watchdog":
            assert await workspace_transfer.release_fence(session, bot_id, "切换中断，请重试")
            newer = None
        else:
            row = await session.get(Bot, bot_id, with_for_update=True)
            newer = row.workspace_operation_id = uuid.uuid4()
            row.workspace_phase = "等待进行中的任务结束"
            row.workspace_target_relay_id, row.workspace_target_dir = target_id, "/data/newer"
            row.workspace_deadline = utcnow() + timedelta(minutes=29)
        await session.commit()
        return newer


async def _assert_left_to(db_session, bot, by, newer, target_id) -> None:
    """接走的那一次写下的状态一个字没动。"""
    await db_session.refresh(bot)
    if by == "watchdog":
        assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
        assert bot.workspace_error == "切换中断，请重试"
        return
    assert bot.workspace_state == "migrating" and bot.workspace_operation_id == newer
    assert bot.workspace_phase == "等待进行中的任务结束" and bot.workspace_error is None
    assert (bot.workspace_target_relay_id, bot.workspace_target_dir) == (target_id, "/data/newer")
    assert bot.workspace_deadline > utcnow()


@pytest.mark.parametrize("by", ["watchdog", "another-switch"])
@pytest.mark.parametrize("ending", ["copied", "failed"])
async def test_switch_taken_over_midway_neither_binds_nor_lifts_the_newer_fence(
    client, db_session, db_engine, monkeypatch, tmp_path, by, ending
):
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, target_id, working_dir = old.id, target.id, bot.working_dir
    # 有一个会话，节点上没有它的记录：搬会话是绑定之前的最后一步，之后不再写进度。
    await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key="u1",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    taken: list[uuid.UUID | None] = []

    async def handler(relay, operation, payload, send):
        if operation == ("session-export" if ending == "copied" else "workspace-finish"):
            taken.append(await _take_over(db_engine, bot.id, target_id, by))
            if ending == "failed":
                raise AgentError("Agent 未完成操作", code="operation_failed", detail="磁盘已满")
        return await send()

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 409, response.text
    assert "迁移状态已更新" in response.json()["message"]
    assert len(taken) == 1
    await _assert_left_to(db_session, bot, by, taken[0], target_id)
    assert (bot.relay_server_id, bot.working_dir) == (old_id, working_dir)


async def test_assistant_switch_taken_over_midway_is_not_bound(
    client, db_session, db_engine, monkeypatch, tmp_path
):
    """助理换机走的是另一条路（只建空目录），同样不能盖过后来的那一次。"""
    bot, old, target, _, _ = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    old_id, target_id, working_dir = old.id, target.id, bot.working_dir
    taken: list[uuid.UUID | None] = []

    async def handler(relay, operation, payload, send):
        result = await send()
        if operation == "workspace-init":
            taken.append(await _take_over(db_engine, bot.id, target_id, "another-switch"))
        return result

    _wrap(monkeypatch, handler)
    response = await _switch(client, bot, target)
    assert response.status_code == 409, response.text
    await _assert_left_to(db_session, bot, "another-switch", taken[0], target_id)
    assert (bot.relay_server_id, bot.working_dir) == (old_id, working_dir)


# ---- 从没绑过运行时的员工 --------------------------------------------------


async def _unbound(client, db_session, tmp_path, monkeypatch):
    bot, _, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    bot.relay_server_id = None
    await db_session.commit()
    await db_session.refresh(bot)
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))
    return bot, target, agents


async def test_first_runtime_gets_a_ready_to_use_directory(
    client, db_session, monkeypatch, tmp_path
):
    bot, target, agents = await _unbound(client, db_session, tmp_path, monkeypatch)
    response = await _switch(client, bot, target)
    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    folder = tmp_path / "destination" / bot.bot_key
    assert (bot.relay_server_id, bot.working_dir) == (target.id, str(folder))
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    # 目录登记在他名下，工作说明写好了：第一条消息就能干活。
    info = agents[target.id].dispatch(
        {"type": "workspace-info", "working_dir": str(folder), "bot_id": str(bot.id)}
    )
    assert info["owned"] is True
    assert (folder / "AGENTS.md").read_text().startswith(f"# {bot.name}\n")


@pytest.mark.parametrize("whose", ["unknown", "own"])
async def test_first_runtime_refuses_a_directory_that_already_has_files(
    client, db_session, monkeypatch, tmp_path, whose
):
    """默认方式不接管已有内容的目录，哪怕是他自己以前的：要用得明确选「使用已有目录」。"""
    bot, target, agents = await _unbound(client, db_session, tmp_path, monkeypatch)
    folder = tmp_path / "destination" / bot.bot_key
    folder.mkdir()
    (folder / "legacy.txt").write_text("别处留下的文件")
    where = {"working_dir": str(folder), "bot_id": str(bot.id)}
    if whose == "own":
        agents[target.id].dispatch({"type": "workspace-init", **where})
    before = {path.name for path in folder.iterdir()}
    response = await _switch(client, bot, target)
    assert response.status_code == 409, response.text
    assert "目标目录已有内容" in response.json()["message"]
    assert {path.name for path in folder.iterdir()} == before
    assert (folder / "legacy.txt").read_text() == "别处留下的文件"
    await db_session.refresh(bot)
    assert bot.relay_server_id is None and bot.workspace_state == "ready"


# ---- 局域网直连 ----------------------------------------------------------


class _Clock:
    """换机模块看到的 asyncio：钟是假的，只有它自己等待时才往前走，也不真的睡；其余原样。"""

    def __init__(self) -> None:
        self.now = asyncio.get_running_loop().time()
        self.polls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def get_running_loop(self) -> "_Clock":
        return self

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.polls += 1
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture
async def direct(client, db_session, monkeypatch, tmp_path):
    """两台在同一网络区的节点，员工目录里有一个文件；进度按真实的 1 秒一次轮询，但不真的等。"""
    bot, old, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    nodes = _direct(monkeypatch, tmp_path, agents, ["office", "office"])
    (tmp_path / "source" / bot.bot_key / "report.txt").write_text("数据")
    monkeypatch.setattr(workspace_transfer, "DIRECT_POLL_SECONDS", 1.0)
    clock = _Clock()
    monkeypatch.setattr(workspace_transfer, "asyncio", clock)
    yield bot, old, target, clock
    for node in nodes:
        node.close()


async def _relayed(db_session, tmp_path, bot, target, steps) -> None:
    """改走平台中转并且换成了：文件按块读走、写到目标，内容没错。"""
    fetch = steps.index(("workspace-unpack", "fetch"))
    assert ("workspace-pack", "read") in steps[fetch:]
    assert ("workspace-unpack", "write") in steps[fetch:]
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert (tmp_path / "destination" / bot.bot_key / "report.txt").read_text() == "数据"


async def test_direct_transfer_that_stops_moving_is_given_up_after_two_minutes(
    client, db_session, monkeypatch, tmp_path, direct
):
    bot, old, target, clock = direct
    old_id, working_dir = old.id, bot.working_dir

    async def handler(relay, operation, payload, send):
        if payload.get("action") == "fetch":
            return {"success": True}
        if payload.get("action") == "fetch-status":
            assert clock.polls < 200, "两分钟没有新字节还在等"
            return {"success": True, "received": 4096}
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 502, response.text
    assert "卡住超过 2 分钟" in response.json()["message"]
    # 不早不晚：满两分钟才算卡住。
    assert 120 <= clock.polls <= 125
    # 目标节点的后台可能还在写同一个文件，不能接着按块中转。
    assert ("workspace-pack", "read") not in steps
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert "卡住超过 2 分钟" in bot.workspace_error


async def test_slow_direct_transfer_that_keeps_moving_is_not_given_up(
    client, db_session, monkeypatch, tmp_path, direct
):
    """每次都隔一分多钟才有新字节，一共五分钟：慢，但没有卡住。"""
    bot, _, target, clock = direct

    async def handler(relay, operation, payload, send):
        if payload.get("action") == "fetch-status":
            if clock.polls <= 300:
                return {"success": True, "received": clock.polls // 100 * 1024}
            for _ in range(500):
                state = await send()
                if state.get("done") or state.get("error"):
                    break
                await asyncio.sleep(0.01)
            return state
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert clock.polls > 300 and ("workspace-pack", "read") not in steps
    await db_session.refresh(bot)
    assert bot.relay_server_id == target.id
    assert (tmp_path / "destination" / bot.bot_key / "report.txt").read_text() == "数据"


async def test_target_that_cannot_start_the_direct_pull_uses_the_relay(
    client, db_session, monkeypatch, tmp_path, direct
):
    bot, _, target, _ = direct

    async def handler(relay, operation, payload, send):
        if payload.get("action") == "fetch":
            raise AgentError("Agent 未完成操作", code="operation_failed", detail="已有拉取在进行")
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    # 两端都没重启过、一个字节也没拉到：再试也一样，只试这一次。
    assert steps.count(("workspace-unpack", "fetch")) == 1
    await _relayed(db_session, tmp_path, bot, target, steps)


@pytest.mark.parametrize("answer", ["error", "not-served"])
async def test_source_that_stops_serving_the_pack_uses_the_relay(
    client, db_session, monkeypatch, tmp_path, direct, answer
):
    """拉到一半断了，请源节点重新开放时它不行了：改走平台中转，不再让目标去拉。"""
    bot, _, target, _ = direct

    async def handler(relay, operation, payload, send):
        action = payload.get("action")
        if action == "fetch":
            return {"success": True}
        if action == "fetch-status":
            return {"success": True, "received": 10, "error": "连接被重置"}
        if action == "serve":
            if answer == "error":
                raise AgentError("Agent 未完成操作", code="operation_failed", detail="没有直连")
            return {"success": True, "known": True, "served": False}
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert steps.count(("workspace-unpack", "fetch")) == 1
    await _relayed(db_session, tmp_path, bot, target, steps)


@pytest.mark.parametrize("node", ["current", "old"])
async def test_broken_direct_pull_is_resumed_a_few_times_and_never_on_an_old_node(
    client, db_session, monkeypatch, tmp_path, direct, node
):
    """每次都多拉到一点又断：最多接着拉三次；不会接着拉的旧节点断一次就改走中转。"""
    bot, _, target, _ = direct
    received = iter(range(10, 1000, 10))

    async def handler(relay, operation, payload, send):
        action = payload.get("action")
        if operation == "ping" and node == "old":
            return {k: v for k, v in (await send()).items() if k != "workspace_resume"}
        if action == "fetch":
            return {"success": True}
        if action == "fetch-status":
            return {"success": True, "received": next(received), "error": "连接被重置"}
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    resumed = 3 if node == "current" else 0
    assert steps.count(("workspace-pack", "serve")) == resumed
    assert steps.count(("workspace-unpack", "fetch")) == resumed + 1
    await _relayed(db_session, tmp_path, bot, target, steps)


@pytest.mark.parametrize(
    ("restarted", "resumes"),
    [
        # 第二次一个字节也没多拉到：是网络不通，不再试。
        (False, [False, True]),
        # 同样没多拉到，但是因为目标节点重启过：接着试，直到次数用完。
        (True, [False, True, True, True]),
    ],
)
async def test_direct_pull_that_gains_nothing_is_only_resumed_after_a_restart(
    client, db_session, monkeypatch, tmp_path, direct, restarted, resumes
):
    bot, _, target, _ = direct
    asked: list[bool] = []

    async def handler(relay, operation, payload, send):
        action = payload.get("action")
        if action == "fetch":
            # 头一次从头拉，之后都从断点接着拉。
            asked.append(payload["resume"])
            return {"success": True}
        if action == "fetch-status":
            return {
                "success": True,
                "received": 10,
                "error": "连接被重置",
                "restarted": restarted,
            }
        return await send()

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    assert asked == resumes
    await _relayed(db_session, tmp_path, bot, target, steps)


# ---- 传输途中文件变了、包不对 ------------------------------------------------


@pytest.mark.parametrize("change", ["new-commit", "no-longer-a-repo"])
async def test_repo_that_moved_on_while_another_failed_to_clone_stops_the_switch(
    client, db_session, monkeypatch, tmp_path, change
):
    """一个仓库克隆不了要重新导出清单，这期间已克隆好的仓库里有一个又有了新提交，或不再是仓库：
    停下重来，不能让目标停在旧提交上还说换成了。"""
    import runtime_daemon.agent as agent_module

    bot, old, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir
    folder = tmp_path / "source" / bot.bot_key
    app = folder / "app"
    _git(tmp_path, "init", "-q", "-b", "main", str(app))
    (app / "app.py").write_text("print(1)\n")
    _git(app, "add", ".")
    _git(app, "commit", "-q", "-m", "init")
    _git(app, "update-ref", "refs/remotes/origin/main", "HEAD")
    for name in ("docs", "lib"):
        shutil.copytree(app, folder / name)
    _git(tmp_path, "clone", "-q", "--bare", str(app), str(tmp_path / "remote.git"))
    # 远端都指到本机：app、docs 的在，lib 的不在。
    home = tmp_path / "user-home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[url "file://{tmp_path}/"]\n\tinsteadOf = https://example.com/team/\n'
    )
    monkeypatch.setenv("HOME", str(home))
    original = agent_module.run_command
    monkeypatch.setattr(
        agent_module,
        "run_command",
        lambda command, *a, **kw: original(
            [c.replace("allow=never", "allow=always") for c in command], *a, **kw
        ),
    )
    for name, remote in (("app", "remote.git"), ("docs", "remote.git"), ("lib", "missing.git")):
        _git(folder / name, "remote", "add", "origin", f"https://example.com/team/{remote}")
    cloned: list[str] = []

    async def handler(relay, operation, payload, send):
        if operation == "workspace-export" and payload.get("expand"):
            assert payload["expand"] == ["lib"] and sorted(cloned) == ["app", "docs"]
            if change == "new-commit":
                (app / "app.py").write_text("print(2)\n")
                _git(app, "commit", "-q", "-a", "-m", "更新")
            else:
                shutil.rmtree(app / ".git")
        result = await send()
        if operation == "workspace-clone":
            cloned.append(payload["repo"]["path"])
        return result

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 409, response.text
    assert "源文件在复制时发生变化" in response.json()["message"]
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert not (tmp_path / "destination" / bot.bot_key).exists()


async def test_file_edited_while_an_old_node_sends_it_stops_the_switch(
    client, db_session, monkeypatch, tmp_path
):
    """旧节点逐个文件按块读：读到一半文件被改了，不能拼出一个半新半旧的。"""
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir
    monkeypatch.setattr(workspace_transfer, "MAX_CHUNK", 1024)
    hot = tmp_path / "source" / bot.bot_key / "hot.log"
    hot.write_bytes(b"a" * 4096)

    async def handler(relay, operation, payload, send):
        result = await send()
        if operation == "ping":
            return {k: v for k, v in result.items() if k != "workspace_pack"}
        if operation == "workspace-read" and payload["path"] == "hot.log" and not payload["offset"]:
            hot.write_bytes(b"b" * 4096)
        return result

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 409, response.text
    assert "源文件在复制时发生变化" in response.json()["message"]
    assert ("workspace-finish", None) not in steps
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert not (tmp_path / "destination" / bot.bot_key).exists()


@pytest.mark.parametrize("fault", ["empty-pack", "no-hash", "short-chunk", "garbled-chunk"])
async def test_damaged_transfer_says_so_and_keeps_the_binding(
    client, db_session, monkeypatch, tmp_path, fault
):
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir
    (tmp_path / "source" / bot.bot_key / "data.bin").write_bytes(os.urandom(4096))

    async def handler(relay, operation, payload, send):
        result = await send()
        action = payload.get("action")
        if operation == "ping" and fault == "garbled-chunk":
            return {k: v for k, v in result.items() if k != "workspace_pack"}
        if operation == "workspace-pack" and action == "create":
            broken = {"empty-pack": {"size": 0}, "no-hash": {"hash": None}}
            return {**result, **broken.get(fault, {})}
        if (operation, action) == ("workspace-pack", "read") and fault == "short-chunk":
            raw = base64.b64decode(result["data"])
            return {**result, "data": base64.b64encode(raw[:-1]).decode()}
        if operation == "workspace-read" and payload["path"] == "data.bin":
            # 长度与申报的哈希都对，内容在路上变了。
            return {**result, "data": base64.b64encode(bytes(4096)).decode()}
        return result

    steps = _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 502, response.text
    reason = "源文件压缩包无效" if fault in {"empty-pack", "no-hash"} else "文件传输校验失败"
    assert response.json()["message"] == reason
    assert ("workspace-finish", None) not in steps
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert bot.workspace_error == reason
    assert not (tmp_path / "destination" / bot.bot_key).exists()


@pytest.mark.parametrize("settles", [True, False])
async def test_file_that_keeps_changing_while_packing_is_retried_then_named(
    client, db_session, monkeypatch, tmp_path, settles
):
    """源节点打包时说有个文件一直在变：从头再来，还不行才停下，并说清是哪个文件。"""
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir
    (tmp_path / "source" / bot.bot_key / "hot.log").write_text("写完了")
    packs: list[str] = []

    async def handler(relay, operation, payload, send):
        if (operation, payload.get("action")) == ("workspace-pack", "create"):
            packs.append(payload["transfer_id"])
            if len(packs) == 1 or not settles:
                return {"success": True, "unsettled": "hot.log"}
        return await send()

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    if settles:
        assert response.status_code == 200, response.text
        assert len(set(packs)) == 2
        await db_session.refresh(bot)
        assert bot.relay_server_id == target.id
        moved = tmp_path / "destination" / bot.bot_key / "hot.log"
        assert moved.read_text() == "写完了"
        return
    assert response.status_code == 502, response.text
    assert "源文件在复制时发生变化，请重试：hot.log" in response.json()["message"]
    assert len(set(packs)) == 3
    await _still_working_on(db_session, bot, old_id, working_dir)


# ---- 会话 --------------------------------------------------------------


async def test_session_that_changes_while_copied_does_not_hold_back_the_others(
    client, db_session, monkeypatch, tmp_path
):
    """一个会话的记录在搬的时候又写了：只有它换新会话、首轮补上最近的对话，别的原样续用。"""
    bot, old, target, agents, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    source = agents[old.id]
    ids = {
        await _mirrored_claude_session(db_session, bot, source, key, mirror=False)
        for key in ("u1", "u2")
    }
    project = source.claude_project_dir(bot.working_dir)
    # 一个一个搬，让出错的那个排在前面：后面的不能因为它就不搬了。
    monkeypatch.setattr(workspace_transfer, "SESSION_COPY_CONCURRENCY", 1)
    changed: list[str] = []

    async def handler(relay, operation, payload, send):
        if operation == "session-read" and not changed:
            changed.append(payload["path"].removesuffix(".jsonl"))
            with (project / payload["path"]).open("a") as file:
                file.write('{"type":"assistant"}\n')
        return await send()

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 200, response.text
    (bad,) = changed
    (good,) = ids - {bad}
    await db_session.refresh(bot)
    rows = {}
    for row in await sessions.list_for_bot(db_session, bot.id):
        await db_session.refresh(row)
        rows[str(row.inherited_from)] = str(row.relay_session_id)
    # 每个会话都记着原来那条，首轮据此补上最近的对话；好的那个原样续用，坏的那个换了新的。
    assert set(rows) == ids
    assert rows[good] == good and rows[bad] not in ids
    moved = agents[target.id].claude_project_dir(bot.working_dir)
    assert (moved / f"{good}.jsonl").exists() and not (moved / f"{bad}.jsonl").exists()


# ---- 失败的说法 ----------------------------------------------------------


async def test_switch_that_runs_out_of_time_says_what_to_clean_up(
    client, db_session, monkeypatch, tmp_path
):
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir
    limits: list[tuple[float, asyncio.Timeout]] = []

    class Clock(_Clock):
        def timeout(self, delay: float) -> asyncio.Timeout:
            limits.append((delay, asyncio.timeout(delay)))
            return limits[-1][1]

    monkeypatch.setattr(workspace_transfer, "asyncio", Clock())

    async def handler(relay, operation, payload, send):
        if operation == "workspace-export":
            # 源节点一直没答话：把总时限拨到现在。
            limits[0][1].reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()
        return await send()

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert limits[0][0] == 25 * 60
    assert response.status_code == 502, response.text
    message = response.json()["message"]
    assert "超过 25 分钟" in message and "清理大文件" in message
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert bot.workspace_error == message


@pytest.mark.parametrize(
    "code", ["node_offline", "connection_lost", "control_lost", "execution_failed"]
)
async def test_node_that_drops_out_midway_asks_to_check_both_ends(
    client, db_session, monkeypatch, tmp_path, code
):
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    old_id, working_dir = old.id, bot.working_dir

    async def handler(relay, operation, payload, send):
        if operation == "workspace-export":
            raise AgentError("Agent 连接失败（ConnectError 192.0.2.10）", code=code)
        return await send()

    _wrap(monkeypatch, handler)
    response = await _copy_switch(client, db_session, bot, target)
    assert response.status_code == 502, response.text
    message = response.json()["message"]
    assert "运行时连接中断" in message and "确认两端运行时在线" in message
    # 原始报错只进日志，不给人看。
    assert "ConnectError" not in message and "192.0.2.10" not in message
    await _still_working_on(db_session, bot, old_id, working_dir)
    assert bot.workspace_error == message
