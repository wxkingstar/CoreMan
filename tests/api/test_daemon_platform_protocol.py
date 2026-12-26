"""节点守护进程与平台接口各写了一份协议：这里让真的守护进程直接对着真的接口注册、心跳、领取、回传。

守护进程只有两处是假的：查 CLI 登录状态，以及它在本机 socket 上连的驱动。
"""

import asyncio
import json
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

import runtime_daemon.daemon as module
from coreman.api.routers.runtime_protocol import HeartbeatIn, PollIn
from coreman.core.db.models import RelayServer, RuntimeCall, RuntimeInstallLink, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import ChatRequest, RelayInterruptedError
from coreman.core.relay.sse import RuntimeObservationEvent, SseEvent, TextDelta
from coreman.core.runtime_nodes.transport import online
from coreman.runtime.worker.service import default_relay_client
from runtime_daemon.daemon import Daemon
from tests.api.conftest import login_as
from tests.api.test_node_call_outcomes import until
from tests.fakes.fake_relay import DONE, FINISH, _text

INSTALLED = ("claude", "codex")


class Node:
    """一台装着守护进程的机器；`chat` 决定驱动怎样回答对话，`refused` 是平台没收下的请求。"""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self.chat: Callable[[], httpx.Response] = lambda: httpx.Response(200)
        self.posts: list[str] = []
        self.refused: list[tuple[str, int, str]] = []

    async def record(self, response: httpx.Response) -> None:
        path = response.request.url.path
        self.posts.append(path)
        if response.status_code >= 400:
            self.refused.append((path, response.status_code, (await response.aread()).decode()))

    def driver(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "driver-model"}]})
        if request.url.path == "/health":
            flags = {flag: True for flags in module.DRIVER_CAPABILITIES.values() for flag in flags}
            return httpx.Response(200, json={"capabilities": flags, "live_sessions": True})
        if request.url.path == "/v1/chat/completions":
            return self.chat()
        return httpx.Response(404)

    async def heartbeat(self) -> dict[str, Any]:
        return await self.daemon.api("/api/runtime/heartbeat", self.daemon.heartbeat_body())


def cli_status(provider: str, env: dict | None = None) -> dict[str, Any]:
    if provider not in INSTALLED:
        return {"installed": False, "version": "", "login": "unknown", "models": [], "detail": ""}
    return {
        "installed": True,
        "version": "9.9",
        "login": "ready",
        "account": f"{provider}@example.com",
        "health": "unknown",
        "models": [],
        "detail": "",
    }


@pytest.fixture
async def node(
    app, client, db_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Node]:
    root = tmp_path / "projects"
    root.mkdir()
    await login_as(client, db_session, role="platform_admin")
    link = await client.post(
        "/api/admin/runtime-nodes/install-links", json={"workspace_root": str(root)}
    )
    assert link.status_code == 200, link.text
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "api_url": "http://testserver",
                "install_token": link.json()["data"]["url"].split("/install/")[1].split("/")[0],
                "node_id": str(uuid.uuid4()),
                "node_token": secrets.token_urlsafe(32),
                "workspace_root": str(root),
                "home": str(tmp_path),
                "schedules": False,
                "max_concurrent": 3,
            }
        )
    )
    machine = Node(Daemon(config))
    monkeypatch.setattr(module, "cli_status", cli_status)
    monkeypatch.setattr(machine.daemon, "start_driver", lambda provider: None)
    machine.daemon.socket_dir = tmp_path
    real = httpx.AsyncHTTPTransport

    def local(*, uds: str | None = None, **kwargs: Any) -> httpx.AsyncBaseTransport:
        return httpx.MockTransport(machine.driver) if uds else real(**kwargs)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", local)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        headers={
            "X-Runtime-ID": machine.daemon.config["node_id"],
            "Authorization": "Bearer " + machine.daemon.config["node_token"],
        },
        event_hooks={"response": [machine.record]},
    ) as http:
        machine.daemon.http = http
        yield machine
        await machine.daemon.cancel_all()


async def join(node: Node) -> None:
    await node.daemon.enroll()
    await node.daemon.discover()
    await node.heartbeat()


