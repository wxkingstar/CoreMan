"""会话状态镜像在平台一侧：什么时候向节点要镜像，以及记下节点确认过的会话。"""

import uuid
from types import SimpleNamespace

import pytest
import structlog.testing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import session_states
from coreman.core.db.models import ChatSession, RelayServer, RuntimeNode, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import state_mirror
from coreman.core.settings_store import SettingsStore
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.worker_helpers import build_ctx, seed_bot


async def turn_on(session: AsyncSession) -> None:
    session.add(Setting(key=state_mirror.SETTING_KEY, value="on"))
    await session.commit()


async def declare(
    session: AsyncSession,
    relay: RelayServer,
    backend: str = "claude",
    capability: str = state_mirror.RUNTIME_CAPABILITY,
) -> None:
    """员工所在节点声明能镜像会话状态。"""
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        **node.capabilities,
        backend: {**node.capabilities[backend], capability: True},
    }
    await session.commit()


async def test_setting_is_off_by_default_and_nothing_is_asked_of_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await declare(db_session, relay)
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "你好"), fake)

    assert "state_mirror" not in fake.requests[0]
    assert await state_mirror.enabled(db_session) is False


async def test_node_is_asked_only_when_the_setting_is_on_and_it_declares_the_capability(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    fake = FakeRelay("normal")
    # 节点还没升级：不向它要。
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    assert "state_mirror" not in fake.requests[0]

    await declare(db_session, relay)
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake)

    # 带上会话有效期，节点按它清理闲置的镜像。
    assert fake.requests[1]["state_mirror"] == {"ttl_hours": 72}
    assert await state_mirror.enabled(db_session) is True


async def test_session_ttl_setting_travels_with_the_request(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    await declare(db_session, relay)
    db_session.add(Setting(key="session_ttl_hours", value=24))
    await db_session.commit()
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "你好"), fake)

    assert fake.requests[0]["state_mirror"] == {"ttl_hours": 24}


async def test_personal_assistants_are_never_mirrored(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    await declare(db_session, relay)
    store = SettingsStore(make_session_factory(db_engine))
    assistant = SimpleNamespace(kind="assistant")
    employee = SimpleNamespace(kind="bot")

    sid = uuid.uuid4()

    async def field(bot: SimpleNamespace, backend: str) -> dict[str, object] | None:
        return await state_mirror.request_field(db_session, store, bot, relay, backend, sid)  # type: ignore[arg-type]

    assert await field(employee, "claude") == {"ttl_hours": 72}
    assert await field(assistant, "claude") is None
    # 这个节点上别的后端没声明能力：也不要。
    assert await field(employee, "codex") is None


async def test_state_goes_to_object_storage_when_it_is_configured_and_the_node_can(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    await declare(db_session, relay)
    fake = FakeRelay("normal")

    async def turn(text: str) -> None:
        task = await chat_task(db_session, bot, text)
        ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: fake.client())
        ctx.session_store_ready = True
        await ChatTaskHandler().run(ctx)
        await ctx.chat_logs.drain(5)

    # 节点还没升级：照旧镜像在工作目录里。
    await turn("第一问")
    assert "store" not in fake.requests[0]["state_mirror"]

    await declare(db_session, relay, capability=session_states.RUNTIME_CAPABILITY)
    await turn("第二问")
    await turn("第三问")

    second, third = (item["state_mirror"]["store"] for item in fake.requests[1:])
    assert second["turn"] == 1 and second["latest"] is True and second["generation"] == 0
    # 上一轮节点没有存上来：告诉它平台那份不是最新的。
    assert third == {**second, "turn": 2, "latest": False}


def test_platform_keeps_the_capability_from_heartbeats() -> None:
    from coreman.api.routers.runtime_protocol import Capability

    stored = Capability.model_validate({"state_mirror_v1": True}).model_dump()
    assert stored["state_mirror_v1"] is True
    assert Capability.model_validate({}).state_mirror_v1 is False


def test_sandboxed_requests_never_carry_the_field() -> None:
    from coreman.core.relay.client import ChatRequest

    base = {
        "model": "m",
        "system_prompt": "s",
        "user_content": "u",
        "working_dir": "/data/skills/demo-bot",
        "session_id": "s1",
        "backend": "claude",
    }
    assert "state_mirror" not in ChatRequest(**base).to_body()
    asked = ChatRequest(**base, state_mirror={"ttl_hours": 72}).to_body()
    assert asked["state_mirror"] == {"ttl_hours": 72}
    sandboxed = ChatRequest(
        **base, state_mirror={"ttl_hours": 72}, sandbox=True, transcript={"transfer": "t"}
    ).to_body()
    assert "state_mirror" not in sandboxed


def mirrored_scenario(monkeypatch: pytest.MonkeyPatch, *, acknowledged: bool) -> None:
    """节点在流的第一帧里说明这一轮会不会镜像（守护进程加的 x_runtime 帧）。"""
    runtime = {"seat_id": "default", **({"state_mirror": True} if acknowledged else {})}
    first = fake_relay._chunk(None, usage=None, extra={"x_runtime": runtime})
    monkeypatch.setitem(
        fake_relay.SCENARIOS, "observed", lambda: [first, *fake_relay.SCENARIOS["normal"]()]
    )


async def test_acknowledged_turn_marks_the_session_as_mirrored_and_a_later_plain_turn_clears_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    fake = FakeRelay("observed")

    async def row() -> ChatSession:
        found = await db_session.scalar(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id)
            .execution_options(populate_existing=True)
        )
        assert found is not None
        return found

    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    first = await row()
    assert first.mirrored_session_id == first.relay_session_id
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == {
        first.relay_session_id
    }
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "codex") == set()

    # 之后的一轮节点没有确认（开关关了、换到了没升级的节点）：不再算有镜像。
    mirrored_scenario(monkeypatch, acknowledged=False)
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake)
    assert (await row()).mirrored_session_id is None
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == set()


