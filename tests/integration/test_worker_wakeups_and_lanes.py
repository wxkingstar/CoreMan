"""worker 怎么知道有活干：节点的回答、别的车道占满、没有人通知时，都不耽误该做的事。"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer, RuntimeCall, RuntimeChunk, Task
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import RelayClient, RelayHealth
from coreman.core.runtime_nodes import transport
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.service import WorkerService
from tests.fakes.runtime_node import add_node, add_node_relay
from tests.integration.test_worker_service import RecordingHandler, _bot, _run_service, _until
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings")

KIND_OF = {"normal": "chat", "fast": "command"}


async def _stopped(service: WorkerService, runner: asyncio.Task[None]) -> None:
    service.request_stop("test")
    await asyncio.wait_for(runner, 10)


class AsksTheNode:
    """处理一条消息时去问一次运行时节点，记下节点的回答。"""

    kind = "chat"

    def __init__(self, relay: RelayServer) -> None:
        self.relay = relay
        self.answers: list[RelayHealth] = []

    async def run(self, ctx: TaskContext) -> None:
        client = RelayClient.for_relay(self.relay, timeout=60)
        try:
            self.answers.append(await client.health())
        finally:
            await client.aclose()
        async with ctx.session_factory() as session:
            await tasks.finish(session, ctx.task.id, status="succeeded")
            await session.commit()


async def _node_answers(engine: AsyncEngine, body: dict[str, Any]) -> None:
    """节点那边写回一次完整的回答，和写操作同一事务通知在等的人。"""
    async with make_session_factory(engine)() as session:
        call = (await session.scalars(select(RuntimeCall))).one()
        call.status, call.status_code, call.content_type = "done", 200, "application/json"
        data = base64.b64encode(json.dumps(body).encode()).decode()
        session.add(
            RuntimeChunk(
                call_id=call.id,
                seq=0,
                data_enc=Cipher(MASTER).encrypt(data, transport.chunk_aad(call.id, 0)),
            )
        )
        await transport.notify_call(session, call.id, call.node_id)
        await session.commit()


async def test_a_node_answer_reaches_the_worker_at_once_without_another_connection_pool(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节点一回答，等着的那一轮马上接着做；和节点的来往用 worker 自己的连接池，不另开一只。"""
    # 兜底轮询拉长到用例跑不到的时长：能把等回答的那一轮叫醒的只有通知。
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 60.0)
    monkeypatch.setattr(transport, "UNLISTENED_POLL_SECONDS", 60.0)
    waiting, pools = asyncio.Event(), []
    real_wait, real_engine = transport.wait_event, transport.create_async_engine

    async def watched_wait(event: asyncio.Event, timeout: float) -> bool:  # noqa: ASYNC109
        waiting.set()
        return await real_wait(event, timeout)

    def counted_engine(*args: Any, **kwargs: Any) -> AsyncEngine:
        pools.append(kwargs)
        return real_engine(*args, **kwargs)

    monkeypatch.setattr(transport, "wait_event", watched_wait)
    monkeypatch.setattr(transport, "create_async_engine", counted_engine)

    bot = await _bot(db_session)
    node = await add_node(db_session, heartbeat_at=datetime.now(UTC))
    handler = AsksTheNode(await add_node_relay(db_session, node=node))
    await db_session.commit()
    service = WorkerService(port=0, handlers={"chat": handler}, stop_grace_seconds=0.1)
    runner = await _run_service(service)
    try:
        await tasks.enqueue(db_session, NewTask(bot_id=bot.id, kind="chat", session_key="a"))
        await db_session.commit()
        # 已经读过一遍库、没有回答、睡下了，节点才回答。
        await asyncio.wait_for(waiting.wait(), 10)
        await _node_answers(db_engine, {"status": "healthy"})
        await _until(lambda: bool(handler.answers), "节点已经回答，worker 还在等")
        assert handler.answers[0].status == "healthy"
        assert pools == [], "和节点的来往另开了一只连接池"
    finally:
        await _stopped(service, runner)


@pytest.mark.parametrize(("full", "other"), [("normal", "fast"), ("fast", "normal")])
async def test_a_full_lane_does_not_take_the_slots_of_the_other(
    db_engine: AsyncEngine, db_session: AsyncSession, full: str, other: str
) -> None:
    """对话占满时「停止」照样马上有人接；命令占满时新来的对话也一样。"""
    bot = await _bot(db_session)
    release = asyncio.Event()
    handler = RecordingHandler(release=release)
    # 两条车道各一个名额。
    service = WorkerService(
        port=0,
        handlers={"chat": handler, "command": handler},
        max_concurrent_override=2,
        fast_slots_override=1,
    )
    runner = await _run_service(service)
    try:
        queued = []
        for lane in (full, other):
            task = await tasks.enqueue(
                db_session,
                NewTask(bot_id=bot.id, kind=KIND_OF[lane], lane=lane, session_key="a"),
            )
            await db_session.commit()
            assert task is not None
            queued.append(task.id)
            await _until(
                lambda: handler.started == queued,
                f"{full} 车道占满时，{lane} 车道的任务没有被接走",
            )
        async with make_session_factory(db_engine)() as session:
            rows = (await session.scalars(select(Task).order_by(Task.id))).all()
        assert [row.status for row in rows] == ["running", "running"]
        assert all(row.started_at is not None for row in rows)
    finally:
        release.set()
        await _stopped(service, runner)


@pytest.mark.parametrize("lane", ["normal", "fast"])
async def test_a_postponed_task_is_picked_up_when_due_though_nobody_says_so(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, lane: str
) -> None:
    """推迟的任务到点时没有通知：空闲的 worker 自己隔一会儿看一次，把它领走。"""
    empty: list[str] = []  # 看过一遍、没有可领的，是哪条车道
    real_claim = tasks.claim

    async def recording_claim(session: AsyncSession, **kwargs: str) -> Task | None:
        claimed = await real_claim(session, **kwargs)
        if claimed is None:
            empty.append(kwargs["lane"])
        return claimed

    monkeypatch.setattr(tasks, "claim", recording_claim)
    bot = await _bot(db_session)
    handler = RecordingHandler()
    kind = KIND_OF[lane]
    service = WorkerService(port=0, handlers={kind: handler}, poll_interval=0.3)
    runner = await _run_service(service)
    try:
        await _until(lambda: lane in empty, "worker 启动后没有看过队列")
        task = await tasks.enqueue(
            db_session,
            NewTask(
                bot_id=bot.id,
                kind=kind,
                lane=lane,
                session_key="a",
                run_after=datetime.now(UTC) + timedelta(hours=1),
            ),
        )
        await db_session.commit()
        assert task is not None
        seen = empty.count(lane)
        # 入队通知引来的那一次也看过了：没到点，不领。
        await _until(lambda: empty.count(lane) > seen, "入队之后 worker 没有再看过队列")
        assert handler.started == []
        await db_session.execute(
            update(Task).where(Task.id == task.id).values(run_after=func.now())
        )
        await db_session.commit()
        await _until(lambda: handler.started == [task.id], "到点了一直没有人领")
    finally:
        await _stopped(service, runner)


def test_an_idle_worker_looks_again_within_a_couple_of_seconds_by_default() -> None:
    """正式环境不传间隔：默认值就是通知丢了、推迟的任务到点时，用户最多多等的时间。"""
    interval = inspect.signature(WorkerService).parameters["poll_interval"].default
    assert 0 < interval <= 2