async def say(node: Node, db_session, events: list[SseEvent], read_timeout: float = 60.0) -> None:
    """平台给这台节点的 Claude 实例发一轮对话。"""
    relay = await db_session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == uuid.UUID(node.daemon.config["node_id"]),
            RelayServer.model_provider == "claude",
        )
    )
    request = ChatRequest(
        model="driver-model",
        system_prompt="s",
        user_content="hi",
        working_dir=node.daemon.config["workspace_root"] + "/demo-bot",
        session_id="s-1",
        backend="claude",
    )
    client = default_relay_client(relay)
    try:
        async for event in client.chat_stream(
            request, total_timeout=60.0, read_timeout=read_timeout
        ):
            events.append(event)
    finally:
        await client.aclose()


async def test_enrollment_and_heartbeat_are_kept_as_reported(node: Node, db_session):
    await join(node)
    assert node.refused == []
    # 安装令牌用完即弃，换来各实例的编号。
    assert "install_token" not in node.daemon.config
    assert {"claude", "codex"} <= set(node.daemon.config["backends"])
    assert (await db_session.scalar(select(RuntimeInstallLink))).used_at is not None

    body = node.daemon.heartbeat_body()
    # 平台不认识的字段会被悄悄丢掉：节点报的每一项都要有人收。
    assert set(body) <= set(HeartbeatIn.model_fields)
    row = await db_session.get(RuntimeNode, uuid.UUID(node.daemon.config["node_id"]))
    assert online(row)
    stored = {
        "version": row.version,
        "protocol": row.protocol_version,
        "service_status": row.service_status,
        "max_concurrent": row.max_concurrent,
        "active_calls": row.active_calls,
        "live_sessions": row.live_sessions,
        "git_hosts": row.git_hosts,
        "proxy": row.proxy,
        "root_edit_supported": row.root_edit_supported,
        "uid": row.uid,
    }
    assert stored == {key: body[key] for key in stored}
    assert (stored["max_concurrent"], stored["uid"]) == (3, os.getuid())
    for provider in INSTALLED:
        reported, kept = dict(body[provider]), dict(row.capabilities[provider])
        assert reported["installed"] and reported["models"]
        [seat], [kept_seat] = reported.pop("seats"), kept.pop("seats")
        assert seat["active"] and {key: kept_seat.get(key) for key in seat} == seat
        assert {key: kept.get(key) for key in reported} == reported


async def test_a_long_answer_comes_through_whole(node: Node, db_session):
    """一段很长的回答要切片、分批回传：切多大、一批几片，两边得对得上。"""
    await join(node)
    text = "0123456789abcdef" * 205_000  # 约 3.3 MB，要切成六十多片
    node.chat = lambda: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join([_text(text), FINISH, DONE]).encode(),
    )
    events: list[SseEvent] = []
    talking = asyncio.create_task(say(node, db_session, events))
    try:
        node.posts.clear()
        await asyncio.wait_for(node.daemon.poll_once(), 5)
        await asyncio.wait_for(talking, 10)
    finally:
        talking.cancel()
        await asyncio.gather(talking, return_exceptions=True)
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == text
    # 节点自己加的那一帧平台也认得：这一轮用的是哪个席位。
    assert [e.seat_id for e in events if isinstance(e, RuntimeObservationEvent)] == ["default"]
    assert node.refused == []
    # 平台不收整批时节点会退回一片一请求：能用，但慢几十倍。
    assert sum(path.endswith("/frames") for path in node.posts) <= 8


async def test_a_driver_crash_midway_is_reported_as_an_interruption(node: Node, db_session):
    await join(node)

    async def half() -> AsyncIterator[bytes]:
        yield _text("半截").encode()
        raise httpx.ReadError("driver exited")

    node.chat = lambda: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=half()
    )
    events: list[SseEvent] = []
    talking = asyncio.create_task(say(node, db_session, events))
    try:
        await asyncio.wait_for(node.daemon.poll_once(), 5)
        with pytest.raises(RelayInterruptedError) as caught:
            await asyncio.wait_for(talking, 5)
    finally:
        talking.cancel()
        await asyncio.gather(talking, return_exceptions=True)
    assert caught.value.code == "execution_failed"
    assert TextDelta("半截") in events
    assert node.refused == []


