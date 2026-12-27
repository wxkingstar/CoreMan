"""换运行时的每一步放开过员工那一行：重新锁上时别人正在改它，就等改完再按最新的情况决定。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import workspace_transfer
from coreman.core.bots.switch_relay import VERSION_CONFLICT, SwitchError
from coreman.core.db.models import AssistantRetiredDir, Bot
from coreman.core.db.session import make_session_factory
from coreman.core.knowledge import memory_transfer
from coreman.core.relay.agent_client import AgentError
from tests.api.test_workspace_migration import (
    _assistant_agents,
    _background_switch,
    _delta_agents,
    _real_agents,
    _switch,
)
from tests.integration.queued_behind import commit_once_blocked

OTHER_MODEL = "claude-opus-5-6"
INTERRUPTED = "切换中断，请重试"


async def _grab(ahead: AsyncSession, bot: Bot, **changes: Any) -> None:
    """别人锁住这位员工、改了还没提交。"""
    row = await ahead.get(Bot, bot.id, with_for_update=True)
    assert row is not None
    for name, value in changes.items():
        setattr(row, name, value)
    await ahead.flush()


async def _stored(db_engine: AsyncEngine, bot_id: uuid.UUID) -> Bot:
    async with make_session_factory(db_engine)() as session:
        row = await session.get(Bot, bot_id)
        assert row is not None
        return row


def _after(
    monkeypatch: pytest.MonkeyPatch,
    step: Callable[[str, dict[str, Any]], bool],
    then: Callable[[], Awaitable[None]],
) -> asyncio.Event:
    """节点做完 `step` 那一次操作时跑一遍 `then`，跑完置位返回的事件。"""
    real, reached = workspace_transfer.call_agent, asyncio.Event()

    async def call(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        result = await real(relay, cipher, operation, payload)
        if not reached.is_set() and step(operation, payload or {}):
            await then()
            reached.set()
        return result

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    return reached


async def test_a_switch_gives_way_to_a_change_being_saved(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, tmp_path
) -> None:
    """有人正在保存这位员工的设置：等他存完，告诉发起切换的人刷新后重试。"""
    bot, old, target, _, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    bot_id, home = bot.id, old.id
    seen.clear()
    async with make_session_factory(db_engine)() as ahead:
        await _grab(ahead, bot, model=OTHER_MODEL)
        with pytest.raises(SwitchError) as refused:
            await commit_once_blocked(db_engine, ahead, _background_switch(db_session, bot, target))
    assert (refused.value.status, refused.value.code) == (409, VERSION_CONFLICT)
    bot = await _stored(db_engine, bot_id)
    assert (bot.relay_server_id, bot.model) == (home, OTHER_MODEL)
    assert bot.workspace_state == "ready"
    # 没有动过两端的文件。
    assert not (tmp_path / "destination" / bot.bot_key).exists()


async def test_presync_gives_way_to_a_change_being_saved(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, tmp_path
) -> None:
    """预同步时员工照常能改：做完要接着换时有人正在存，等到之后发现变了就作罢。"""
    bot, old, target, _, _ = await _delta_agents(db_session, tmp_path, monkeypatch)
    bot_id, home = bot.id, old.id
    async with make_session_factory(db_engine)() as ahead:
        reached = _after(
            monkeypatch,
            lambda op, p: op == "workspace-delta" and p.get("action") == "apply",
            lambda: _grab(ahead, bot, model=OTHER_MODEL),
        )
        with pytest.raises(SwitchError, match="迁移状态已变化") as refused:
            await commit_once_blocked(
                db_engine,
                ahead,
                _background_switch(db_session, bot, target, presync=True),
                ready=reached,
            )
    assert refused.value.status == 409
    bot = await _stored(db_engine, bot_id)
    assert (bot.relay_server_id, bot.model) == (home, OTHER_MODEL)
    assert (bot.workspace_state, bot.workspace_phase) == ("ready", None)
    assert bot.workspace_deadline is None


async def test_an_assistant_being_stopped_is_not_moved(
    client, db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, tmp_path
) -> None:
    """新目录刚建好，停用正在提交：等到之后作罢，新目录登记待删。"""
    bot, old, target, _, _ = await _assistant_agents(client, db_session, tmp_path, monkeypatch)
    async with make_session_factory(db_engine)() as ahead:
        reached = _after(
            monkeypatch,
            lambda op, _: op == "workspace-init",
            lambda: _grab(ahead, bot, assistant_state="deprovisioning"),
        )
        response = await commit_once_blocked(
            db_engine, ahead, _switch(client, bot, target), ready=reached
        )
    assert response.status_code == 409, response.text
    assert response.json()["message"] == workspace_transfer.ASSISTANT_NOT_ACTIVE_MESSAGE
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.assistant_state) == (old.id, "deprovisioning")
    assert bot.workspace_state == "ready" and bot.workspace_operation_id is None
    retired = await db_session.execute(
        select(AssistantRetiredDir.relay_server_id, AssistantRetiredDir.working_dir)
    )
    assert [tuple(row) for row in retired] == [
        (target.id, str(tmp_path / "destination" / bot.bot_key))
    ]


@pytest.mark.parametrize("at", ["finishing", "failing"])
async def test_a_switch_taken_over_while_running_does_not_write_its_result(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, tmp_path, at: str
) -> None:
    """看护以为这次切换断了、正在解除隔离：不管它这时是换成了还是没换成，都以看护写下的为准。"""
    bot, old, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    bot_id, home = bot.id, old.id
    async with make_session_factory(db_engine)() as ahead:
        reached = asyncio.Event()

        async def reap() -> None:
            assert await workspace_transfer.release_fence(ahead, bot_id, INTERRUPTED) is True
            await ahead.flush()
            reached.set()

        if at == "finishing":
            copy_sessions = workspace_transfer.copy_sessions

            async def copied(*args, **kwargs):  # type: ignore[no-untyped-def]
                carried = await copy_sessions(*args, **kwargs)
                await reap()
                return carried

            monkeypatch.setattr(workspace_transfer, "copy_sessions", copied)
        else:
            real = workspace_transfer.call_agent

            async def broken(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
                if operation == "workspace-info":
                    await reap()
                    raise AgentError("node offline")
                return await real(relay, cipher, operation, payload)

            monkeypatch.setattr(workspace_transfer, "call_agent", broken)
        with pytest.raises(SwitchError, match="迁移状态已更新") as refused:
            await commit_once_blocked(
                db_engine, ahead, _background_switch(db_session, bot, target), ready=reached
            )
    assert refused.value.status == 409
    bot = await _stored(db_engine, bot_id)
    assert bot.relay_server_id == home and bot.workspace_state == "ready"
    assert (bot.workspace_phase, bot.workspace_error) == ("切换中断，原绑定已保留", INTERRUPTED)


async def test_a_switch_that_just_finished_is_not_reported_as_interrupted(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch, tmp_path
) -> None:
    """看护来解除隔离时，那次切换正在提交最后一步：等到之后看到已经换好，什么都不改。"""
    bot, _, target, _, _ = await _real_agents(db_session, tmp_path, monkeypatch)
    bot.workspace_state, bot.workspace_phase = "migrating", "完成切换"
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def release() -> bool:
        async with factory() as session:
            released = await workspace_transfer.release_fence(session, bot.id, INTERRUPTED)
            await session.commit()
            return released

    async with factory() as ahead:
        await _grab(
            ahead, bot, relay_server_id=target.id, workspace_state="ready", workspace_phase=None
        )
        assert await commit_once_blocked(db_engine, ahead, release()) is False
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.workspace_state) == (target.id, "ready")
    assert bot.workspace_phase is None and bot.workspace_error is None
