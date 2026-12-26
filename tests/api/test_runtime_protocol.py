"""节点协议 2：长轮询、通知唤醒、批量响应帧与共享连接池。"""

import asyncio
import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from coreman.api.routers import runtime_protocol
from coreman.core.db.models import RuntimeCall, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import (
    ReverseStream,
    ReverseTransport,
    envelope_aad,
    now,
)
from tests.api.test_runtime_nodes import enrollment, poll_command


def _caller(app, db_engine, node_id: uuid.UUID, provider: str = "claude") -> httpx.AsyncClient:
    reverse = ReverseTransport(
        node_id, provider, factory=make_session_factory(db_engine), cipher=app.state.cipher
    )
    return httpx.AsyncClient(transport=reverse, base_url=f"http://node/{provider}", timeout=10)


def _frame(seq: int, data: bytes = b"", **extra: object) -> dict[str, object]:
    return {"seq": seq, "data": base64.b64encode(data).decode(), **extra}


@pytest.fixture
def notifications_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底轮询拉长到 30 秒：用例里 10 秒内的唤醒只可能来自 pg_notify。"""
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 30.0)


async def test_long_poll_is_woken_by_new_call_and_reports_protocol(
    client, db_session, app, db_engine, notifications_only
):
    _, body, headers = await enrollment(client, db_session)
    started = time.monotonic()
    idle = await client.post("/api/runtime/poll", headers=headers, json={"slots": 1, "wait": 0.3})
    assert idle.status_code == 200, idle.text
    assert idle.json()["data"] == {
        "commands": [],
        "cancelled": [],
        "draining": False,
        "protocol": 2,
    }
    assert time.monotonic() - started >= 0.25
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        waiting = asyncio.create_task(
            client.post("/api/runtime/poll", headers=headers, json={"slots": 1, "wait": 10})
        )
        await asyncio.sleep(0.3)
        assert not waiting.done()
        requested = time.monotonic()
        pending = asyncio.create_task(caller.get("/health"))
        result = await asyncio.wait_for(waiting, 5)
        assert time.monotonic() - requested < 5
        command = result.json()["data"]["commands"][0]
        assert command["path"] == "/health"
        # 领取与写帧同样靠通知唤醒消费者，而不是 30 秒的兜底轮询。
        frame = _frame(0, b"ok", status_code=200, done=True)
        endpoint = f"/api/runtime/calls/{command['id']}/frames"
        assert (await client.post(endpoint, headers=headers, json=frame)).status_code == 200
        assert (await asyncio.wait_for(pending, 5)).text == "ok"


async def _poll_until_gone(app, headers: dict[str, str], gone: asyncio.Event) -> list[dict]:
    """一条节点可能断掉的长轮询：`gone` 之后服务器按断线上报。返回这条连接领到的调用。"""
    body = json.dumps({"slots": 1, "wait": 10}).encode()
    incoming = [{"type": "http.request", "body": body, "more_body": False}]
    sent = bytearray()

    async def receive() -> dict[str, object]:
        if incoming:
            return incoming.pop()
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message) -> None:
        sent.extend(message.get("body", b""))

    fields = {"content-type": "application/json", **headers}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/runtime/poll",
        "raw_path": b"/api/runtime/poll",
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in fields.items()],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)
    return json.loads(sent)["data"]["commands"]


@pytest.fixture
def poll_waits(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[None]:
    """每当一条长轮询查完队列、开始等通知，就放入一项。"""
    waits: asyncio.Queue[None] = asyncio.Queue()
    original = runtime_protocol.wait_event

    async def observed(event, timeout):  # noqa: ASYNC109
        waits.put_nowait(None)
        return await original(event, timeout)

    monkeypatch.setattr(runtime_protocol, "wait_event", observed)
    return waits


async def test_call_is_not_handed_to_a_poll_whose_node_is_gone(
    client, db_session, app, db_engine, notifications_only, poll_waits
):
    """节点断线重连后来一条消息：旧长轮询不领，由新的连接接走，且只接走一次。"""
    _, body, headers = await enrollment(client, db_session)
    gone = asyncio.Event()
    dead = asyncio.create_task(_poll_until_gone(app, headers, gone))
    await asyncio.wait_for(poll_waits.get(), 5)
    gone.set()
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        pending = asyncio.create_task(caller.post("/v1/chat/completions", json={}))
        assert await asyncio.wait_for(dead, 5) == []
        command = await poll_command(client, headers)
        assert command["path"] == "/v1/chat/completions"
        again = await client.post("/api/runtime/poll", headers=headers, json={"slots": 1})
        assert again.json()["data"]["commands"] == []
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_call_goes_back_to_the_queue_when_the_node_drops_while_claiming(
    client, db_session, app, db_engine, notifications_only, poll_waits, monkeypatch
):
    """领取途中断线：调用退回排队，并唤醒领取期间因行被锁而跳过它的新长轮询。"""
    _, body, headers = await enrollment(client, db_session)
    gone = asyncio.Event()
    reconnected: list[asyncio.Task] = []
    original = runtime_protocol._dispatch

    async def drop_while_claiming(*args) -> None:
        await original(*args)
        if not reconnected:
            reconnected.append(
                asyncio.create_task(
                    client.post("/api/runtime/poll", headers=headers, json={"slots": 1, "wait": 10})
                )
            )
            await asyncio.wait_for(poll_waits.get(), 5)
            gone.set()

    monkeypatch.setattr(runtime_protocol, "_dispatch", drop_while_claiming)
    dead = asyncio.create_task(_poll_until_gone(app, headers, gone))
    await asyncio.wait_for(poll_waits.get(), 5)
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        pending = asyncio.create_task(caller.post("/v1/chat/completions", json={}))
        assert await asyncio.wait_for(dead, 10) == []
        taken = await asyncio.wait_for(reconnected[0], 5)
        assert [c["path"] for c in taken.json()["data"]["commands"]] == ["/v1/chat/completions"]
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_consumer_cancellation_wakes_waiting_poll(
    client, db_session, app, db_engine, notifications_only
):
    _, body, headers = await enrollment(client, db_session)
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        pending = asyncio.create_task(caller.get("/health"))
        command = await poll_command(client, headers)
        waiting = asyncio.create_task(
            client.post(
                "/api/runtime/poll",
                headers=headers,
                json={"running": [command["id"]], "slots": 0, "wait": 10},
            )
        )
        await asyncio.sleep(0.3)
        assert not waiting.done()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        result = await asyncio.wait_for(waiting, 5)
        assert result.json()["data"]["cancelled"] == [command["id"]]


async def test_batched_frames_are_idempotent_contiguous_and_single_frames_still_work(
    client, db_session, app, db_engine
):
    _, body, headers = await enrollment(client, db_session)
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        pending = asyncio.create_task(caller.post("/v1/chat/completions", json={}))
        command = await poll_command(client, headers)
        endpoint = f"/api/runtime/calls/{command['id']}/frames"
        batch = {
            "frames": [
                _frame(0, b"a", status_code=200, content_type="text/event-stream"),
                _frame(1, b"b"),
            ]
        }
        assert (await client.post(endpoint, headers=headers, json=batch)).status_code == 200
        # 丢了响应后原样重发：已落库的序号跳过，不重复写入。
        assert (await client.post(endpoint, headers=headers, json=batch)).status_code == 200
        gap = {"frames": [_frame(3, b"x")]}
        assert (await client.post(endpoint, headers=headers, json=gap)).status_code == 409
        early_end = {"frames": [_frame(2, done=True), _frame(3, b"late")]}
        assert (await client.post(endpoint, headers=headers, json=early_end)).status_code == 409
        too_many = {"frames": [_frame(2 + i) for i in range(65)]}
        assert (await client.post(endpoint, headers=headers, json=too_many)).status_code == 422
        # 旧节点的单帧格式照常可用。
        last = _frame(2, b"c", done=True)
        assert (await client.post(endpoint, headers=headers, json=last)).status_code == 200
        response = await asyncio.wait_for(pending, 5)
        assert response.status_code == 200 and response.text == "abc"
        assert response.headers["content-type"] == "text/event-stream"


async def test_consumer_renews_its_lease_only_once_it_has_aged(client, db_session, db_engine):
    _, body, _ = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    call_id = uuid.uuid4()
    created = now()
    db_session.add(
        RuntimeCall(
            id=call_id,
            node_id=node_id,
            provider="claude",
            request_enc="",
            deadline=created + timedelta(hours=1),
            consumer_at=created,
        )
    )
    await db_session.commit()
    reverse = ReverseTransport(node_id, "claude", factory=make_session_factory(db_engine))
    stream = ReverseStream(reverse, call_id, httpx.Request("GET", "http://node/claude/"), 10)
    try:
        # 一落库就读：不写租约，行不被锁，节点的 SKIP LOCKED 领取不会跳过它。
        await stream.read_batch()
        row = await db_session.get(RuntimeCall, call_id, populate_existing=True)
        assert row.consumer_at == created
        row.consumer_at = created - timedelta(seconds=transport.LEASE_REFRESH_SECONDS)
        await db_session.commit()
        await stream.read_batch()
        row = await db_session.get(RuntimeCall, call_id, populate_existing=True)
        assert row.consumer_at > created
    finally:
        transport.unsubscribe_call(call_id, stream.wake)


async def test_idle_poll_skips_stale_queue_and_heartbeat_settles_it(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    call_id = uuid.uuid4()
    payload = json.dumps({"method": "GET", "path": "/health", "body": ""})
    db_session.add(
        RuntimeCall(
            id=call_id,
            node_id=node_id,
            provider="claude",
            request_enc=app.state.cipher.encrypt(payload, envelope_aad(call_id)),
            deadline=now() + timedelta(hours=1),
            consumer_at=now() - timedelta(minutes=5),
        )
    )
    await db_session.commit()
    polled = await client.post("/api/runtime/poll", headers=headers, json={"slots": 4})
    assert polled.json()["data"]["commands"] == []
    await db_session.refresh(await db_session.get(RuntimeCall, call_id))
    assert (await db_session.get(RuntimeCall, call_id)).status == "queued"
    beat = await client.post(
        "/api/runtime/heartbeat",
        headers=headers,
        json={
            "claude": {},
            "codex": {},
            "version": "test",
            "service_status": "foreground",
            "protocol": 2,
        },
    )
    assert beat.status_code == 200 and beat.json()["data"]["protocol"] == 2
    row = await db_session.scalar(
        select(RuntimeCall)
        .where(RuntimeCall.id == call_id)
        .execution_options(populate_existing=True)
    )
    assert row.status == "cancelled" and row.request_enc == ""
    node = await db_session.get(RuntimeNode, node_id)
    await db_session.refresh(node)
    assert node.protocol_version == 2


async def test_notifications_are_routed_by_call_id(app, db_session):
    first, second = uuid.uuid4(), uuid.uuid4()
    wake_first, wake_second = transport.subscribe_call(first), transport.subscribe_call(second)
    try:
        await transport.notify_call(db_session, first, uuid.uuid4())
        await db_session.commit()
        assert await transport.wait_event(wake_first, 5)
        assert not wake_second.is_set()
    finally:
        transport.unsubscribe_call(first, wake_first)
        transport.unsubscribe_call(second, wake_second)


async def test_api_registers_shared_pool_and_fallback_is_a_small_pool(app):
    assert transport.session_factory() is app.state.session_factory
    assert transport.poll_seconds() == transport.FALLBACK_POLL_SECONDS
    transport.configure(None)
    try:
        factory = transport.session_factory()
        engine = factory.kw["bind"]
        assert type(engine.pool).__name__ != "NullPool" and engine.pool.size() == 2
        assert transport.session_factory() is factory
        assert transport.poll_seconds() == transport.UNLISTENED_POLL_SECONDS
        transport._fallback.pop(asyncio.get_running_loop(), None)
        await engine.dispose()
    finally:
        transport.configure(app.state.session_factory, app.state.runtime_listener)


async def test_heartbeat_concurrency_is_listed_and_legacy_nodes_stay_unknown(client, db_session):
    _, body, headers = await enrollment(client, db_session)
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}

    async def listed():
        nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
        row = next(n for n in nodes if n["id"] == body["node_id"])
        return row["max_concurrent"], row["active_calls"], row["protocol_version"]

    endpoint = "/api/runtime/heartbeat"
    assert (await client.post(endpoint, headers=headers, json=beat)).status_code == 200
    assert await listed() == (None, None, 1)
    reported = {**beat, "protocol": 2, "max_concurrent": 6, "active_calls": 2}
    assert (await client.post(endpoint, headers=headers, json=reported)).status_code == 200
    assert await listed() == (6, 2, 2)
    invalid = {**reported, "active_calls": -1}
    assert (await client.post(endpoint, headers=headers, json=invalid)).status_code == 422


async def test_heartbeat_version_with_build_revision_is_listed_as_reported(client, db_session):
    """节点版本是不透明的字符串：带构建提交号（含 -dirty）的原样存下、原样列出。"""
    _, body, headers = await enrollment(client, db_session)
    version = "0.2.0+0123456789ab-dirty"
    beat = {"claude": {}, "codex": {}, "version": version, "service_status": "foreground"}
    response = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
    assert response.status_code == 200, response.text
    nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
    assert next(n for n in nodes if n["id"] == body["node_id"])["version"] == version


async def test_node_source_ip_is_recorded_on_enroll_and_heartbeat(client, db_session):
    _, body, headers = await enrollment(client, db_session)

    async def listed():
        nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
        return next(n for n in nodes if n["id"] == body["node_id"])["ip"]

    # 测试客户端经 ASGITransport 连入，来源地址固定为 127.0.0.1。
    assert await listed() == "127.0.0.1"
    node = await db_session.get(RuntimeNode, uuid.UUID(body["node_id"]))
    node.ip = "2001:db8::1"
    await db_session.commit()
    assert await listed() is None  # 只显示 IPv4
    node.ip = None
    await db_session.commit()
    assert await listed() is None
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}
    response = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
    assert response.status_code == 200
    assert await listed() == "127.0.0.1"


async def test_heartbeat_git_hosts_are_listed_without_rejecting_a_bad_config(client, db_session):
    _, body, headers = await enrollment(client, db_session)
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}

    async def listed(extra):
        response = await client.post("/api/runtime/heartbeat", headers=headers, json=beat | extra)
        assert response.status_code == 200
        nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
        return next(n for n in nodes if n["id"] == body["node_id"])["git_hosts"]

    # Older nodes do not report it: shown as unknown, not as an empty allowlist.
    assert await listed({}) is None
    assert await listed({"git_hosts": ["github.com", "git.corp.example"]}) == [
        "github.com",
        "git.corp.example",
    ]
    # A hand-edited config.json must not take the node offline. Entries that can never match,
    # such as a URL, stay visible so the administrator can spot them.
    hosts = ["https://git.corp.example/", "github.com", "github.com", 7, "bad\x1bhost", "  "]
    assert await listed({"git_hosts": hosts}) == [
        "https://git.corp.example/",
        "github.com",
        "badhost",
    ]
    assert len(await listed({"git_hosts": [f"h{i}.example" for i in range(80)]})) == 50
    assert await listed({"git_hosts": ["x" * 400]}) == ["x" * 253]
    assert await listed({"git_hosts": "github.com"}) is None
    assert await listed({"git_hosts": []}) == []


async def test_heartbeat_proxy_state_is_listed_and_legacy_nodes_stay_unknown(client, db_session):
    _, body, headers = await enrollment(client, db_session)
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}

    async def listed(extra):
        response = await client.post("/api/runtime/heartbeat", headers=headers, json=beat | extra)
        assert response.status_code == 200
        nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
        return next(n for n in nodes if n["id"] == body["node_id"])["proxy"]

    # Older nodes do not report it: shown as unknown, not as "no proxy in effect".
    assert await listed({}) is None
    configured = {"source": "coreman", "url": "http://127.0.0.1:18080", "pending": True}
    assert await listed({"proxy": configured}) == configured
    inherited = {"source": "environment", "url": "http://192.0.2.9:3128"}
    assert await listed({"proxy": inherited}) == {**inherited, "pending": False}
    assert await listed({"proxy": {"source": "none"}}) == {
        "source": "none",
        "url": "",
        "pending": False,
    }
    # A hand-edited config.json must not take the node offline, and a display-only field
    # from a newer node that this platform does not understand counts as unknown.
    odd = {"source": "environment", "url": "http://a\x1b.example", "pending": "yes"}
    assert await listed({"proxy": odd}) == {
        "source": "environment",
        "url": "http://a.example",
        "pending": False,
    }
    assert await listed({"proxy": {"source": "socks", "url": "socks5://x"}}) is None
    assert await listed({"proxy": "http://127.0.0.1:18080"}) is None
    # Credentials in an inherited proxy variable never reach the database.
    secret = {"source": "environment", "url": "http://user:s3cret@proxy.example:3128/"}
    assert await listed({"proxy": secret}) == {
        "source": "environment",
        "url": "http://proxy.example:3128/",
        "pending": False,
    }


async def test_heartbeat_preserves_personal_mode_capability_and_clears_on_omission(
    client, db_session
):
    _, body, headers = await enrollment(client, db_session)
    flags = (
        "feishu_personal_tools_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
        "resume_fallback_v1",
        "system_mcp_v1",
        "tool_trace_v1",
        "turn_steer_v1",
        "turn_steer_media_v1",
    )
    for declared in (dict.fromkeys(flags, True), {}):
        response = await client.post(
            "/api/runtime/heartbeat",
            headers=headers,
            json={"version": "test", "service_status": "launchd", "claude": declared, "codex": {}},
        )
        assert response.status_code == 200
        node = await db_session.get(RuntimeNode, uuid.UUID(body["node_id"]), populate_existing=True)
        for flag in flags:
            assert node.capabilities["claude"].get(flag) is bool(declared)


@pytest.mark.parametrize("flag", ["feishu_personal_tools_v1", "wecom_personal_tools_v1"])
@pytest.mark.parametrize("value", ["true", 1])
async def test_heartbeat_personal_capability_requires_boolean(client, db_session, value, flag):
    _, _, headers = await enrollment(client, db_session)
    response = await client.post(
        "/api/runtime/heartbeat",
        headers=headers,
        json={
            "version": "test",
            "service_status": "launchd",
            "claude": {flag: value},
            "codex": {},
        },
    )
    assert response.status_code == 422


async def test_heartbeat_adds_opencode_relay_once_the_cli_is_installed(client, db_session):
    """注册时没有 OpenCode：节点装上 CLI 后心跳补建它的 relay，并把 relay_id 交给节点。"""
    from coreman.core.db.models import RelayServer

    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    endpoint = "/api/runtime/heartbeat"
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}

    async def relays() -> dict[str, RelayServer]:
        rows = await db_session.scalars(
            select(RelayServer)
            .where(RelayServer.runtime_node_id == node_id)
            .execution_options(populate_existing=True)
        )
        return {r.model_provider: r for r in rows}

    legacy = await client.post(endpoint, headers=headers, json=beat)
    assert legacy.status_code == 200, legacy.text
    assert set(legacy.json()["data"]["backends"]) == {"claude", "codex"}
    assert set(await relays()) == {"claude", "codex"}

    installed = {
        **beat,
        "opencode": {
            "installed": True,
            "login": "ready",
            "models": ["opencode/opencode-go/kimi-k3"],
        },
    }
    first = await client.post(endpoint, headers=headers, json=installed)
    assert first.status_code == 200, first.text
    again = await client.post(endpoint, headers=headers, json=installed)
    backends = again.json()["data"]["backends"]
    rows = await relays()
    assert set(rows) == {"claude", "codex", "opencode"}
    assert first.json()["data"]["backends"]["opencode"] == backends["opencode"]
    assert backends["opencode"]["relay_id"] == str(rows["opencode"].id)
    assert rows["opencode"].supported_models_mode == "inherit"
    assert rows["opencode"].visibility == rows["claude"].visibility
    node = await db_session.get(RuntimeNode, node_id, populate_existing=True)
    assert node.capabilities["opencode"]["installed"] is True
    # 没报 Antigravity 的节点按未安装记，不建它的 relay。
    assert node.capabilities["antigravity"]["installed"] is False

    with_antigravity = {
        **installed,
        "antigravity": {
            "installed": True,
            "login": "ready",
            "account": "dev@example.com",
            "models": ["antigravity/gemini-4-neon"],
        },
    }
    added = await client.post(endpoint, headers=headers, json=with_antigravity)
    assert added.status_code == 200, added.text
    rows = await relays()
    assert set(rows) == {"claude", "codex", "opencode", "antigravity"}
    assert added.json()["data"]["backends"]["antigravity"]["relay_id"] == str(
        rows["antigravity"].id
    )
    assert rows["antigravity"].supported_models_mode == "inherit"


async def test_heartbeat_clears_its_own_login_failure_and_sends_probe_models(client, db_session):
    """心跳记的未登录在登录恢复后清掉，推理检查记的失败不动；心跳返回各后端的检查模型。"""
    from coreman.core.db.models import RelayServer
    from coreman.core.relay.models import default_model, load_catalog

    expected = default_model("codex", await load_catalog(db_session))
    assert expected
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    endpoint = "/api/runtime/heartbeat"

    def beat(login: str) -> dict:
        codex = {"installed": True, "login": login, "models": ["codex/gpt-5.5"]}
        return {"claude": {}, "codex": codex, "version": "test", "service_status": "foreground"}

    async def codex() -> RelayServer:
        return await db_session.scalar(
            select(RelayServer)
            .where(RelayServer.runtime_node_id == node_id, RelayServer.model_provider == "codex")
            .execution_options(populate_existing=True)
        )

    response = await client.post(endpoint, headers=headers, json=beat("required"))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["probe_models"]["codex"] == expected
    relay = await codex()
    assert (relay.health_status, relay.health_detail) == ("auth_fail", "AI 未安装或未登录")

    await client.post(endpoint, headers=headers, json=beat("ready"))
    relay = await codex()
    assert (relay.health_status, relay.health_detail) == ("unknown", None)

    relay.health_status, relay.health_detail = "auth_fail", "codex: token expired"
    await db_session.commit()
    await client.post(endpoint, headers=headers, json=beat("ready"))
    relay = await codex()
    assert (relay.health_status, relay.health_detail) == ("auth_fail", "codex: token expired")


async def test_live_calls_are_claimed_without_free_slots(client, db_session, app, db_engine):
    """节点槽位全被后台阶段占着（slots=0）：`/live/*` 与写进进程的对话照样领到，普通调用不领。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    async with _caller(app, db_engine, node_id) as caller:
        normal = asyncio.create_task(caller.post("/v1/chat/completions", json={"n": 1}))
        live = asyncio.create_task(
            caller.post("/live/close", json={"session_id": "s1", "reason": "user"})
        )
        joined = asyncio.create_task(
            caller.post(
                "/v1/chat/completions",
                json={"n": 2},
                extensions={transport.SLOTLESS_EXTENSION: True},
            )
        )
        await asyncio.sleep(0.5)
        polled = await client.post("/api/runtime/poll", headers=headers, json={"slots": 0})
        commands = polled.json()["data"]["commands"]
        paths = sorted((c["path"], json.loads(base64.b64decode(c["body"]))) for c in commands)
        assert paths == [
            ("/live/close", {"session_id": "s1", "reason": "user"}),
            ("/v1/chat/completions", {"n": 2}),
        ]
        # 三个调用并发创建，created_at 先后不固定：按状态核对，领走的两个都不占槽位。
        rows = list(await db_session.scalars(select(RuntimeCall)))
        assert sorted((r.status, r.slotless) for r in rows) == [
            ("queued", False),
            ("running", True),
            ("running", True),
        ]
        for task in (normal, live, joined):
            task.cancel()
        await asyncio.gather(normal, live, joined, return_exceptions=True)


