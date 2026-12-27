"""平台经反向通道调节点：找到实例所在的节点，以及节点中途失败、不出声、等待的太多时怎么收场。

节点这一侧由用例扮演：照协议领取命令、回传响应帧。
"""

import asyncio
import base64
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select, update

from coreman.core.chat import liveness
from coreman.core.db import outage
from coreman.core.db.models import Bot, RelayServer, RuntimeCall, RuntimeNode, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.observability import relay_health
from coreman.core.relay.client import (
    ChatRequest,
    RelayError,
    RelayInterruptedError,
    UnsandboxedPoolRequest,
)
from coreman.core.relay.sse import SseEvent, TextDelta
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import (
    NODE_DRAINING,
    TOTAL_TIMEOUT_EXTENSION,
    ReverseTransport,
    now,
)
from coreman.runtime.worker.service import default_relay_client
from tests.api.conftest import login_as
from tests.api.test_bots import _bot_body
from tests.api.test_runtime_nodes import enrollment
from tests.fakes.fake_relay import DONE, FINISH, _text

CHAT = {TOTAL_TIMEOUT_EXTENSION: 3600.0}
SSE = {"status_code": 200, "content_type": "text/event-stream"}


def frame(seq: int, data: str = "", **extra: Any) -> dict[str, Any]:
    return {"seq": seq, "data": base64.b64encode(data.encode()).decode(), **extra}


async def node_relay(client, db_session, provider: str = "claude") -> tuple[RelayServer, dict]:
    """注册一个节点，取它的一个实例与节点凭证。"""
    _, body, headers = await enrollment(client, db_session)
    relay = await db_session.scalar(
        select(RelayServer).where(
            RelayServer.runtime_node_id == uuid.UUID(body["node_id"]),
            RelayServer.model_provider == provider,
        )
    )
    return relay, headers


