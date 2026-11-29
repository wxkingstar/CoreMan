"""只改绑定的切换：什么时候可以只改绑定（条件），动手前对目录的现场确认，以及哪些会话的镜像
在改绑之前就由两头节点确认过。"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import workspace_transfer
from coreman.core.chat import sessions
from coreman.core.db.models import (
    Bot,
    ChatLog,
    ChatSession,
    RelayServer,
    RuntimeNode,
    Setting,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay import agent_client, node_links
from coreman.core.relay.agent_client import AgentError
from coreman.core.runtime_nodes import state_mirror
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

PROBE = ["ping", "ping", "workspace-probe", "workspace-probe", "workspace-probe"]
STATUS = "session-mirror-status"


class Nodes:
    """假的节点：记下收到的操作与参数。平台没登记的操作一律不接。

    - `found`：目录探测的回答；`fail` 给了就让探测报这个错。
    - `current`、`available`：节点对镜像的回答（None 表示问到的都算）；`status` 给了就原样当作
      镜像查询的回答（是异常就抛出）。
    - `files`：源节点上各会话的原生文件内容（逐个搬会话时导出的就是它们）。
    - `down`：这些实例连不上。
    """

    def __init__(
        self,
        *,
        found: bool = True,
        fail: Exception | None = None,
        current: set[uuid.UUID] | None = None,
        available: set[uuid.UUID] | None = None,
        status: Any = None,
        files: dict[uuid.UUID, bytes] | None = None,
        down: set[uuid.UUID] | None = None,
    ) -> None:
        self.found, self.fail = found, fail
        self.current, self.available, self.status = current, available, status
        self.files, self.down = files or {}, down or set()
        self.calls: list[str] = []
        self.asked: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.imported: list[tuple[uuid.UUID, str]] = []

    async def __call__(
        self, relay: RelayServer, cipher: object, operation: str, payload: dict | None = None
    ) -> dict[str, Any]:
        assert operation in agent_client.OPERATIONS, operation
        self.calls.append(operation)
        payload = payload or {}
        if relay.id in self.down:
            raise AgentError("Agent 连接失败（ConnectError）")
        if operation == "ping":
            return {"success": True, "workspace_probe": 1, "session_transfer": 1}
        if operation == STATUS:
            self.asked.append((relay.id, payload))
            if isinstance(self.status, Exception):
                raise self.status
            if self.status is not None:
                return {"success": True, **self.status}

            def pick(allowed: set[uuid.UUID] | None) -> list[str]:
                return [
                    s for s in payload["sessions"] if allowed is None or uuid.UUID(s) in allowed
                ]

            return {
                "success": True,
                "current": pick(self.current),
                "available": pick(self.available),
            }
        if operation == "session-export":
            listed = [
                {"session": str(sid), "area": "project", "path": f"{sid}.jsonl", "size": len(data)}
                for sid, data in self.files.items()
                if str(sid) in payload["sessions"]
            ]
            return {"success": True, "files": [{**item, "hash": "h"} for item in listed]}
        if operation == "session-read":
            data = self.files[uuid.UUID(payload["path"].removesuffix(".jsonl"))]
            return {"success": True, "data": base64.b64encode(data).decode(), "hash": "h"}
        if operation == "session-import":
            self.imported.append((relay.id, payload["path"]))
            return {"success": True}
        if self.fail is not None:
            raise self.fail
        return {"success": True, "found": self.found}


async def declare(session: AsyncSession, relay: RelayServer, backend: str = "claude") -> None:
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    declared = {"installed": True, "login": "ready", **(node.capabilities.get(backend) or {})}
    node.capabilities = {
        **node.capabilities,
        backend: {**declared, state_mirror.RUNTIME_CAPABILITY: True},
    }


async def scene(  # type: ignore[no-untyped-def]
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, provider: str = "claude", **agent
):
    """员工在 node-1 的 Claude 上；另一台节点上有一个 `provider` 的实例。开关开着，两头的节点都
    声明了能镜像会话状态。返回（员工，当前实例，目标实例，假节点）。"""
    bot, old, _ = await seed_bot(session)
    target = await add_node_relay(session, name="node-2", provider=provider)
    await declare(session, old)
    await declare(session, target, provider)
    session.add(Setting(key=state_mirror.SETTING_KEY, value="on"))
    await session.commit()
    nodes = Nodes(**agent)
    monkeypatch.setattr(workspace_transfer, "call_agent", nodes)
    return bot, old, target, nodes


async def ready(session: AsyncSession, bot: Bot, target: RelayServer | None, **kw: Any):  # type: ignore[no-untyped-def]
    from coreman.core.bots import rebind

    return await rebind.ready(
        session, bot=bot, target=target, requested=kw.get("requested"), cipher=None
    )


async def chat(
    session: AsyncSession, bot: Bot, key: str, *, backend: str = "claude", mirrored: bool = True
) -> uuid.UUID:
    """一个会话；`mirrored` 时平台记着它最近一轮由节点确认做了状态镜像。"""
    info = await sessions.get_or_create(
        session,
        bot_id=bot.id,
        session_key=key,
        backend=backend,
        ttl_hours=72,
        speaker_user_id=None,
    )
    if mirrored:
        await sessions.note_state_mirror(
            session,
            bot_id=bot.id,
            session_key=key,
            relay_session_id=info.relay_session_id,
            mirrored=True,
        )
    await session.commit()
    return info.relay_session_id


async def test_ready_when_the_other_node_sees_the_same_directory(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)

    found = await ready(db_session, bot, target)

    assert found == rebind.Ready(old.id, bot.working_dir, bot.working_dir)
    # 现场探测了一次，结论记了下来（排候选时据此分层）。没有会话可问，就不问节点镜像的事。
    assert nodes.calls == PROBE
    await db_session.commit()
    assert await node_links.shared_with(db_session, old.runtime_node_id) == {target.runtime_node_id}


async def test_recorded_link_is_never_trusted_the_directory_is_probed_every_time(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch, found=False)
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    await node_links.record(
        db_session, old.runtime_node_id, target.runtime_node_id, True, datetime.now(UTC)
    )
    await chat(db_session, bot, "u1")

    assert await ready(db_session, bot, target) is None

    # 记录里说是同一份，现场探测说不是：以探测为准，把记录改过来，也不再问镜像的事。
    assert nodes.calls == PROBE
    await db_session.commit()
    assert await node_links.shared_with(db_session, old.runtime_node_id) == set()


@pytest.mark.parametrize("problem", ["error", "old-node"])
async def test_probe_that_cannot_answer_means_no_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    bot, _, target, nodes = await scene(
        db_session, monkeypatch, fail=AgentError("Agent 未完成操作", code="operation_failed")
    )
    if problem == "old-node":

        async def legacy(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
            nodes.calls.append(operation)
            return {"success": True}

        monkeypatch.setattr(workspace_transfer, "call_agent", legacy)

    # 不抛错：调用方照原来的流程换，那边会自己再探测并报出原因。
    assert await ready(db_session, bot, target) is None
    assert nodes.calls == (["ping"] if problem == "old-node" else [*PROBE[:3]])


@pytest.mark.parametrize(
    "case", ["setting", "source", "target", "assistant", "busy", "unbound", "same", "none"]
)
async def test_no_rebind_and_no_node_call_when_a_condition_is_missing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)
    aim: RelayServer | None = target
    if case == "setting":
        row = await db_session.get(Setting, state_mirror.SETTING_KEY)
        assert row is not None
        row.value = "off"
    elif case in ("source", "target"):
        node = await db_session.get(
            RuntimeNode, (old if case == "source" else target).runtime_node_id
        )
        assert node is not None
        node.capabilities = {
            **node.capabilities,
            "claude": {"installed": True, "login": "ready"},
        }
    elif case == "assistant":
        # 个人助理的目录在沙箱里，不做状态镜像。
        monkeypatch.setattr(rebind, "is_assistant", lambda _bot: True)
    elif case == "busy":
        # 已经有工作目录操作在进行：交给原来的流程去拒绝或接手。
        bot.workspace_state = "migrating"
    elif case == "unbound":
        bot.relay_server_id = None
    elif case == "same":
        # 换到当前这台（只换模型）：不是换运行时。
        aim = old
    else:
        aim = None
    await db_session.flush()

    assert await ready(db_session, bot, aim) is None
    assert nodes.calls == []


@pytest.mark.parametrize("pair", ["claude-codex", "opencode", "antigravity"])
async def test_only_claude_to_claude_and_codex_to_codex_qualify(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, pair: str
) -> None:
    provider = "codex" if pair == "claude-codex" else pair
    bot, old, target, nodes = await scene(db_session, monkeypatch, provider=provider)
    if pair != "claude-codex":
        # 两头是同一种 AI，节点（不该、但假设）也都为它报了能力位：OpenCode 的镜像比不出是不是
        # 最新的，Antigravity 不镜像，平台都不认。
        bot.model = f"{provider}/demo-model"
        old.model_provider = provider
        await declare(db_session, old, provider)
    await db_session.commit()

    assert await ready(db_session, bot, target) is None
    assert nodes.calls == []


async def test_another_instance_on_the_same_node_is_not_a_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, _, nodes = await scene(db_session, monkeypatch)
    node = await db_session.get(RuntimeNode, old.runtime_node_id)
    assert node is not None
    # 同一台节点上同一种 AI 的两个实例用的是同一份原生会话：没有「接过来」可言，照原来的流程。
    twin = await add_node_relay(db_session, name="twin", node=node)
    await db_session.commit()

    assert await ready(db_session, bot, twin) is None
    assert nodes.calls == []


async def test_planned_path_computes_the_directory_without_taking_the_workspace_lock(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, _ = await scene(db_session, monkeypatch)
    node = await db_session.get(RuntimeNode, target.runtime_node_id)
    assert node is not None
    key = f"workspace:{node.id}"
    lock = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))")

    async def free() -> bool:
        async with make_session_factory(db_engine)() as other:
            return bool(await other.scalar(lock, {"key": key}))

    path = await workspace_transfer.planned_path(db_session, bot, target)
    assert path == bot.working_dir and await free()
    # 格式不对的目录照旧被拒。
    with pytest.raises(workspace_transfer.ApiError):
        await workspace_transfer.planned_path(db_session, bot, target, "relative/path")
    # target_path 照旧：同一个路径，并且占住目标节点的目录锁直到事务结束。
    assert await workspace_transfer.target_path(db_session, bot, target) == path
    assert not await free()


async def test_sessions_both_nodes_vouch_for_are_confirmed_before_the_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    kept = await chat(db_session, bot, "kept")
    await chat(db_session, bot, "plain", mirrored=False)
    working = await chat(db_session, bot, "working")
    waiting = await chat(db_session, bot, "waiting")
    await chat(db_session, bot, "other-backend", backend="codex")
    # working：这个会话此刻有任务在手上。waiting：原生记录还在更早的一个实例上，没接过来。
    db_session.add(
        Task(bot_id=bot.id, kind="chat", status="running", session_key="working", payload={})
    )
    await sessions.mark_rebound(
        db_session, bot.id, relay_sessions={waiting}, relay_id=uuid.uuid4(), directory="/data/x"
    )
    await db_session.commit()
    row = await db_session.get(ChatSession, (bot.id, "kept"), populate_existing=True)
    assert row is not None

    found = await ready(db_session, bot, target)

    # 只问了一个：平台记着做过镜像、此刻闲着、原生记录就在当前实例上的那个。两头各问一次，
    # 各自按自己那边的目录问。
    assert nodes.calls == [*PROBE, STATUS, STATUS]
    assert nodes.asked == [
        (old.id, {"working_dir": bot.working_dir, "bot_id": str(bot.id), "sessions": [str(kept)]}),
        (
            target.id,
            {"working_dir": bot.working_dir, "bot_id": str(bot.id), "sessions": [str(kept)]},
        ),
    ]
    assert found is not None and found.confirmed == {kept: row.last_active_at}
    assert working not in found.confirmed


@pytest.mark.parametrize("doubt", ["source", "target"])
async def test_a_session_is_confirmed_only_when_both_nodes_agree(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, doubt: str
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    one, two = await chat(db_session, bot, "u1"), await chat(db_session, bot, "u2")
    # 源节点说 u2 的镜像与它的原生文件不一致，或目标节点说 u2 的镜像它打不开。
    if doubt == "source":
        nodes.current = {one}
    else:
        nodes.available = {one}

    found = await ready(db_session, bot, target)

    assert found is not None and set(found.confirmed) == {one}
    # 目标节点只被问到源节点认可的那些。
    asked = [payload["sessions"] for _, payload in nodes.asked]
    assert asked[0] == sorted([str(one), str(two)])
    assert asked[1] == ([str(one)] if doubt == "source" else sorted([str(one), str(two)]))


async def test_only_the_most_recently_active_sessions_are_asked_when_there_are_too_many(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, _, target, nodes = await scene(db_session, monkeypatch)
    older, newer = await chat(db_session, bot, "u1"), await chat(db_session, bot, "u2")
    row = await db_session.get(ChatSession, (bot.id, "u1"), populate_existing=True)
    assert row is not None
    row.last_active_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    # 节点一次只答有限个会话：超出的不问，留到各自的第一轮再接。
    monkeypatch.setattr(rebind, "CONFIRM_MAX", 1)

    found = await ready(db_session, bot, target)

    assert found is not None and set(found.confirmed) == {newer}
    assert [payload["sessions"] for _, payload in nodes.asked] == [[str(newer)]] * 2
    assert older not in found.confirmed


async def test_nodes_are_not_asked_while_a_turn_is_running_on_the_old_instance(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    await chat(db_session, bot, "idle")
    # 别的会话有一轮正在原实例上跑：节点要等这个目录空闲才答，会占住它的操作锁，所以不问。
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform=bot.platform,
            chat_type="single",
            session_key="elsewhere",
            relay_session_id=uuid.uuid4(),
            relay_server_id=old.id,
            message_type="text",
            status="running",
            request_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    found = await ready(db_session, bot, target)

    # 照样可以只改绑定，只是一个会话都没有事先确认：留到各自的第一轮再接。
    assert found is not None and found.confirmed == {}
    assert nodes.calls == PROBE


@pytest.mark.parametrize("problem", ["error", "timeout", "malformed", "none-current"])
async def test_status_that_cannot_answer_leaves_every_session_unconfirmed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    answers: dict[str, Any] = {
        "error": AgentError("Agent 未完成操作", code="operation_failed"),
        "timeout": TimeoutError(),
        "malformed": {"current": "all of them", "available": None},
        "none-current": {"current": [], "available": []},
    }
    bot, _, target, nodes = await scene(db_session, monkeypatch, status=answers[problem])
    await chat(db_session, bot, "u1")

    found = await ready(db_session, bot, target)

    # 问不到不影响「能不能只改绑定」的结论，只是没有会话算确认过；源节点答不上就不再问目标。
    assert found is not None and found.confirmed == {}
    assert nodes.calls == [*PROBE, STATUS]


async def test_readiness_check_holds_no_lock_on_the_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    await chat(db_session, bot, "u1")
    locked: list[bool] = []

    async def watching(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        # 连节点的这段时间里，员工这一行必须没被锁住（别的轮次照常开）。
        async with make_session_factory(db_engine)() as other:
            try:
                await other.execute(
                    text("SELECT id FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot.id}
                )
                locked.append(False)
            except DBAPIError:
                locked.append(True)
        return await nodes(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", watching)
    assert await ready(db_session, bot, target) is not None
    assert locked == [False] * 7