async def test_live_calls_still_reach_a_draining_node(client, db_session, app, db_engine):
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    node = await db_session.get(RuntimeNode, node_id)
    node.draining = True
    await db_session.commit()
    async with _caller(app, db_engine, node_id) as caller:
        refused = await caller.post("/v1/chat/completions", json={})
        assert refused.status_code == 503
        live = asyncio.create_task(caller.post("/live/stop_task", json={"session_id": "s1"}))
        await asyncio.sleep(0.5)
        polled = await client.post("/api/runtime/poll", headers=headers, json={"slots": 0})
        assert [c["path"] for c in polled.json()["data"]["commands"]] == ["/live/stop_task"]
        live.cancel()
        await asyncio.gather(live, return_exceptions=True)


async def test_heartbeat_stores_live_sessions_and_background_capability(client, db_session):
    _, body, headers = await enrollment(client, db_session)
    beat = {
        "claude": {"claude_background_sessions_v1": True},
        "codex": {},
        "version": "test",
        "service_status": "foreground",
        "live_sessions": ["a-1", "a-1", 7, ""],
    }
    endpoint = "/api/runtime/heartbeat"
    assert (await client.post(endpoint, headers=headers, json=beat)).status_code == 200
    node = await db_session.get(RuntimeNode, uuid.UUID(body["node_id"]), populate_existing=True)
    assert node.live_sessions == ["a-1"]
    assert node.capabilities["claude"]["claude_background_sessions_v1"] is True
    legacy = {k: v for k, v in beat.items() if k != "live_sessions"}
    assert (await client.post(endpoint, headers=headers, json=legacy)).status_code == 200
    await db_session.refresh(node)
    assert node.live_sessions is None


