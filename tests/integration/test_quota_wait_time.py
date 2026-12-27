"""撞上额度限制之后等多久：任务什么时候接着做、飞书里告诉人几点恢复。"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch_act
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Task, WorkTask
from coreman.core.relay import seat_probe
from coreman.core.work_tasks import wakeups
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import (
    SeatAgent,
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
    set_mode,
)
from tests.integration.test_api_tasks import _claim
from tests.integration.test_auto_switch_turns import continuation, scene
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_work_task_stuck import _fresh, _queued, _started

FIRST, SECOND = "default", "aaaaaaaaaaaa"


def _seats(active: str) -> list[dict]:  # type: ignore[type-arg]
    return [
        seat(FIRST, "a@example.com", active=active == FIRST),
        seat(SECOND, "b@example.com", active=active == SECOND),
    ]


def _notice(at: datetime) -> str:
    """额度告示，写明带时区的恢复时刻。"""
    clock = at.strftime("%I:%M%p").lstrip("0").lower()
    return f"You've hit your 5-hour limit · resets {at:%b} {at.day}, {clock} (UTC)"


async def _node_of(session: AsyncSession, bot: Bot) -> RuntimeNode:
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    return node


async def _limited_turn(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    relay: FakeRelay | None = None,
) -> datetime:
    """任务会话的一轮在席位 FIRST 上撞限；返回告示里写的恢复时刻。"""
    resets = (datetime.now(UTC) + timedelta(hours=5)).replace(second=0, microsecond=0)
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "work_limit",
        lambda: [
            fake_relay._chunk(None, extra={"x_runtime": {"seat_id": FIRST}}),
            fake_relay._text(_notice(resets)),
            fake_relay.FINISH,
            fake_relay.DONE,
        ],
    )
    fake = relay or FakeRelay()
    fake.scenario = "work_limit"
    task = await _claim(db_session)
    await run(db_engine, task, fake)
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and len(fake.requests) == 1
    assert (done.status, done.error_code) == ("failed", "rate_limited")
    return resets


async def _work_scene(  # type: ignore[no-untyped-def]
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *seats: dict, mode: str = "on"
):
    """员工手上有一件任务、已排了一轮；自动切换是 `mode` 档。"""
    bot, row, *_ = await _started(db_session)
    node = await _node_of(db_session, bot)
    listed = list(seats) or [seat(FIRST, "a@example.com", active=True)]
    await bring_online(db_session, node, {"claude": backend(*listed), "codex": backend()})
    # 用例会把时间往后拨：节点一直在线。
    node.heartbeat_at = datetime.now(UTC) + timedelta(days=1)
    await account_quota(db_session, "claude", "a@example.com", used=(40, 40))
    await set_mode(db_session, mode)
    agent = SeatAgent(listed)
    monkeypatch.setattr(auto_switch_act, "call_agent", agent)
    monkeypatch.setattr(seat_probe, "call_agent", agent)
    return bot, row, node, agent


async def _resume_at(session: AsyncSession, row: WorkTask) -> datetime:
    fresh = await _fresh(session, row)
    assert fresh.status == "waiting" and fresh.waiting_on["kind"] == "retry"
    assert fresh.waiting_on["reason"] == "quota"
    return datetime.fromisoformat(fresh.waiting_on["resume_at"])


class _SwitchedMeanwhile(FakeRelay):
    """这一轮进行中，别的一轮已经把节点的当前席位换成了 SECOND。"""

    def __init__(self, engine: AsyncEngine, node: RuntimeNode) -> None:
        super().__init__()
        self.engine, self.node_id = engine, node.id

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            async with AsyncSession(self.engine, expire_on_commit=False) as other:
                node = await other.get(RuntimeNode, self.node_id)
                assert node is not None
                node.capabilities = {"claude": backend(*_seats(SECOND)), "codex": backend()}
                await other.commit()
        return await super()._handle(request)


async def test_task_goes_on_at_once_when_another_turn_already_switched_the_seat(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, row, node, agent = await _work_scene(db_session, monkeypatch, *_seats(FIRST))
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    resets = await _limited_turn(
        db_engine, db_session, monkeypatch, _SwitchedMeanwhile(db_engine, node)
    )
    # 席位已经换好、还有余量：这里不再换，任务也不用等到旧账号恢复。
    now = datetime.now(UTC)
    assert agent.calls == []
    assert await _resume_at(db_session, row) <= now < resets
    assert await wakeups.tick(db_session, now) == 1
    await db_session.commit()
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_trigger"] == "quota"


class _MovedMeanwhile(FakeRelay):
    """这一轮进行中，别的一轮已经把员工换到了另一个运行时。"""

    def __init__(self, engine: AsyncEngine, bot: Bot, target: RelayServer) -> None:
        super().__init__()
        self.engine, self.bot_id, self.target_id = engine, bot.id, target.id

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            async with AsyncSession(self.engine, expire_on_commit=False) as other:
                bot = await other.get(Bot, self.bot_id)
                assert bot is not None
                bot.relay_server_id = self.target_id
                await other.commit()
        return await super()._handle(request)


async def test_task_goes_on_at_once_when_another_turn_already_moved_the_bot(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, row, _, agent = await _work_scene(db_session, monkeypatch)
    # 新运行时的席位编号也叫 FIRST：撞限的是旧运行时上的那个，不能算到新的头上。
    capabilities = {"claude": backend(seat(FIRST, "c@example.com", active=True))}
    spare = await other_relay(db_session, "node-2", capabilities=capabilities)
    await account_quota(db_session, "claude", "c@example.com")
    await db_session.commit()
    resets = await _limited_turn(
        db_engine, db_session, monkeypatch, _MovedMeanwhile(db_engine, bot, spare)
    )
    now = datetime.now(UTC)
    assert agent.calls == []
    assert await db_session.scalar(select(Task.id).where(Task.kind == "relay_switch")) is None
    assert await _resume_at(db_session, row) <= now < resets


async def test_task_does_not_retry_at_once_when_the_node_reports_no_account(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节点没报席位是哪个账号，用量看着还有余：刚撞的限本身就是依据，不能马上再撞一次。"""
    _, row, _, _ = await _work_scene(db_session, monkeypatch, seat(FIRST, "", active=True))
    await db_session.commit()
    await _limited_turn(db_engine, db_session, monkeypatch)
    now = datetime.now(UTC)
    assert await _resume_at(db_session, row) > now + timedelta(minutes=5)
    assert await wakeups.tick(db_session, now) == 0