async def test_a_turn_nobody_waits_for_is_stopped_on_the_node(node: Node, db_session):
    """平台不等了的一轮，节点下一次来领取时得知，停掉手上的活。"""
    await join(node)
    asked, released = asyncio.Event(), asyncio.Event()

    async def endless() -> AsyncIterator[bytes]:
        try:
            asked.set()
            yield _text("开头").encode()
            await asyncio.Event().wait()
        finally:
            released.set()

    node.chat = lambda: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=endless()
    )
    talking = asyncio.create_task(say(node, db_session, []))
    try:
        await asyncio.wait_for(node.daemon.poll_once(), 5)
        await asyncio.wait_for(asked.wait(), 5)
    finally:
        talking.cancel()
        await asyncio.gather(talking, return_exceptions=True)
    [call] = await db_session.scalars(select(RuntimeCall))
    assert call.status == "cancelled"
    result = await asyncio.wait_for(node.daemon.poll_once(), 5)
    assert result["cancelled"] == [str(call.id)]
    await asyncio.wait_for(released.wait(), 5)


async def test_the_node_takes_as_many_turns_as_it_has_room_for(node: Node, db_session, db_engine):
    """一次领取就领满空位：空位数传不到平台，节点一轮只拿得到一条。"""
    await join(node)

    async def endless() -> AsyncIterator[bytes]:
        await asyncio.Event().wait()
        yield b""

    node.chat = lambda: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=endless()
    )
    turns: list[asyncio.Task[None]] = []

    async def statuses() -> list[str]:
        async with make_session_factory(db_engine)() as session:
            return sorted(await session.scalars(select(RuntimeCall.status)))

    try:
        for waiting in range(1, 5):
            turns.append(asyncio.create_task(say(node, db_session, [])))

            async def submitted(expected: int = waiting) -> bool:
                return len(await statuses()) == expected

            await until(submitted)
        await asyncio.wait_for(node.daemon.poll_once(), 5)
        assert await statuses() == ["queued", "running", "running", "running"]
        # 收尾时取消对话，节点还没停下的那几条会被平台回「已取消」，不算没收下。
        assert node.refused == []
    finally:
        for turn in turns:
            turn.cancel()
        await asyncio.gather(*turns, return_exceptions=True)


async def test_turns_dropped_while_out_of_contact_are_reported_back(node: Node, db_session):
    """节点太久联系不上平台，会自己停掉手上的活；再联系上时要说明，对话才不用干等。"""
    await join(node)

    async def half() -> AsyncIterator[bytes]:
        yield _text("半截").encode()
        await asyncio.Event().wait()

    node.chat = lambda: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=half()
    )
    events: list[SseEvent] = []

    async def arrived() -> bool:
        return TextDelta("半截") in events

    async def given_up() -> bool:
        running = [task for task in node.daemon.tasks.values() if not task.done()]
        return bool(node.daemon.abandoned) and not running

    talking = asyncio.create_task(say(node, db_session, events))
    watching: asyncio.Task[None] | None = None
    polling: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(node.daemon.poll_once(), 5)
        await until(arrived)
        node.daemon.control_deadline = 0  # 离上一次联系上平台已经太久
        watching = asyncio.create_task(node.daemon.watch_control_lease())
        await until(given_up)
        assert not talking.done()
        watching.cancel()
        # 没有新活时这次领取会一直挂着，说明要在挂起之前就送到。
        polling = asyncio.create_task(node.daemon.poll_once())
        with pytest.raises(RelayInterruptedError) as caught:
            await asyncio.wait_for(talking, 5)
    finally:
        pending = [task for task in (talking, watching, polling) if task is not None]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert caught.value.code == "control_lost"
    assert node.refused == []


def test_the_longest_poll_fits_the_platform_limit() -> None:
    """节点每次最多等多久由它自己定，超过平台肯挂的时长就一次都领不到活。"""
    for wait in (module.POLL_WAIT_SECONDS, module.SWITCH_POLL_WAIT_SECONDS):
        assert PollIn(wait=wait).wait == wait