async def test_heartbeat_probes_opencode_with_a_model_of_its_plan(client, db_session):
    """没登录 OpenCode Go 的节点用它登录的套餐里的模型做检查，换来的员工也用这个模型。"""
    from coreman.core.db.models import ModelCatalog, RelayServer
    from coreman.core.relay.models import default_model, load_catalog, relay_default_model

    plan_model = "opencode/google-ai-plan/test-model"
    db_session.add(ModelCatalog(provider="opencode", model=plan_model))
    await db_session.commit()
    go_default = default_model("opencode", await load_catalog(db_session))
    assert go_default and go_default.startswith("opencode/opencode-go/")
    _, body, headers = await enrollment(client, db_session)

    async def beat(models: list[str]) -> str:
        opencode = {"installed": True, "login": "ready", "models": models}
        response = await client.post(
            "/api/runtime/heartbeat",
            headers=headers,
            json={
                "claude": {},
                "codex": {},
                "opencode": opencode,
                "version": "test",
                "service_status": "foreground",
            },
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]["probe_models"]["opencode"]

    assert await beat([plan_model]) == plan_model
    relay = await db_session.scalar(
        select(RelayServer)
        .where(
            RelayServer.runtime_node_id == uuid.UUID(body["node_id"]),
            RelayServer.model_provider == "opencode",
        )
        .execution_options(populate_existing=True)
    )
    assert relay_default_model(relay, await load_catalog(db_session)) == plan_model
    assert await beat([go_default, plan_model]) == go_default


