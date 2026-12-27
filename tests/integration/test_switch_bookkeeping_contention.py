"""换运行时前后的几笔记录撞在一起时：同一位员工只换一次、同一份目录只归一个人、只清理一遍。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import rebalance, stale_copies
from coreman.core.bots.auto_switch_act import Act
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AutoSwitchEvent,
    Bot,
    RelayServer,
    RuntimeNode,
    Task,
    WorkspaceCopy,
)
from coreman.core.db.session import make_session_factory
from coreman.core.errors import ApiError
from tests.fakes.runtime_node import add_node_relay
from tests.integration.auto_switch_helpers import bring_online, mirror_ready, other_relay
from tests.integration.evacuate_helpers import crew, manager
from tests.integration.lockstep import at_once
from tests.integration.queued_behind import commit_once_blocked
from tests.integration.test_auto_switch_act import act, events, scene, switch_tasks
from tests.integration.worker_helpers import MASTER, seed_bot

NOW = datetime(2026, 3, 2, 8, 0, tzinfo=UTC)


async def test_rebinding_on_the_spot_waits_for_a_switch_being_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理员刚点了切换、还没提交：等到之后看见那个作业就让开，不再当场改绑到另一处。"""
    bot, relay, _, _ = await scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await mirror_ready(db_session, monkeypatch, relay, spare)

    async with make_session_factory(db_engine)() as ahead:
        await ahead.execute(text("SELECT id FROM bots WHERE id = :id FOR UPDATE"), {"id": bot.id})
        ahead.add(Task(bot_id=bot.id, kind="relay_switch", status="queued", payload={}))
        await ahead.flush()
        assert await commit_once_blocked(db_engine, ahead, act(db_engine, bot)) == Act("relay")

    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    assert await events(db_session) == [] and len(await switch_tasks(db_session)) == 1


