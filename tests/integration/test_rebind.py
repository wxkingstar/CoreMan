"""只改绑定的切换：什么时候可以只改绑定（条件），动手前对目录的现场确认，以及哪些会话的镜像
在改绑之前就由两头节点确认过。"""

from __future__ import annotations

import asyncio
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


@pytest.mark.parametrize("found", [True, False])
async def test_a_directory_chosen_by_hand_says_nothing_about_the_shared_disk(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """两台节点共不共用工作区，只有默认会用的那个目录看得出来；指定了别的，探到什么都不改记录。"""
    bot, old, target, nodes = await scene(db_session, monkeypatch, found=found)
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    await node_links.record(
        db_session, old.runtime_node_id, target.runtime_node_id, not found, datetime.now(UTC)
    )
    answer = await ready(db_session, bot, target, requested="/data/skills/another")
    assert (answer is not None) is found and nodes.calls == PROBE
    known = await node_links.shared_with(db_session, old.runtime_node_id)
    assert known == (set() if found else {target.runtime_node_id})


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


async def test_nodes_are_not_asked_while_a_turn_is_running_on_the_target_instance(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, _, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "idle")
    # 目标实例上已经有这位员工的一轮在跑（比如上一次改绑之后）：它的节点同样要等目录空闲。
    db_session.add(
        ChatLog(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform=bot.platform,
            chat_type="single",
            session_key="elsewhere",
            relay_session_id=uuid.uuid4(),
            relay_server_id=target.id,
            message_type="text",
            status="running",
            request_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    found = await ready(db_session, bot, target)

    assert found is not None and found.confirmed == {}
    assert nodes.calls == PROBE
    # 一个都没确认：改绑时都记下原生记录还在原实例上，留到各自的第一轮再接。
    await rebind.carry_sessions(db_session, bot, "claude", found)
    row = await db_session.get(ChatSession, (bot.id, "idle"), populate_existing=True)
    assert row is not None and row.relay_session_id == sid
    assert sessions.rebound_of(row) == sessions.Rebound(found.source_relay_id, found.source_dir)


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


async def test_readiness_check_holds_no_lock_on_the_node_link_while_asking_the_nodes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    assert old.runtime_node_id is not None and target.runtime_node_id is not None
    # 记录先建好：这样探测之后的写入会改这一行，行锁要等调用方提交才放。
    await node_links.record(
        db_session, old.runtime_node_id, target.runtime_node_id, False, datetime.now(UTC)
    )
    await chat(db_session, bot, "u1")
    locked: list[bool] = []

    async def watching(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == STATUS:
            async with make_session_factory(db_engine)() as other:
                try:
                    await other.execute(
                        text("SELECT node_a FROM runtime_node_links FOR UPDATE NOWAIT")
                    )
                    locked.append(False)
                except DBAPIError:
                    locked.append(True)
        return await nodes(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", watching)
    assert await ready(db_session, bot, target) is not None
    assert locked == [False, False]
    await db_session.commit()
    assert await node_links.shared_with(db_session, old.runtime_node_id) == {target.runtime_node_id}


@pytest.mark.parametrize("stage", ["probe", "confirm"])
async def test_nodes_that_never_answer_are_given_up_on(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    from coreman.core.bots import rebind

    bot, _, target, nodes = await scene(db_session, monkeypatch)
    await chat(db_session, bot, "u1")
    hanging = "workspace-probe" if stage == "probe" else STATUS

    async def silent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if operation == hanging:
            await asyncio.Event().wait()
        return await nodes(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", silent)
    monkeypatch.setattr(rebind, "PROBE_SECONDS" if stage == "probe" else "CONFIRM_SECONDS", 0.05)

    found = await ready(db_session, bot, target)

    if stage == "probe":
        assert found is None
    else:
        assert found is not None and found.confirmed == {}


@pytest.mark.parametrize("field", ["current", "available"])
async def test_answers_that_only_look_like_lists_confirm_nothing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    one = await chat(db_session, bot, "u1")
    # 字符串和字典都能对会话号做 `in` 判断并且判得「在」：没有列表这一层检查就会被当成认可。
    for odd in (str(one), {str(one): True}):
        nodes.status = None
        nodes.current = {one} if field == "available" else None
        original = nodes.__call__

        async def answer(relay, cipher, operation, payload=None, odd=odd, original=original):  # type: ignore[no-untyped-def]
            reply = await original(relay, cipher, operation, payload)
            if operation == STATUS:
                reply[field] = odd
            return reply

        monkeypatch.setattr(workspace_transfer, "call_agent", answer)
        found = await ready(db_session, bot, target)
        assert found is not None and found.confirmed == {}


async def test_target_without_a_node_is_not_a_rebind(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    target.runtime_node_id = None
    await db_session.commit()

    assert await ready(db_session, bot, target) is None
    assert nodes.calls == []


# ---- 改绑之后：会话在新实例上的第一轮开轮前，把它的原生记录接过来 ----

COPY = ["ping", "ping", "session-export", "session-read", "session-import"]


async def rebound(
    session: AsyncSession, bot: Bot, old: RelayServer, target: RelayServer, *sids: uuid.UUID
) -> sessions.Rebound:
    """员工已被只改绑定到 `target`；这些会话的原生记录还在 `old` 上。"""
    origin = sessions.Rebound(old.id, bot.working_dir)
    bot.relay_server_id = target.id
    await sessions.mark_rebound(
        session, bot.id, relay_sessions=set(sids), relay_id=old.id, directory=bot.working_dir
    )
    await session.commit()
    return origin


async def catch_up(
    engine: AsyncEngine, bot: Bot, target: RelayServer, sid: uuid.UUID, origin: sessions.Rebound
) -> bool:
    from coreman.core.bots import rebind

    return await rebind.catch_up(
        make_session_factory(engine),
        None,
        bot_id=bot.id,
        relay_session_id=sid,
        origin=origin,
        target_relay_id=target.id,
    )


async def test_catch_up_copies_nothing_when_both_nodes_vouch_for_the_mirror(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1")
    origin = await rebound(db_session, bot, old, target, sid)

    assert await catch_up(db_engine, bot, target, sid, origin) is True

    # 源节点按它那边的目录问，目标节点按员工现在的目录问；没有搬任何文件。
    assert nodes.calls == [STATUS, STATUS] and nodes.imported == []
    assert [relay_id for relay_id, _ in nodes.asked] == [old.id, target.id]
    assert all(payload["sessions"] == [str(sid)] for _, payload in nodes.asked)


@pytest.mark.parametrize(
    "why",
    [
        "unacknowledged",
        "not-current",
        "not-available",
        "running",
        "running-on-target",
        "setting-off",
        "no-answer",
    ],
)
async def test_catch_up_copies_the_session_the_old_way_when_the_mirror_is_not_vouched_for(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1", mirrored=why != "unacknowledged")
    nodes.files = {sid: b'{"type":"user"}\n'}
    asked = [STATUS, STATUS]
    if why == "not-current":
        nodes.current, asked = set(), [STATUS]
    elif why == "not-available":
        nodes.available = set()
    elif why == "no-answer":
        # 镜像问不到（比如节点回了错）：不凭镜像，照原来的方式搬。
        nodes.status, asked = AgentError("Agent 未完成操作", code="operation_failed"), [STATUS]
    elif why in ("running", "running-on-target"):
        # 原实例（或改绑之后新轮次都落在的目标实例）上还有这位员工别的轮次在跑：节点要等目录
        # 空闲才答镜像的事，不问，直接搬。
        db_session.add(
            ChatLog(
                bot_id=bot.id,
                bot_key=bot.bot_key,
                platform=bot.platform,
                chat_type="single",
                session_key="elsewhere",
                relay_session_id=uuid.uuid4(),
                relay_server_id=old.id if why == "running" else target.id,
                message_type="text",
                status="running",
                request_at=datetime.now(UTC),
            )
        )
    elif why == "setting-off":
        # 改绑之后开关被关掉：照样接过来，只是不再凭镜像省掉搬文件。
        row = await db_session.get(Setting, state_mirror.SETTING_KEY)
        assert row is not None
        row.value = "off"
    if why in ("unacknowledged", "running", "running-on-target", "setting-off"):
        asked = []
    origin = await rebound(db_session, bot, old, target, sid)

    assert await catch_up(db_engine, bot, target, sid, origin) is True

    assert nodes.calls == [*asked, *COPY]
    assert nodes.imported == [(target.id, f"{sid}.jsonl")]


@pytest.mark.parametrize(
    "why", ["no-files", "unreachable", "timeout", "instance-gone", "other-ai", "moved-on"]
)
async def test_catch_up_reports_failure_and_never_raises(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1", mirrored=False)
    nodes.files = {sid: b'{"type":"user"}\n'}
    origin = await rebound(db_session, bot, old, target, sid)
    calls: list[str] = COPY[:3]
    if why == "no-files":
        # 原实例上没有这个会话的文件（早被清理了）。
        nodes.files = {}
    elif why == "unreachable":
        nodes.down, calls = {old.id}, ["ping"]
    elif why == "timeout":

        async def slow(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
            if operation == "session-export":
                nodes.calls.append(operation)
                raise TimeoutError
            return await nodes(relay, cipher, operation, payload)

        monkeypatch.setattr(workspace_transfer, "call_agent", slow)
    elif why == "instance-gone":
        origin, calls = sessions.Rebound(uuid.uuid4(), bot.working_dir), []
    elif why == "other-ai":
        codex = await add_node_relay(db_session, name="node-3", provider="codex")
        await db_session.commit()
        origin, calls = sessions.Rebound(codex.id, bot.working_dir), []
    else:
        # 接手之前员工又被换走了：不替一个已经不是目标的实例搬东西。
        bot.relay_server_id = old.id
        await db_session.commit()
        calls = []

    assert await catch_up(db_engine, bot, target, sid, origin) is False

    assert nodes.calls == calls and nodes.imported == []


async def test_catch_up_gives_up_when_the_nodes_never_answer(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1")
    origin = await rebound(db_session, bot, old, target, sid)
    monkeypatch.setattr(rebind, "CATCH_UP_SECONDS", 0.05)

    async def silent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        nodes.calls.append(operation)
        await asyncio.Event().wait()

    monkeypatch.setattr(workspace_transfer, "call_agent", silent)

    # 整个接手有一个总时限：节点一直不回也不会挂住，算没接到（由调用方退回文字续接）。
    assert await asyncio.wait_for(catch_up(db_engine, bot, target, sid, origin), 5) is False
    assert nodes.calls == [STATUS]


async def test_catch_up_hands_its_time_limit_to_the_copy(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, _ = await scene(db_session, monkeypatch)
    sid = await chat(db_session, bot, "u1", mirrored=False)
    origin = await rebound(db_session, bot, old, target, sid)
    budgets: list[object] = []

    async def spy(*_args: object, **kwargs: object) -> set[uuid.UUID]:
        budgets.append((kwargs.get("only"), kwargs.get("budget")))
        return {sid}

    monkeypatch.setattr(workspace_transfer, "copy_sessions", spy)

    assert await catch_up(db_engine, bot, target, sid, origin) is True
    assert budgets == [({sid}, rebind.CATCH_UP_SECONDS)]


async def fetch(session: AsyncSession, bot: Bot, target: RelayServer, pending, **kw):  # type: ignore[no-untyped-def]
    return await workspace_transfer.fetch_rebound(
        session,
        bot,
        target,
        bot.working_dir,
        None,
        pending=pending,
        budget=kw.get("budget", 300.0),
    )


async def test_pending_session_on_the_target_is_kept_in_place_only_in_the_same_directory(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, target, nodes = await scene(db_session, monkeypatch)
    sid = uuid.uuid4()
    nodes.files = {sid: b'{"type":"user"}\n'}

    # 记号指向目标、目录也相同：原生记录就在那里，不用搬。
    here = {sid: ("u1", sessions.Rebound(target.id, bot.working_dir))}
    assert await fetch(db_session, bot, target, here) == {sid: "u1"}
    assert nodes.calls == []

    # 目标上的目录换了路径：节点按目录存原生会话，同一台节点上照样导出、读、导入一遍。
    moved = {sid: ("u1", sessions.Rebound(target.id, "/data/elsewhere"))}
    assert await fetch(db_session, bot, target, moved) == {sid: "u1"}
    assert nodes.calls == COPY and nodes.imported == [(target.id, f"{sid}.jsonl")]


async def test_one_unresponsive_holder_does_not_hold_up_the_others(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind

    bot, old, target, nodes = await scene(db_session, monkeypatch)
    other = await add_node_relay(db_session, name="node-3")
    await db_session.commit()
    stuck, fine = uuid.uuid4(), uuid.uuid4()
    nodes.files = {stuck: b"a\n", fine: b"b\n"}
    # 正常回答的那一台也要在这个上限之内搬完：留够余量，慢机器上也不会误判。
    monkeypatch.setattr(rebind, "CATCH_UP_SECONDS", 0.5)

    async def hanging(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        if relay.id == old.id:
            await asyncio.Event().wait()
        return await nodes(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", hanging)
    pending = {
        stuck: ("u1", sessions.Rebound(old.id, bot.working_dir)),
        fine: ("u2", sessions.Rebound(other.id, bot.working_dir)),
    }

    # 一个实例最多等 CATCH_UP_SECONDS：不等它，另一个照常取到。
    found = await asyncio.wait_for(fetch(db_session, bot, target, pending), 5)
    assert found == {fine: "u2"}
