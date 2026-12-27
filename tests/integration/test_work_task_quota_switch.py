"""任务的一轮撞了额度：别处已经换好账号、或更早恢复的，这件任务提前接着做；提前不了不拖累换账号。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act
from coreman.core.bus import instances, tasks
from coreman.core.db.models import RelayServer, RuntimeNode, Task, User, WorkTask
from coreman.core.relay import accounts, seat_switch
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import service, wakeups
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.worker_helpers import build_ctx

S1 = "aaaaaaaaaaaa"
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
CAPABLE = {"codex": backend()}


def _seats(active: str) -> list[dict[str, Any]]:
    return [
        seat("default", "a@example.com", active=active == "default"),
        seat(S1, "b@example.com", active=active == S1),
    ]


async def _scene(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict[str, Any]
) -> tuple[Any, WorkTask, RuntimeNode]:
    """自动切换开着；员工在 default 席位上，任务排着一轮。"""
    bot, row, *_ = await _started(session)
    relay = await session.get(RelayServer, bot.relay_server_id)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    await bring_online(session, node, {"claude": backend(*seats), **CAPABLE})
    await account_quota(session, "claude", "a@example.com", used=(40, 40))
    await set_mode(session, "on")
    monkeypatch.setattr(auto_switch_act, "call_agent", SeatAgent(list(seats)))
    return bot, row, node


class Relay(fake_relay.FakeRelay):
    """这一轮在 default 席位上跑，撞了额度。`switched`：跑着时别的一轮已经把席位换成了 S1。"""

    def __init__(self, engine: AsyncEngine, said: str, switched: Any = None) -> None:
        super().__init__("work_quota_hit")
        self.engine, self.said, self.switched = engine, said, switched

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.switched is not None and request.url.path == "/v1/chat/completions":
            async with AsyncSession(self.engine, expire_on_commit=False) as other:
                node = await other.get(RuntimeNode, self.switched)
                await bring_online(other, node, {"claude": backend(*_seats(S1)), **CAPABLE})
                await other.commit()
        return await super()._handle(request)


async def _hits_the_limit(
    engine: AsyncEngine,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    said: str,
    switched: Any = None,
) -> None:
    """工作进程认领排着的那一轮，跑完整个收尾。"""
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "work_quota_hit",
        lambda: [
            fake_relay._chunk(None, usage={}, extra={"x_runtime": {"seat_id": "default"}}),
            fake_relay._text(said),
            fake_relay.FINISH,
            fake_relay._chunk(None, usage=fake_relay.USAGE),
            fake_relay.DONE,
        ],
    )
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await session.commit()
    turn = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert turn is not None
    relay = Relay(engine, said, switched)
    ctx = build_ctx(engine, turn, relay_client_factory=lambda _r: relay.client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    done = await session.get(Task, turn.id, populate_existing=True)
    assert done is not None and done.error_code == "rate_limited", done.error_message


async def test_an_account_already_switched_by_another_turn_resumes_the_task_now(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撞的是已经换走的旧席位：新席位有余量，任务马上接着做，不等告示上的五小时。"""
    _, row, node = await _scene(db_session, monkeypatch, *_seats("default"))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    before = utcnow()
    said = "You've hit your usage limit. Try again in 5 hours."
    await _hits_the_limit(db_engine, db_session, monkeypatch, said, switched=node.id)
    row = await _fresh(db_session, row)
    waiting = row.waiting_on
    assert (row.status, waiting["kind"], waiting["reason"]) == ("waiting", "retry", "quota")
    at = datetime.fromisoformat(waiting["resume_at"])
    assert before <= at <= utcnow() and "换了运行时账号" in waiting["human_text"]
    assert await wakeups.tick(db_session, utcnow()) == 1
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "quota"


async def test_moving_to_another_runtime_resumes_the_task_shortly_after(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """要换到别的节点：换的作业排上了，任务提前到十几秒后，等作业先换过去，不等五小时。"""
    bot, row, _ = await _scene(db_session, monkeypatch, _seats("default")[0])
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    before = utcnow()
    said = "You've hit your usage limit. Try again in 5 hours."
    await _hits_the_limit(db_engine, db_session, monkeypatch, said)
    move = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert move is not None and move.bot_id == bot.id
    assert move.payload["target_relay_server_id"] == str(spare.id)
    waiting = (await _fresh(db_session, row)).waiting_on
    wait = timedelta(seconds=auto_switch_act.RELAY_WAIT_SECONDS)
    at = datetime.fromisoformat(waiting["resume_at"])
    assert before + wait <= at <= utcnow() + wait
    assert "换了运行时账号" in waiting["human_text"]


@pytest.mark.parametrize(("notice", "minutes"), [("5 hours", 30), ("10 minutes", 11)])
async def test_the_earlier_of_the_two_recovery_times_is_used(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    notice: str,
    minutes: int,
) -> None:
    """没有别处可换：平台算出半小时后能再试，比告示早的提前，比告示晚的不往后推。"""
    _, row, _ = await _scene(db_session, monkeypatch, _seats("default")[0])
    await db_session.commit()
    before = utcnow()
    said = f"You've hit your usage limit. Try again in {notice}."
    await _hits_the_limit(db_engine, db_session, monkeypatch, said)
    waiting = (await _fresh(db_session, row)).waiting_on
    at = datetime.fromisoformat(waiting["resume_at"])
    assert abs(at - before - minutes * MINUTE) < timedelta(seconds=30)
    # 没有换账号：话里不说换了，写的是新的时间。
    assert waiting["human_text"] == f"额度用完，{wakeups.shown(at)} 自动接着做"


async def test_a_task_with_a_broken_time_does_not_undo_the_seat_switch(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换席位时顺带把等额度的任务提前：有一件记的时间是坏的，席位照样换成、存下来。"""
    bot, row, node = await _scene(db_session, monkeypatch, *_seats("default"))
    await account_quota(db_session, "claude", "b@example.com")
    alice = await db_session.get(User, row.requester_user_id)
    other = await service.create(
        db_session, alice, title="另一件", assignee=service.Assignee("bot", bot.id)
    )
    parked = {"kind": "retry", "reason": "quota"}
    row.status = other.status = "waiting"
    resume_at = (utcnow() + 3 * HOUR).isoformat()
    row.waiting_on = {**parked, "resume_at": resume_at}
    other.waiting_on = {**parked, "resume_at": "不是时间"}
    await db_session.commit()
    ids = [row.id, other.id]
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    agent = SeatAgent(_seats("default"))

    async def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await agent(relay, None, operation, payload)

    await seat_switch.activate(db_session, node.id, relay, "claude", S1, call)
    await db_session.commit()
    async with AsyncSession(db_engine) as seen:
        saved = await seen.get(RuntimeNode, node.id)
        assert accounts.active_seat(saved, "claude") == S1
        kept = await seen.get(RelayServer, relay.id)
        assert float(kept.rate_limit_5h_used_pct) == 10
        # 两件都还停在等额度，到点照样接着做。
        for task_id in ids:
            assert wakeups.waiting_retry(await seen.get(WorkTask, task_id))
        # 提前这一步整个不算，不留下改到一半的。
        assert (await seen.get(WorkTask, ids[0])).waiting_on["resume_at"] == resume_at