async def test_rebalancing_waits_for_a_switch_being_queued(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """按方案重新分配时，别人刚给这位员工点了切换、还没提交：等到之后跳过他，不再排第二个。"""
    (bot,), here, _ = await crew(db_session, 1)
    spare = await other_relay(db_session, "node-2")
    actor = await manager(db_session)
    factory = make_session_factory(db_engine)
    moves = [rebalance.Move(bot.id, here.id, spare.id, None)]

    async with factory() as ahead:
        await ahead.execute(text("SELECT id FROM bots WHERE id = :id FOR UPDATE"), {"id": bot.id})
        ahead.add(Task(bot_id=bot.id, kind="relay_switch", status="queued", payload={}))
        await ahead.flush()
        (result,) = await commit_once_blocked(
            db_engine, ahead, rebalance.queue(factory, moves=moves, actor_id=actor.id, ip=None)
        )

    assert (result.status, result.task_id) == ("skipped", None)
    assert "已有切换" in (result.reason or "")
    assert len(await switch_tasks(db_session)) == 1


async def test_turns_waiting_together_each_back_off_further(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一会话的两轮同时又撞上额度：各算一次等待，越等越久，不能都按同一次算。"""
    bot, _, node, _ = await scene(db_session, monkeypatch)
    # 节点没报账号：不知道什么时候恢复，只能逐次加倍地等。
    await bring_online(db_session, node, {"claude": {"installed": True, "login": "ready"}})
    await db_session.commit()
    now = datetime.now(UTC)
    kw = {"trigger": "limit_hit", "hit": True}
    assert (await act(db_engine, bot, now=now, **kw)).first is True

    later = now + timedelta(minutes=31)
    results = await at_once(
        db_engine,
        select(AutoSwitchEvent).where(AutoSwitchEvent.bot_id == bot.id),
        act(db_engine, bot, now=later, **kw),
        act(db_engine, bot, now=later, **kw),
    )

    assert results == [
        Act("wait", resume_at=later + timedelta(hours=1), first=False),
        Act("wait", resume_at=later + timedelta(hours=2), first=False),
    ]
    (row,) = await events(db_session)
    assert row.detail["waits"] == 3 and row.resume_at == later + timedelta(hours=2)


async def test_leaving_the_same_directory_again_restarts_its_record(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """同一份目录前一次的登记刚写下：再离开一次只留一条，按这一次的来，从头计时。"""
    bot, relay, _ = await seed_bot(db_session)
    # 另一份是在同一台节点的另一种 AI 上离开的：同一棵目录树，还是那一份。
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    sibling = await add_node_relay(db_session, node=node, provider="codex")
    await stale_copies.register(
        db_session, bot_id=bot.id, relay=sibling, working_dir="/data/skills/two", now=NOW
    )
    await db_session.commit()
    factory = make_session_factory(db_engine)
    later = NOW + timedelta(days=3)

    async def leave(session: AsyncSession, path: str, now: datetime, held: str | None) -> None:
        await stale_copies.register(
            session, bot_id=bot.id, relay=relay, working_dir=path, now=now, held=held
        )

    async def again() -> None:
        async with factory() as session:
            await leave(session, "/data/skills/one", later, None)
            await leave(session, "/data/skills/two", later, None)
            await session.commit()

    async with factory() as ahead:
        await leave(ahead, "/data/skills/one", NOW, stale_copies.UNCOPIED)
        await ahead.execute(update(WorkspaceCopy).values(attempts=3))
        await commit_once_blocked(db_engine, ahead, again())

    rows = await db_session.scalars(select(WorkspaceCopy).order_by(WorkspaceCopy.working_dir))
    assert [
        (row.working_dir, row.stage, row.left_at, row.attempts, row.error_code, row.next_attempt_at)
        for row in rows
    ] == [
        (path, "full", later, 0, None, later + stale_copies.SLIM_AFTER)
        for path in ("/data/skills/one", "/data/skills/two")
    ]


async def test_a_copy_being_cleaned_is_left_to_whoever_started(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清理一份大目录要几分钟，另一个进程这时又来：跳过这份、先清别的；先来的也不再动那份。"""
    bot, old, _ = await seed_bot(db_session)
    now = await add_node_relay(db_session, name="node-2", workspace_root="/home/ai")
    bot.relay_server_id, bot.working_dir = now.id, "/home/ai/demo"
    big, other = "/data/skills/big", "/data/skills/other"
    for path, left in ((big, NOW), (other, NOW + timedelta(hours=1))):
        await stale_copies.register(
            db_session, bot_id=bot.id, relay=old, working_dir=path, now=left
        )
    await db_session.commit()
    cleaning, resume = asyncio.Event(), asyncio.Event()
    cleaned: list[str] = []

    async def node(
        _relay: RelayServer, _cipher: object, operation: str, payload: dict | None = None
    ):  # type: ignore[no-untyped-def]
        if operation == "ping":
            return {"success": True, stale_copies.PING_CAPABILITY: 1}
        if operation == "workspace-info":
            return {"success": True, "exists": True, "owned": True}
        assert operation == "workspace-retire" and payload is not None
        cleaned.append(payload["working_dir"])
        if payload["working_dir"] == other:
            return {"success": True, "done": False, "reason": "busy"}
        cleaning.set()
        await resume.wait()
        return {"success": True, "done": True, "existed": True}

    async def elsewhere(*_args: object) -> bool:
        return False

    monkeypatch.setattr(stale_copies, "call_agent", node)
    monkeypatch.setattr(stale_copies, "_same_directory", elsewhere)
    factory, cipher = make_session_factory(db_engine), Cipher(MASTER)
    due = NOW + timedelta(days=8)
    first = asyncio.create_task(stale_copies.tick(factory, cipher, due))
    try:
        await asyncio.wait_for(cleaning.wait(), 10)
        second = await asyncio.wait_for(stale_copies.tick(factory, cipher, due), 10)
        resume.set()
        done = await asyncio.wait_for(first, 10)
    finally:
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    nothing = {"slimmed": 0, "removed": 0, "retry": 0, "checked": 0}
    assert second == {**nothing, "retry": 1} and done == {**nothing, "slimmed": 1}
    # 那份刚试过没清成，要过一阵再试：先来的手里的名单旧了，不能马上又去碰它。
    assert cleaned == [big, other]
    rows = await db_session.scalars(select(WorkspaceCopy).order_by(WorkspaceCopy.working_dir))
    assert [(row.stage, row.attempts) for row in rows] == [("slim", 0), ("full", 1)]


@pytest.mark.parametrize(
    ("taken", "wanted", "arriving"),
    [
        ("/home/ai/team", "/home/ai/team/two", False),
        ("/home/ai/team/two", "/home/ai/team", True),
    ],
)
async def test_overlapping_directories_on_one_node_go_to_the_first_employee(
    db_engine: AsyncEngine, db_session: AsyncSession, taken: str, wanted: str, arriving: bool
) -> None:
    """两位员工同时要用互相包含的目录：后一位等前一位定下来，看到重叠就被拒绝。

    `arriving`：前一位还在换过来的路上，目录先给他留着。
    """
    bot, _, _ = await seed_bot(db_session)
    here = await add_node_relay(db_session, name="node-2", workspace_root="/home/ai")
    # 同一台节点上的另一种 AI：用的是同一棵目录树。
    node = await db_session.get(RuntimeNode, here.runtime_node_id)
    sibling = await add_node_relay(db_session, node=node, provider="codex")
    there = await add_node_relay(db_session, name="node-3", workspace_root="/home/ai")
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def reserve(relay_id: uuid.UUID) -> None:
        async with factory() as session:
            await reserve_workspace(session, relay_id, wanted)
            await session.commit()

    async with factory() as ahead:
        await reserve_workspace(ahead, here.id, taken, moving=arriving)
        first = Bot(
            bot_key="first",
            platform="feishu",
            name="先来的",
            created_by=bot.created_by,
            model=bot.model,
            working_dir="/home/ai/old" if arriving else taken,
            credentials_enc="unused",
            relay_server_id=there.id if arriving else here.id,
        )
        if arriving:
            first.workspace_target_relay_id, first.workspace_target_dir = here.id, taken
        ahead.add(first)
        await ahead.flush()
        # 别的节点上同名的目录与它无关，不用等。
        await asyncio.wait_for(reserve(there.id), 10)
        with pytest.raises(ApiError, match="目录重叠") as refused:
            await commit_once_blocked(db_engine, ahead, reserve(sibling.id))
    assert refused.value.status_code == 409
