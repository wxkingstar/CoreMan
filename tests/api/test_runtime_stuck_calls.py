"""卡住的调用怎么收场：节点断线时停下的，恢复后报一次；没人等的由心跳收掉；堆满一个节点不连累别的。"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

import runtime_daemon.daemon as module
from coreman.core.db import outage
from coreman.core.db.models import RuntimeCall
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes.transport import (
    LEASE_REFRESH_SECONDS,
    ReverseTransport,
    envelope_aad,
    now,
)
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.unit.runtime_daemon_support import make_daemon


class Clock:
    """守护进程看到的时钟：可以往前拨。"""

    def __init__(self) -> None:
        self.ahead = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    def __getattr__(self, name):
        return getattr(time, name)


async def put_call(db_session, app, node_id: str, **fields: Any) -> str:
    """落一条发给这个节点的调用（默认排队中、刚发出），返回编号。"""
    call_id = uuid.uuid4()
    payload = json.dumps({"method": "POST", "path": "/v1/chat/completions", "body": ""})
    values: dict[str, Any] = {
        "deadline": now() + timedelta(hours=1),
        "consumer_at": now(),
        **fields,
    }
    db_session.add(
        RuntimeCall(
            id=call_id,
            node_id=uuid.UUID(node_id),
            provider="claude",
            request_enc=app.state.cipher.encrypt(payload, envelope_aad(call_id)),
            **values,
        )
    )
    await db_session.commit()
    return str(call_id)


async def outcomes(db_session) -> dict[str, tuple[str, str | None]]:
    rows = await db_session.execute(select(RuntimeCall.id, RuntimeCall.status, RuntimeCall.error))
    return {str(call_id): (status, error) for call_id, status, error in rows}


class Node:
    """真的守护进程对着真的领取接口；领到的调用一直做不完。"""

    def __init__(self, daemon, clock: Clock, db_session, app) -> None:
        self.daemon, self.clock = daemon, clock
        self.db_session, self.app = db_session, app
        self.polls: list[dict[str, Any]] = []
        self.before_send: Exception | None = None
        self.after_answer: Callable[[], Awaitable[None]] | None = None

    async def sending(self, request: httpx.Request) -> None:
        self.polls.append(json.loads(request.content))
        error, self.before_send = self.before_send, None
        if error is not None:
            raise error

    async def answered(self, response: httpx.Response) -> None:
        hook, self.after_answer = self.after_answer, None
        if hook is not None:
            await hook()

    async def new_call(self) -> str:
        return await put_call(self.db_session, self.app, self.daemon.config["node_id"])

    async def lose_contact(self) -> None:
        """联系不上平台满一个租约：节点自己停下手上的请求。"""
        self.clock.ahead += module.CONTROL_LEASE_SECONDS
        running = list(self.daemon.tasks.values())
        watcher = asyncio.create_task(self.daemon.watch_control_lease())
        try:
            await asyncio.wait(running, timeout=5)
            assert all(task.cancelled() for task in running)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


@pytest.fixture
async def node(client, db_session, app, tmp_path, monkeypatch) -> AsyncIterator[Node]:
    _, body, headers = await enrollment(client, db_session)
    daemon = make_daemon(tmp_path, node_id=body["node_id"], max_concurrent=4)
    clock = Clock()
    monkeypatch.setattr(module, "time", clock)

    async def never_done(command: dict[str, Any]) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(daemon, "execute", never_done)
    node = Node(daemon, clock, db_session, app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers=headers,
        event_hooks={"request": [node.sending], "response": [node.answered]},
    ) as daemon.http:
        yield node
        await daemon.cancel_all()


async def test_calls_lost_on_a_broken_line_are_reported_only_once(node, db_session):
    """一直重复报会越攒越多，超过领取接口一次能收的数量后，这个节点再也领不到活。"""
    lost: list[str] = []
    for _ in range(3):
        calls = [await node.new_call(), await node.new_call()]
        await node.daemon.poll_once()
        assert sorted(node.polls[-1]["abandoned"]) == sorted(lost)
        assert set(node.daemon.tasks) == set(calls)
        for call in lost:
            # 等回答的人马上知道是中断了，不用等到读超时。
            assert (await outcomes(db_session))[call] == ("failed", "control_lost")
        await node.lose_contact()
        lost = calls


async def test_calls_lost_are_reported_again_when_the_report_did_not_arrive(node, db_session):
    call = await node.new_call()
    await node.daemon.poll_once()
    await node.lose_contact()
    node.before_send = httpx.ConnectError("network is unreachable")
    with pytest.raises(httpx.ConnectError):
        await node.daemon.poll_once()
    waiting = await node.new_call()
    await node.daemon.poll_once()
    assert await outcomes(db_session) == {
        call: ("failed", "control_lost"),
        waiting: ("running", None),
    }


async def test_calls_lost_while_a_poll_is_on_its_way_are_reported_by_the_next(node, db_session):
    first = await node.new_call()
    await node.daemon.poll_once()
    second = await node.new_call()
    # 这一轮发出去时 first 还在跑，回来的路上才停下：它不在这一轮上报的里面。
    node.after_answer = node.lose_contact
    await node.daemon.poll_once()
    assert set(node.daemon.tasks) == {second}
    assert (await outcomes(db_session))[first] == ("running", None)
    await node.new_call()
    await node.daemon.poll_once()
    assert (await outcomes(db_session))[first] == ("failed", "control_lost")
    # 这时线路早就恢复了，报过的同样要放下。
    await node.new_call()
    await node.daemon.poll_once()
    assert node.polls[-1]["abandoned"] == []


async def test_a_heartbeat_ends_only_the_calls_nobody_waits_for(client, db_session, app):
    """worker 还在等的调用，心跳多少次都照常；没人续约的才收掉，已有结果的不改写。"""
    _, body, headers = await enrollment(client, db_session)
    # 续约本来就隔一阵子才写一次，赶上库断开还要更久：这么旧的仍然有人在等。
    oldest = timedelta(seconds=LEASE_REFRESH_SECONDS + outage.WAIT_SECONDS)
    waiting = {
        await put_call(db_session, app, body["node_id"], status=status, consumer_at=now() - age): (
            status,
            None,
        )
        for status in ("queued", "running")
        for age in (timedelta(), oldest)
    }
    orphans = [
        await put_call(
            db_session, app, body["node_id"], status=status, consumer_at=now() - 2 * oldest
        )
        for status in ("queued", "running")
    ]
    finished = {
        await put_call(
            db_session, app, body["node_id"], status=status, consumer_at=now() - 2 * oldest
        ): (status, None)
        for status in ("done", "failed")
    }
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}
    for _ in range(2):
        response = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
        assert response.status_code == 200, response.text
    assert await outcomes(db_session) == {
        **waiting,
        **finished,
        **{orphan: ("cancelled", None) for orphan in orphans},
    }


async def test_a_node_buried_in_calls_does_not_block_the_others(client, db_session, app, db_engine):
    _, buried, _ = await enrollment(client, db_session)
    _, other, headers = await enrollment(client, db_session)
    db_session.add_all(
        RuntimeCall(
            id=uuid.uuid4(),
            node_id=uuid.UUID(buried["node_id"]),
            provider="claude",
            request_enc="",
            deadline=now() + timedelta(hours=1),
            consumer_at=now(),
        )
        for _ in range(128)
    )
    await db_session.commit()

    def ask(node_id: str) -> asyncio.Task[httpx.Response]:
        reverse = ReverseTransport(
            uuid.UUID(node_id),
            "claude",
            factory=make_session_factory(db_engine),
            cipher=app.state.cipher,
        )
        request = httpx.Request("POST", "http://node/v1/chat/completions", json={})
        return asyncio.create_task(reverse.handle_async_request(request))

    assert (await asyncio.wait_for(ask(buried["node_id"]), 5)).status_code == 429
    asking = ask(other["node_id"])
    try:
        command = await poll_command(client, headers)
        assert (await outcomes(db_session))[command["id"]] == ("running", None)
        frame = {"seq": 0, "status_code": 200, "done": True}
        await client.post(f"/api/runtime/calls/{command['id']}/frames", headers=headers, json=frame)
        assert (await asyncio.wait_for(asking, 5)).status_code == 200
    finally:
        asking.cancel()
        await asyncio.gather(asking, return_exceptions=True)
