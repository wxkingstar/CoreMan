"""调度员替人切换运行时的两道关：现状里不露出别人的私有运行时；点确认时员工的情况变了，只跳过这一位。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import Bot, BotMember, InteractionState, User
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import runtime_switch, tools
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.evacuate_helpers import switch_tasks
from tests.integration.test_dispatcher_runtime_switch import (
    _cap,
    _cards,
    _click,
    _flat,
    _person,
    _setup,
)

NO_LONGER_ALLOWED = "没有权限执行该操作"


# ---- 现状里列哪些运行时 ----


async def test_the_overview_lists_only_runtimes_the_speaker_may_see(
    db_session: AsyncSession,
) -> None:
    """谁都能和调度员说话：别人的私有运行时连名称和余量都不能出现，平台管理员也一样；停用的不列。"""
    env = await _setup(db_session, 1)
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    await other_relay(db_session, "node-bob", visibility="private", owner_id=bob.id)
    await other_relay(db_session, "node-ops", visibility="admins")
    await other_relay(db_session, "node-off", is_active=False)
    await db_session.commit()

    async def seen(user: User) -> set[str]:
        out = await tools.invoke(db_session, _cap(env, user), env.lead, "runtime_overview", {})
        assert "node-off" not in _flat(out)
        return {row["runtime"] for row in out["runtimes"]}

    everyone = {"node-1 / claude", "node-2 / claude"}
    assert await seen(alice) == everyone
    assert await seen(bob) == everyone | {"node-bob / claude"}
    assert await seen(env.ops) == everyone | {"node-ops / claude"}


# ---- 出卡之后情况变了 ----


async def _proposed(
    session: AsyncSession, env: SimpleNamespace, user: User
) -> tuple[InteractionState, dict]:
    """`user` 让调度员把几位员工都切到 node-2，卡已经发出去；返回暂存和全部勾着时的提交内容。"""
    args = {"bots": [b.bot_key for b in env.bots], "target": "node-2 / claude"}
    made = await tools.invoke(session, _cap(env, user), env.lead, "propose_runtime_switch", args)
    assert made["status"] == "pending_confirmation", made
    await session.commit()
    state = await session.scalar(select(InteractionState))
    assert state is not None and {r["status"] for r in state.state["rows"]} == {"proposed"}
    return state, {"bots": [str(b.id) for b in env.bots]}


async def _confirmed(
    session: AsyncSession, env: SimpleNamespace, state: InteractionState, user: User, picked: dict
) -> tuple[dict, dict]:
    """点了确认，返回卡上的前两行。"""
    clicked = await _click(
        session, env, state.id, user=user.login_name, verb="confirm", selected=picked
    )
    assert clicked == "runtime_switch_queued"
    await session.refresh(state)
    first, second = state.state["rows"]
    return first, second


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("moved", runtime_switch.MOVED),
        ("disabled", runtime_switch.MOVED),
        ("in_flight", runtime_switch.IN_FLIGHT),
        ("no_longer_his", NO_LONGER_ALLOWED),
    ],
    ids=["moved", "disabled", "in_flight", "no_longer_his"],
)
async def test_only_the_employee_whose_situation_changed_is_skipped(
    db_session: AsyncSession, change: str, reason: str
) -> None:
    """卡发出去之后员工被换走、停用、已经排着一次切换，或他不再管这位员工：这位写明没有切和原因、
    不排作业；同一张卡上的另一位照常排上。"""
    env = await _setup(db_session, 2)
    # 普通成员，这两位员工归他管。
    bob = await _person(db_session, "bob")
    first, second = env.bots
    db_session.add_all([BotMember(bot_id=b.id, user_id=bob.id) for b in env.bots])
    await db_session.commit()
    state, picked = await _proposed(db_session, env, bob)

    if change == "moved":
        first.relay_server_id = (await other_relay(db_session, "node-3")).id
    elif change == "disabled":
        first.enabled = False
    elif change == "in_flight":
        job = tasks.NewTask(bot_id=first.id, kind="relay_switch", payload={"origin": "admin"})
        await tasks.enqueue(db_session, job)
    else:
        await db_session.execute(delete(BotMember).where(BotMember.bot_id == first.id))
    await db_session.commit()
    before = {t.id for t in await switch_tasks(db_session)}

    skipped, queued = await _confirmed(db_session, env, state, bob, picked)
    assert (skipped["status"], skipped["reason"]) == ("skipped", reason)
    assert queued["status"] == "queued"
    [made] = [t for t in await switch_tasks(db_session) if t.id not in before]
    assert made.bot_id == second.id
    [shown] = await _cards(db_session, "card_update")
    assert "【没有切】" in _flat(shown) and reason in _flat(shown)
    assert "已完成 1/2" in _flat(shown)


async def _blocked_by(engine: AsyncEngine, pid: int) -> None:
    """等到有别的连接被 `pid` 挡住。"""
    waiting = text(
        "SELECT count(*) FROM pg_locks l"
        " WHERE NOT l.granted AND :pid = ANY(pg_blocking_pids(l.pid))"
    )
    async with engine.connect() as conn:
        for _ in range(500):
            if await conn.scalar(waiting, {"pid": pid}):
                return
            await asyncio.sleep(0.01)
    raise AssertionError("点确认的没有等这位员工的锁")


@pytest.mark.parametrize(
    ("change", "reason"),
    [("moved", runtime_switch.MOVED), ("queued", runtime_switch.IN_FLIGHT)],
    ids=["moved", "queued"],
)
async def test_an_employee_moved_while_the_click_waits_is_not_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, change: str, reason: str
) -> None:
    """点确认的同时另一处正在给他换运行时：等那边做完再看一眼，已经不在原处、或那边刚排上一次
    切换的，都不再排。"""
    env = await _setup(db_session, 2)
    elsewhere = await other_relay(db_session, "node-3")
    first, second = env.bots
    await db_session.commit()
    state, picked = await _proposed(db_session, env, env.ops)

    async with make_session_factory(db_engine)() as other:
        pid = await other.scalar(text("SELECT pg_backend_pid()"))
        if change == "moved":
            moved = update(Bot).where(Bot.id == first.id)
            await other.execute(moved.values(relay_server_id=elsewhere.id))
        else:
            await other.execute(select(Bot.id).where(Bot.id == first.id).with_for_update())
            job = tasks.NewTask(bot_id=first.id, kind="relay_switch", payload={"origin": "admin"})
            await tasks.enqueue(other, job)
        click = asyncio.create_task(_confirmed(db_session, env, state, env.ops, picked))
        try:
            await _blocked_by(db_engine, pid)
            await other.commit()
            skipped, queued = await asyncio.wait_for(click, 10)
        finally:
            click.cancel()
    assert (skipped["status"], skipped["reason"]) == ("skipped", reason)
    assert queued["status"] == "queued" and skipped["bot_id"] == str(first.id)
    made = [t.bot_id for t in await switch_tasks(db_session) if t.payload["origin"] != "admin"]
    assert made == [second.id]
