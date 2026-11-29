"""会话状态镜像在平台一侧：什么时候向节点要镜像，以及记下节点确认过的会话。"""

from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import state_mirror
from coreman.core.settings_store import SettingsStore
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.worker_helpers import seed_bot


async def turn_on(session: AsyncSession) -> None:
    session.add(Setting(key=state_mirror.SETTING_KEY, value="on"))
    await session.commit()


async def declare(session: AsyncSession, relay: RelayServer, backend: str = "claude") -> None:
    """员工所在节点声明能镜像会话状态。"""
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        **node.capabilities,
        backend: {**node.capabilities[backend], state_mirror.RUNTIME_CAPABILITY: True},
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

    assert await state_mirror.request_field(db_session, store, employee, relay, "claude") == {  # type: ignore[arg-type]
        "ttl_hours": 72
    }
    assert await state_mirror.request_field(db_session, store, assistant, relay, "claude") is None  # type: ignore[arg-type]
    # 这个节点上别的后端没声明能力：也不要。
    assert await state_mirror.request_field(db_session, store, employee, relay, "codex") is None  # type: ignore[arg-type]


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