async def poll(client, headers, **body: Any) -> dict[str, Any]:
    response = await client.post("/api/runtime/poll", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def claim(client, headers, slots: int = 1) -> dict[str, Any]:
    commands = (await poll(client, headers, slots=slots, wait=5))["commands"]
    assert commands, "节点没有领到调用"
    return commands[0]


async def push(client, headers, call_id: str, *frames: dict[str, Any]) -> None:
    response = await client.post(
        f"/api/runtime/calls/{call_id}/frames", headers=headers, json={"frames": list(frames)}
    )
    assert response.status_code == 200, response.text


def answer(command: dict[str, Any]) -> tuple[str, str]:
    """节点对各种请求的正常回答：（响应类型，正文）。"""
    if command["path"] == "/health":
        return "application/json", json.dumps({"status": "healthy", "version": "9.9"})
    if command["path"] == "/v1/models":
        return "application/json", json.dumps({"data": [{"id": "node-model"}]})
    return "text/event-stream", "".join([_text("你好"), _text("，世界"), FINISH, DONE])


@contextlib.asynccontextmanager
async def serving(client, headers) -> AsyncIterator[list[dict[str, Any]]]:
    """节点在线并照常应答；给出它领到过的命令。"""
    seen: list[dict[str, Any]] = []

    async def serve() -> None:
        while True:
            for command in (await poll(client, headers, slots=4, wait=5))["commands"]:
                seen.append(command)
                kind, text = answer(command)
                await push(
                    client,
                    headers,
                    command["id"],
                    frame(0, text, status_code=200, content_type=kind, done=True),
                )

    task = asyncio.create_task(serve())
    try:
        yield seen
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def chat(**over: Any) -> ChatRequest:
    values: dict[str, Any] = {
        "model": "m",
        "system_prompt": "s",
        "user_content": "hi",
        "working_dir": "/data/demo-bot",
        "session_id": "s-1",
        "backend": "claude",
        **over,
    }
    return ChatRequest(**values)


async def converse(
    relay: RelayServer,
    request: ChatRequest,
    received: list[SseEvent] | None = None,
    **timeouts: float,
) -> str:
    """按 worker 平时的接线发一轮对话，返回收到的正文；`received` 随到随记。"""
    events = received if received is not None else []
    client = default_relay_client(relay)
    try:
        async for event in client.chat_stream(request, **{"total_timeout": 60.0, **timeouts}):
            events.append(event)
    finally:
        await client.aclose()
    return "".join(e.text for e in events if isinstance(e, TextDelta))


async def until(condition: Callable[[], Awaitable[Any]]) -> Any:
    deadline = time.monotonic() + 5
    while not (value := await condition()):
        assert time.monotonic() < deadline, "等待的条件一直没有成立"
        await asyncio.sleep(0.01)
    return value


async def calls_of(db_engine, node_id: uuid.UUID) -> list[RuntimeCall]:
    async with make_session_factory(db_engine)() as session:
        rows = select(RuntimeCall).where(RuntimeCall.node_id == node_id)
        return list(await session.scalars(rows.order_by(RuntimeCall.created_at)))


def count_retries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """记下每次成功的读库是为了什么，用来等「平台又核对过一次节点」。"""
    done: list[str] = []
    retry = outage.retry

    async def counted(op: Any, *, what: str, **kwargs: Any) -> Any:
        result = await retry(op, what=what, **kwargs)
        done.append(what)
        return result

    monkeypatch.setattr(outage, "retry", counted)
    return done


def skippable_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    """事件循环的时钟可以往前拨，不用真等。"""
    loop = asyncio.get_running_loop()
    clock, ahead = loop.time, 0.0

    def skip(seconds: float) -> None:
        nonlocal ahead
        ahead += seconds

    monkeypatch.setattr(loop, "time", lambda: clock() + ahead)
    return skip


async def stop(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---- 按实例找到节点 ----------------------------------------------------------------


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_a_turn_runs_on_the_node_that_owns_the_instance(client, db_session, provider):
    await enrollment(client, db_session)  # 另一个在线节点：不该由它领到
    relay, headers = await node_relay(client, db_session, provider)
    async with serving(client, headers) as seen:
        text = await asyncio.wait_for(converse(relay, chat(backend=provider)), 5)
    assert text == "你好，世界"
    [command] = seen
    assert (command["provider"], command["path"]) == (provider, "/v1/chat/completions")
    assert json.loads(base64.b64decode(command["body"]))["session_id"] == "s-1"


async def test_probing_and_health_reports_reach_the_same_node(client, db_session):
    """管理台的手动探测、运行环境检查，走的都是实例自己的节点。"""
    relay, headers = await node_relay(client, db_session)
    admin = await login_as(client, db_session, role="platform_admin")
    created = await client.post("/api/admin/bots", json=_bot_body())
    bot = await db_session.get(Bot, uuid.UUID(created.json()["data"]["id"]))
    bot.relay_server_id = relay.id
    # 运行环境检查以建这个员工的人的身份跑，要有平台身份。
    db_session.add(UserIdentity(user_id=admin.id, platform="wecom", platform_user_id="admin"))
    await db_session.commit()
    async with serving(client, headers) as seen:
        probed = await client.post(f"/api/admin/relay-servers/{relay.id}/probe")
        report = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    assert probed.status_code == 200, probed.text
    result = probed.json()["data"]
    assert (result["health"]["status"], result["health"]["version"]) == ("healthy", "9.9")
    assert result["added_models"] == ["node-model"]
    assert "event: done" in report.text and "你好，世界" in report.text
    paths = [command["path"] for command in seen]
    assert paths == ["/health", "/v1/models", "/v1/chat/completions"]


async def test_silent_instances_are_probed_through_their_node(client, db_session, app):
    relay, headers = await node_relay(client, db_session)
    async with serving(client, headers) as seen:
        checked = await relay_health.tick(app.state.session_factory, datetime.now(UTC))
    assert checked == len(seen) > 0
    assert {command["path"] for command in seen} == {"/health"}
    assert relay.model_provider in {command["provider"] for command in seen}
    await db_session.refresh(relay)
    assert relay.health_status == "healthy"


async def test_assistant_pool_instance_only_sends_sandboxed_turns(client, db_session, db_engine):
    relay, headers = await node_relay(client, db_session)
    relay.assistant_pool = True
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.capabilities = {"claude": {"installed": True, "assistant_sandbox_v1": True}}
    await db_session.commit()
    async with serving(client, headers) as seen:
        with pytest.raises(UnsandboxedPoolRequest):
            await converse(relay, chat())
        assert await calls_of(db_engine, node.id) == []
        handover = {"transfer": "a" * 32, "restore": False}
        text = await asyncio.wait_for(converse(relay, chat(sandbox=True, transcript=handover)), 5)
    assert text == "你好，世界" and len(seen) == 1
    [call] = await calls_of(db_engine, node.id)
    assert call.sandbox is True


# ---- 写进后台会话的话 --------------------------------------------------------------


async def test_a_word_to_a_background_session_needs_no_free_slot(client, db_session):
    """节点在排空、一个空位都没有：普通对话当场回绝，写进后台会话的那句话照样领得走。"""
    relay, headers = await node_relay(client, db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    node.draining = True
    await db_session.commit()
    # 归属人和接进后台要一起写：缺了哪个，节点都按普通对话跑，照样要空位。
    for request in (chat(), chat(live_owner="ou_owner"), chat(live_join=True)):
        with pytest.raises(RelayError) as caught:
            await asyncio.wait_for(converse(relay, request), 5)
        assert caught.value.unavailable == NODE_DRAINING
    joining = asyncio.create_task(converse(relay, chat(live_join=True, live_owner="ou_owner")))
    try:
        command = await claim(client, headers, slots=0)
        assert json.loads(base64.b64decode(command["body"]))["live_join"] is True
        reply = "".join([_text("还在跑"), FINISH, DONE])
        await push(client, headers, command["id"], frame(0, reply, **SSE, done=True))
        assert await asyncio.wait_for(joining, 5) == "还在跑"
    finally:
        await stop(joining)


async def test_a_word_to_a_background_session_keeps_waiting_when_the_node_starts_draining(
    client, db_session, monkeypatch: pytest.MonkeyPatch
):
    """排队途中节点开始排空：普通对话不再等，写进后台会话的那句话继续等到被领走。"""
    monkeypatch.setattr(transport, "NODE_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 0.05)
    monkeypatch.setattr(transport, "UNLISTENED_POLL_SECONDS", 0.05)
    checks = count_retries(monkeypatch)
    relay, headers = await node_relay(client, db_session)
    ordinary = asyncio.create_task(converse(relay, chat()))
    joining = asyncio.create_task(converse(relay, chat(live_join=True, live_owner="ou_owner")))
    try:

        async def both_waiting() -> bool:
            return checks.count("runtime_node_check") >= 2

        await until(both_waiting)
        node = await db_session.get(RuntimeNode, relay.runtime_node_id)
        node.draining = True
        await db_session.commit()
        with pytest.raises(RelayError) as caught:
            await asyncio.wait_for(ordinary, 5)
        assert caught.value.unavailable == NODE_DRAINING
        checks.clear()
        await until(both_waiting)
        assert not joining.done()
        command = await claim(client, headers, slots=0)
        reply = "".join([_text("还在跑"), FINISH, DONE])
        await push(client, headers, command["id"], frame(0, reply, **SSE, done=True))
        assert await asyncio.wait_for(joining, 5) == "还在跑"
    finally:
        await stop(ordinary)
        await stop(joining)


# ---- 中途失败与不出声 --------------------------------------------------------------


@pytest.mark.parametrize("how", ["connection_lost", "control_lost", "cancelled"])
async def test_an_answer_broken_off_midway_fails_at_once(
    client, db_session, db_engine, monkeypatch: pytest.MonkeyPatch, how
):
    """已经回了半截的一轮，节点一报失败就要收场，不等读超时。"""
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 0.1)
    relay, headers = await node_relay(client, db_session)
    received: list[SseEvent] = []
    reading = asyncio.create_task(converse(relay, chat(), received, read_timeout=60.0))
    try:
        command = await claim(client, headers)
        await push(client, headers, command["id"], frame(0, _text("半截"), **SSE))

        async def arrived() -> bool:
            return bool(received)

        await until(arrived)
        if how == "connection_lost":
            await push(client, headers, command["id"], frame(1, error=how))
        elif how == "control_lost":
            await poll(client, headers, slots=0, abandoned=[command["id"]])
        else:
            async with make_session_factory(db_engine)() as session:
                await session.execute(update(RuntimeCall).values(status="cancelled"))
                await session.commit()
        with pytest.raises(RelayError) as caught:
            await asyncio.wait_for(reading, 5)
    finally:
        await stop(reading)
    assert received == [TextDelta("半截")]
    if how == "cancelled":
        # 平台自己撤销的不是节点的错误码，只当连接断了。
        assert not isinstance(caught.value, RelayInterruptedError)
    else:
        # 带着节点的错误码：卡片据此写「已中断」并提示回复「继续」。
        assert isinstance(caught.value, RelayInterruptedError)
        assert caught.value.code == how


async def test_a_claimed_turn_that_never_answers_times_out_and_is_called_off(
    client, db_session, db_engine
):
    relay, headers = await node_relay(client, db_session)
    reading = asyncio.create_task(converse(relay, chat(), read_timeout=0.3))
    try:
        command = await claim(client, headers)
        with pytest.raises(RelayError) as caught:
            await asyncio.wait_for(reading, 5)
    finally:
        await stop(reading)
    # 归为「没有响应」，不是连不上：卡片要标成中断并提醒提问人。
    assert liveness.interrupt_reason("RelayError", str(caught.value)) == (
        liveness.REASON_RELAY_SILENT
    )
    [call] = await calls_of(db_engine, relay.runtime_node_id)
    assert call.status == "cancelled"
    # 节点下一次来问就知道要停手。
    told = await poll(client, headers, slots=0, running=[command["id"]])
    assert told["cancelled"] == [command["id"]]


async def test_an_answer_that_goes_quiet_midway_times_out_and_is_called_off(
    client, db_session, app, db_engine
):
    relay, headers = await node_relay(client, db_session)
    reverse = ReverseTransport(
        relay.runtime_node_id,
        "claude",
        factory=make_session_factory(db_engine),
        cipher=app.state.cipher,
    )
    request = httpx.Request(
        "POST", "http://node/v1/chat/completions", json={}, extensions=dict(CHAT)
    )
    opening = asyncio.create_task(reverse.handle_async_request(request))
    command = await claim(client, headers)
    await push(client, headers, command["id"], frame(0, "half", **SSE))
    response = await asyncio.wait_for(opening, 5)
    pieces = aiter(response.stream)
    assert await asyncio.wait_for(anext(pieces), 5) == b"half"
    # 第一段到了才收紧时限：慢机器上的领取、回帧不和它抢时间。
    response.stream.read_timeout = 0.2
    with pytest.raises(httpx.ReadTimeout):
        await asyncio.wait_for(anext(pieces), 5)
    await response.aclose()
    [call] = await calls_of(db_engine, relay.runtime_node_id)
    assert call.status == "cancelled"
    told = await poll(client, headers, slots=0, running=[command["id"]])
    assert told["cancelled"] == [command["id"]]


async def test_a_slow_but_steady_answer_is_not_cut_off(
    client, db_session, app, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """读超时管的是两段之间隔多久，不是整轮多久：一直有输出的长回答不能被掐断。"""
    skip = skippable_clock(monkeypatch)
    relay, headers = await node_relay(client, db_session)
    reverse = ReverseTransport(
        relay.runtime_node_id,
        "claude",
        factory=make_session_factory(db_engine),
        cipher=app.state.cipher,
    )
    request = httpx.Request(
        "POST",
        "http://node/v1/chat/completions",
        json={},
        extensions={**CHAT, "timeout": {"read": 60.0}},
    )
    opening = asyncio.create_task(reverse.handle_async_request(request))
    command = await claim(client, headers)
    await push(client, headers, command["id"], frame(0, "0", **SSE))
    response = await asyncio.wait_for(opening, 5)
    pieces = aiter(response.stream)
    received = [await asyncio.wait_for(anext(pieces), 5)]
    for seq in range(1, 4):
        skip(40)
        await push(client, headers, command["id"], frame(seq, str(seq), done=seq == 3))
        received.append(await asyncio.wait_for(anext(pieces), 5))
    assert received == [b"0", b"1", b"2", b"3"]
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(pieces), 5)


# ---- 排队时库断过 ------------------------------------------------------------------


class InterruptedDatabase:
    """会话工厂：提交照常，从排队的第一次读库起连不上，直到 `back`。"""

    def __init__(self, factory: Any) -> None:
        self.factory, self.uses = factory, 0
        self.down, self.back = asyncio.Event(), False

    def __call__(self) -> Any:
        self.uses += 1
        if self.uses > 1 and not self.back:
            self.down.set()
            raise sa_exc.DisconnectionError("connection refused")
        return self.factory()


async def test_a_queued_turn_outlives_a_stale_heartbeat_after_a_database_outage(
    client, db_session, app, db_engine, monkeypatch: pytest.MonkeyPatch
):
    """库断开时节点的心跳同样写不进来：刚恢复那一阵子心跳过期不算离线，过了这阵子才算。"""
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.05)
    monkeypatch.setattr(transport, "DB_WAITED_SECONDS", 0.04)
    monkeypatch.setattr(transport, "NODE_CHECK_SECONDS", 0.1)
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 0.1)
    monkeypatch.setattr(transport, "QUEUE_WAIT_SECONDS", 20.0)
    checks = count_retries(monkeypatch)
    skip = skippable_clock(monkeypatch)
    relay, headers = await node_relay(client, db_session)
    database = InterruptedDatabase(make_session_factory(db_engine))

    def queued_turn() -> asyncio.Task[httpx.Response]:
        database.uses, database.back = 0, False
        database.down.clear()
        checks.clear()
        reverse = ReverseTransport(
            relay.runtime_node_id,
            "claude",
            factory=database,  # type: ignore[arg-type]
            cipher=app.state.cipher,
        )
        request = httpx.Request(
            "POST", "http://node/v1/chat/completions", json={}, extensions=dict(CHAT)
        )
        return asyncio.create_task(reverse.handle_async_request(request))

    async def heartbeat(at: datetime) -> None:
        async with make_session_factory(db_engine)() as session:
            await session.execute(update(RuntimeNode).values(heartbeat_at=at))
            await session.commit()

    async def node_checked() -> bool:
        return checks.count("runtime_node_check") >= 1

    async def back_from_an_outage() -> asyncio.Task[httpx.Response]:
        await heartbeat(now())
        turn = queued_turn()
        await asyncio.wait_for(database.down.wait(), 5)
        await heartbeat(now() - timedelta(minutes=5))
        skip(30)  # 库断得比排队时限还久：等库的时间不算排队
        database.back = True
        await until(node_checked)
        return turn

    turn = await back_from_an_outage()
    command = await claim(client, headers)
    await push(client, headers, command["id"], frame(0, "ok", **SSE, done=True))
    response = await asyncio.wait_for(turn, 5)
    assert b"".join([piece async for piece in response.stream]) == b"ok"

    turn = await back_from_an_outage()
    monkeypatch.setattr(transport, "ONLINE_SECONDS", 0)  # 宽限过去了，心跳还是没有来
    with pytest.raises(httpx.ConnectError, match=transport.NODE_OFFLINE):
        await asyncio.wait_for(turn, 5)


# ---- 提交时的上限 ------------------------------------------------------------------


async def test_a_stuck_node_stops_taking_on_more_calls(client, db_session, app, db_engine):
    other, _ = await node_relay(client, db_session)
    relay, _ = await node_relay(client, db_session)
    node_id = relay.runtime_node_id
    values = {"provider": "claude", "request_enc": "", "consumer_at": now()}
    deadline = now() + timedelta(hours=1)
    db_session.add_all(
        RuntimeCall(id=uuid.uuid4(), node_id=owner, status=status, deadline=deadline, **values)
        # 已经收尾的、别的节点上的都不占数。
        for owner, statuses in (
            (node_id, ["queued"] * 100 + ["running"] * 27 + ["done", "failed", "cancelled"] * 2),
            (other.runtime_node_id, ["queued"] * 5),
        )
        for status in statuses
    )
    await db_session.commit()
    reverse = ReverseTransport(
        node_id, "claude", factory=make_session_factory(db_engine), cipher=app.state.cipher
    )
    async with httpx.AsyncClient(transport=reverse, base_url="http://node", timeout=20) as caller:
        last = asyncio.create_task(caller.post("/v1/chat/completions", json={}, extensions=CHAT))

        async def accepted() -> bool:
            return len(await calls_of(db_engine, node_id)) == 134

        await until(accepted)
        refused = await asyncio.wait_for(
            caller.post("/v1/chat/completions", json={}, extensions=CHAT), 5
        )
        assert refused.status_code == 429 and "等待任务过多" in refused.text
        assert len(await calls_of(db_engine, node_id)) == 134
        await stop(last)


async def test_an_oversized_request_never_reaches_the_database(
    client, db_session, app, db_engine, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(transport, "MAX_REQUEST", 1024)
    relay, headers = await node_relay(client, db_session)
    node_id = relay.runtime_node_id
    reverse = ReverseTransport(
        node_id, "claude", factory=make_session_factory(db_engine), cipher=app.state.cipher
    )
    async with httpx.AsyncClient(transport=reverse, base_url="http://node", timeout=20) as caller:
        with pytest.raises(httpx.RequestError, match="64 MiB"):
            await asyncio.wait_for(
                caller.post("/v1/chat/completions", content=b"x" * 1025, extensions=CHAT), 5
            )
        assert await calls_of(db_engine, node_id) == []
        # 刚好到上限的照收。
        largest = asyncio.create_task(
            caller.post("/v1/chat/completions", content=b"x" * 1024, extensions=CHAT)
        )
        command = await claim(client, headers)
        assert len(base64.b64decode(command["body"])) == 1024
        await push(client, headers, command["id"], frame(0, "ok", status_code=200, done=True))
        assert (await asyncio.wait_for(largest, 5)).text == "ok"