async def test_failed_release_switch_alerts_once_until_it_is_dealt_with(client, db_session):
    from coreman.core.db.models import AlertState
    from coreman.core.observability import alerts

    _, body, headers = await enrollment(client, db_session)
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}
    key = alerts.release_switch_key(uuid.UUID(body["node_id"]))

    async def report(value):
        response = await client.post(
            "/api/runtime/heartbeat", headers=headers, json={**beat, "release_switch": value}
        )
        assert response.status_code == 200, response.text
        db_session.expire_all()
        row = await db_session.get(AlertState, key)
        return row and (row.firing, row.generation)

    assert await report(None) is None
    assert await report({"outcome": "switched"}) is None
    assert await report({"outcome": 1}) is None  # garbage never rejects a heartbeat
    failed = {"outcome": "failed", "detail": "x" * 999}
    assert await report(failed) == (True, 1)
    assert await report(failed) == (True, 1)
    # The scheduler's sweep of unknown alerts leaves it alone.
    await alerts.tick(db_session, datetime.now(UTC))
    await db_session.commit()
    assert await report(failed) == (True, 1)
    assert await report({"outcome": "waiting"}) == (False, 1)
    assert await report({"outcome": "expired", "detail": "3 天"}) == (True, 2)


async def test_a_node_with_more_than_32_free_slots_still_claims_work(
    client, db_session, app, db_engine
):
    """旧节点有多少空位报多少（config.json 可以改到 32 以上），在跑的也可能超过 64 个。"""
    _, body, headers = await enrollment(client, db_session)
    async with _caller(app, db_engine, uuid.UUID(body["node_id"])) as caller:
        pending = asyncio.create_task(caller.get("/health"))
        try:
            commands = []
            while not commands:
                answer = await client.post(
                    "/api/runtime/poll",
                    headers=headers,
                    json={"slots": 40, "running": [str(uuid.uuid4()) for _ in range(70)]},
                )
                assert answer.status_code == 200, answer.text
                commands = answer.json()["data"]["commands"]
            assert commands[0]["path"] == "/health"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_heartbeat_drops_surplus_models_instead_of_the_whole_node(client, db_session):
    _, body, headers = await enrollment(client, db_session)
    names = [f"m-{n}" for n in range(101)]
    beat = {
        "claude": {},
        "codex": {},
        "opencode": {"installed": True, "models": ["x" * 151, "", "m-0", *names]},
        "version": "test",
        "service_status": "foreground",
        "protocol": 2,
        "max_concurrent": 300,
    }
    answer = await client.post("/api/runtime/heartbeat", headers=headers, json=beat)
    assert answer.status_code == 200, answer.text
    nodes = (await client.get("/api/admin/runtime-nodes")).json()["data"]
    row = next(n for n in nodes if n["id"] == body["node_id"])
    assert row["online"] and row["max_concurrent"] == 256
    assert row["capabilities"]["opencode"]["models"] == names[:100]