async def test_renewed_session_is_not_counted_as_mirrored(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.chat import sessions

    bot, _, _ = await seed_bot(db_session)
    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "第一问"), FakeRelay("observed"))
    # 换运行时带不走原生会话：会话键换了新的 relay 会话，旧会话的记号自然对不上。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()

    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == set()


async def test_a_failed_statement_while_recording_never_fails_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text

    from coreman.core.chat import sessions
    from coreman.core.db.models import ChatLog

    async def broken(session: AsyncSession, **kwargs: object) -> None:
        # 让数据库真的报错：保存点必须把外层事务保护住，这一轮的收尾照常提交。
        await session.execute(text("UPDATE chat_sessions SET no_such_column = 1"))

    monkeypatch.setattr(sessions, "note_state_mirror", broken)
    bot, _, _ = await seed_bot(db_session)
    mirrored_scenario(monkeypatch, acknowledged=True)
    task = await chat_task(db_session, bot, "第一问")
    with structlog.testing.capture_logs() as logs:
        await run(db_engine, task, FakeRelay("observed"))

    await db_session.refresh(task)
    assert task.status == "succeeded"
    assert any(item["event"] == "state_mirror_note_failed" for item in logs)
    logged = (await db_session.scalars(select(ChatLog).where(ChatLog.bot_id == bot.id))).all()
    assert [item.status for item in logged] == ["success"]
    row = await db_session.scalar(
        select(ChatSession)
        .where(ChatSession.bot_id == bot.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None and row.mirrored_session_id is None


async def test_a_turn_that_never_got_the_nodes_first_frame_keeps_the_mark(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)

    async def mirrored() -> set[object]:
        return await state_mirror.mirrored_sessions(db_session, bot.id, "claude")

    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "第一问"), FakeRelay("observed"))
    assert len(await mirrored()) == 1

    # 连不上节点：没收到首帧，不知道镜像还在不在，不改记号。
    await run(db_engine, await chat_task(db_session, bot, "第二问"), FakeRelay("connect_error"))
    assert len(await mirrored()) == 1

    # 收到首帧但没确认：才清掉。
    mirrored_scenario(monkeypatch, acknowledged=False)
    await run(db_engine, await chat_task(db_session, bot, "第三问"), FakeRelay("observed"))
    assert await mirrored() == set()


async def test_setting_off_never_records_anything(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.chat import sessions

    calls: list[object] = []

    async def spy(*args: object, **kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(sessions, "note_state_mirror", spy)
    bot, _, _ = await seed_bot(db_session)
    await run(db_engine, await chat_task(db_session, bot, "你好"), FakeRelay("normal"))
    assert calls == []