async def test_task_resumes_when_another_account_recovers_first(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, row, _, _ = await _work_scene(db_session, monkeypatch)
    # 另一台节点上的账号也用完了，但十分钟后就恢复。
    sooner = datetime.now(UTC) + timedelta(minutes=10)
    capabilities = {"claude": backend(seat(FIRST, "c@example.com", active=True))}
    await other_relay(db_session, "node-2", capabilities=capabilities)
    await account_quota(db_session, "claude", "c@example.com", exhausted_until=sooner)
    await db_session.commit()
    resets = await _limited_turn(db_engine, db_session, monkeypatch)
    assert await _resume_at(db_session, row) == sooner < resets
    # 没到那时不开，到了就接着做。
    assert await wakeups.tick(db_session, sooner - timedelta(minutes=1)) == 0
    assert await wakeups.tick(db_session, sooner + timedelta(seconds=1)) == 1


async def test_task_waits_only_for_the_runtime_switch_that_was_just_queued(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, row, _, _ = await _work_scene(db_session, monkeypatch)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    before = datetime.now(UTC)
    await _limited_turn(db_engine, db_session, monkeypatch)
    job = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert job is not None and job.payload["target_relay_server_id"] == str(spare.id)
    # 作业刚排上、还没做：过一小会儿再接着做，不是马上，也不是等旧账号恢复。
    wait = timedelta(seconds=auto_switch_act.RELAY_WAIT_SECONDS)
    assert before + wait <= await _resume_at(db_session, row) <= datetime.now(UTC) + wait


async def test_task_waits_for_the_reset_when_auto_switch_is_off(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, row, _, agent = await _work_scene(db_session, monkeypatch, *_seats(FIRST), mode="off")
    await account_quota(db_session, "claude", "b@example.com")
    await db_session.commit()
    resets = await _limited_turn(db_engine, db_session, monkeypatch)
    assert agent.calls == []
    assert await _resume_at(db_session, row) == resets + wakeups.QUOTA_MARGIN


async def test_feishu_reply_says_the_moment_the_quota_comes_back(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """飞书按看的人的时区显示时刻：写进回复的就是续跑排定的那个时间，不是「还要多久」。"""
    bot, _, _, _ = await scene(db_session, monkeypatch, exhausted=False)
    bot.platform = "feishu"
    await db_session.commit()
    task = await chat_task(db_session, bot, "跑一下报表")
    await run(db_engine, task, FakeRelay("rate_limit"))
    more = await continuation(db_session, task)
    said = (await stream_of(db_session, task.id)).final_text
    shown = re.fullmatch(
        r"各运行时的额度都用完了，预计 <local_datetime millisecond='(\d+)' format_type='time'>"
        r"</local_datetime> 恢复后自动继续，不用重发",
        said,
    )
    assert shown is not None, said
    assert int(shown[1]) == int(more.run_after.timestamp()) // 60 * 60_000
    assert more.run_after > datetime.now(UTC) + timedelta(minutes=20)
