"""节点调用的收尾与保护：停用、排空、过期清理、回传上限、探活时间、受管技能领取出错。"""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, text

from coreman.core.assistants import managed_skills
from coreman.core.db.models import RelayServer, RuntimeCall, RuntimeChunk
from coreman.core.db.session import make_session_factory
from coreman.core.relay.observations import HealthObservation, save_health
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import (
    CHUNK_SIZE,
    MAX_RESPONSE,
    SANDBOX_EXTENSION,
    TOTAL_TIMEOUT_EXTENSION,
    ReverseStream,
    ReverseTransport,
    now,
)
from runtime_daemon.daemon import Daemon
from tests.api.test_runtime_node_access import (
    BEAT,
    chunk_count,
    claimed,
    frame,
    poll,
    push,
    put_call,
    stored,
    until,
)
from tests.api.test_runtime_nodes import enrollment, poll_command

CHAT = {TOTAL_TIMEOUT_EXTENSION: 3600.0}


@pytest.fixture
def notifications_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底轮询拉长到 30 秒：用例里 5 秒内的唤醒只可能来自通知。"""
    monkeypatch.setattr(transport, "FALLBACK_POLL_SECONDS", 30.0)


def reverse(app, db_engine, node_id: uuid.UUID) -> ReverseTransport:
    return ReverseTransport(
        node_id, "claude", factory=make_session_factory(db_engine), cipher=app.state.cipher
    )


def calling(app, db_engine, node_id: uuid.UUID) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=reverse(app, db_engine, node_id), base_url="http://node/claude", timeout=20
    )


async def call_in(db_session, node_id: uuid.UUID, status: str) -> RuntimeCall:
    """等到该节点有一条处于某状态的调用。"""

    async def find() -> RuntimeCall | None:
        return await db_session.scalar(
            select(RuntimeCall)
            .where(RuntimeCall.node_id == node_id, RuntimeCall.status == status)
            .execution_options(populate_existing=True)
        )

    return await until(find)


def refusal(response: httpx.Response) -> tuple[int, str | None]:
    return response.status_code, response.json().get("message")


async def set_node(client, node_id: uuid.UUID, **changes: object) -> None:
    response = await client.patch(f"/api/admin/runtime-nodes/{node_id}", json=changes)
    assert response.status_code == 200, response.text


async def test_disabling_a_node_fails_its_running_and_queued_calls_at_once(
    client, db_session, app, db_engine, notifications_only
):
    _, elsewhere, _ = await enrollment(client, db_session)
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    unrelated = await put_call(db_session, app, uuid.UUID(elsewhere["node_id"]))
    finished = await put_call(db_session, app, node_id, status="done")
    async with calling(app, db_engine, node_id) as caller:
        chats = [asyncio.create_task(caller.post("/v1/chat/completions", extensions=CHAT))]
        running = (await poll_command(client, headers))["id"]
        chats.append(asyncio.create_task(caller.post("/v1/chat/completions", extensions=CHAT)))
        queued = str((await call_in(db_session, node_id, "queued")).id)
        await set_node(client, node_id, is_active=False)
        # 两个调用方都马上收到错误，不用等到读超时。
        results = await asyncio.wait_for(asyncio.gather(*chats, return_exceptions=True), 5)
        assert [type(result) for result in results] == [httpx.ConnectError] * 2, results
    for call in (running, queued):
        row = await stored(db_session, call)
        assert (row.status, row.request_enc) == ("cancelled", "")
    # 别的节点上的对话、这台已经答完的调用都不受影响。
    assert (await stored(db_session, unrelated)).status == "queued"
    assert (await stored(db_session, finished)).status == "done"


async def test_disabling_a_node_tells_its_waiting_poll_what_to_stop(
    client, db_session, app, notifications_only
):
    """停用后节点的下一次轮询就过不了鉴权：正挂着的这次是叫它停下的唯一机会。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    running = await put_call(db_session, app, node_id, status="running")
    waiting = asyncio.create_task(poll(client, headers, running=[running], slots=1, wait=20))

    async def listening() -> bool:
        return str(node_id) in transport._NODES.waiters

    await until(listening)
    await set_node(client, node_id, is_active=False)
    result = await asyncio.wait_for(waiting, 5)
    assert (result["cancelled"], result["commands"], result["draining"]) == ([running], [], True)
    refused = await client.post("/api/runtime/poll", headers=headers, json={"running": [running]})
    assert refused.status_code == 401


async def test_a_draining_node_leaves_already_queued_chats_alone(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    waiting = await put_call(db_session, app, node_id)
    await set_node(client, node_id, draining=True)
    result = await poll(client, headers, slots=4)
    assert (result["commands"], result["draining"]) == ([], True)
    assert (await stored(db_session, waiting)).status == "queued"
    await set_node(client, node_id, draining=False)
    assert claimed(await poll(client, headers, slots=4)) == {waiting}


async def test_heartbeat_deletes_expired_calls_with_their_answers(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    _, gone, _ = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    # 不再上线的节点自己发不了心跳，它没跑完的过期调用由别的节点顺手清掉。
    await put_call(
        db_session, app, uuid.UUID(gone["node_id"]), deadline=now() - timedelta(seconds=1)
    )
    expired = await put_call(
        db_session, app, node_id, status="done", deadline=now() - timedelta(seconds=1)
    )
    recent = await put_call(
        db_session, app, node_id, status="done", deadline=now() + timedelta(minutes=5)
    )
    for call in (expired, recent):
        db_session.add(RuntimeChunk(call_id=uuid.UUID(call), seq=0, data_enc="enc:v2:unread"))
    await db_session.commit()
    beat = await client.post("/api/runtime/heartbeat", headers=headers, json=BEAT)
    assert beat.status_code == 200, beat.text
    assert list(await db_session.scalars(select(RuntimeCall.id))) == [uuid.UUID(recent)]
    assert await chunk_count(db_session, expired) == 0
    assert await chunk_count(db_session, recent) == 1


async def test_malformed_or_oversized_answers_are_refused_without_being_stored(
    client, db_session, app
):
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    call = await put_call(
        db_session, app, node_id, status="running", response_bytes=MAX_RESPONSE - 1
    )
    fresh = await put_call(db_session, app, node_id, status="running")
    for target, sent, status, message in (
        (fresh, {"seq": 0, "data": "!!!!", "status_code": 200}, 422, "响应编码无效"),
        # 编码后的长度上限取整放宽了几个字节，解码后还要再量一次。
        (fresh, frame(0, b"x" * (CHUNK_SIZE + 1), status_code=200), 413, "运行时响应过大"),
        (call, frame(0, b"xy", status_code=200), 413, "运行时响应过大"),
    ):
        refused = await push(client, headers, target, sent)
        assert refusal(refused) == (status, message)
        row = await stored(db_session, target)
        assert (row.next_seq, row.status_code, row.status) == (0, None, "running")
        assert await chunk_count(db_session, target) == 0
    # 刚好到上限的照收。
    for target, data in ((fresh, b"x" * CHUNK_SIZE), (call, b"x")):
        accepted = await push(client, headers, target, frame(0, data, status_code=200))
        assert accepted.status_code == 200, accepted.text
    # 收下的计入累计，再多一个字节就不收。
    assert refusal(await push(client, headers, call, frame(1, b"z"))) == (413, "运行时响应过大")


async def test_answers_wait_while_the_reader_is_behind(client, db_session, app, db_engine):
    """没读走的分片到 128 块就先不收，节点稍后重发；读走一批之后照常收下。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    call = await put_call(db_session, app, node_id, status="running")
    for start in (0, 64):
        batch = {"frames": [frame(start + i, b"x", status_code=200) for i in range(64)]}
        accepted = await push(client, headers, call, batch)
        assert accepted.status_code == 200, accepted.text
    blocked = await push(client, headers, call, frame(128, b"y"))
    assert refusal(blocked) == (429, "等待响应消费者")
    assert (await stored(db_session, call)).next_seq == 128
    assert await chunk_count(db_session, call) == 128
    # 只拦这一条：别的对话照收；这条里不带正文的帧也照收，不占积压。
    other = await put_call(db_session, app, node_id, status="running")
    assert (await push(client, headers, other, frame(0, b"x", status_code=200))).status_code == 200
    assert (await push(client, headers, call, frame(128))).status_code == 200
    request = httpx.Request("GET", "http://node/claude/")
    stream = ReverseStream(reverse(app, db_engine, node_id), uuid.UUID(call), request, 10)
    try:
        _, data = await stream.read_batch()
        assert data and set(data) == {b"x"}
        assert (await push(client, headers, call, frame(129, b"y"))).status_code == 200
    finally:
        transport.unsubscribe_call(uuid.UUID(call), stream.wake)


async def test_the_status_code_cannot_change_halfway_through_an_answer(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    call = await put_call(db_session, app, uuid.UUID(body["node_id"]), status="running")
    first = await push(client, headers, call, frame(0, b"a", status_code=200))
    assert first.status_code == 200, first.text
    changed = await push(client, headers, call, frame(1, b"b", status_code=500))
    assert refusal(changed) == (409, "响应头已经提交")
    row = await stored(db_session, call)
    assert (row.status_code, row.next_seq) == (200, 1)
    same = await push(client, headers, call, frame(1, b"b", status_code=200))
    assert same.status_code == 200, same.text


async def test_heartbeat_hands_back_the_last_real_conversation_of_each_backend(client, db_session):
    """刚有真实对话成功过，节点就不必再让模型回一句话来探活：时间与席位要交到节点手里。"""
    _, body, headers = await enrollment(client, db_session)
    _, elsewhere, _ = await enrollment(client, db_session)
    observed, seat = now() - timedelta(minutes=1), "0123456789ab"
    for node, provider in ((body, "claude"), (elsewhere, "codex")):
        relay_id = await db_session.scalar(
            select(RelayServer.id).where(
                RelayServer.runtime_node_id == uuid.UUID(node["node_id"]),
                RelayServer.model_provider == provider,
            )
        )
        observation = HealthObservation(
            status="healthy", check_kind="conversation", observed_at=observed, seat_id=seat
        )
        await save_health(db_session, relay_id, observation)
    await db_session.commit()
    beat = await client.post("/api/runtime/heartbeat", headers=headers, json=BEAT)
    assert beat.status_code == 200, beat.text
    activity = beat.json()["data"]["model_activity"]
    # 只有这台节点自己的、有过真实对话的 AI；别的节点的不混进来。
    assert activity == {"claude": {"observed_at": observed.isoformat(), "seat_id": seat}}
    # 直接交给节点的处理函数：格式对不上时它会整条忽略，照旧定时探活。
    agent = SimpleNamespace()
    node = SimpleNamespace(
        agents={"claude": agent}, seats=SimpleNamespace(active=lambda provider: seat)
    )
    Daemon.apply_model_activity(node, activity)
    assert agent.last_model_check == pytest.approx(observed.timestamp(), abs=1e-3, rel=0)


@pytest.mark.parametrize("fault", ["malformed", "database"])
async def test_a_failing_skill_claim_ends_only_that_call(
    client, db_session, app, db_engine, monkeypatch, notifications_only, fault
):
    """领受管技能时出错：这条调用马上判失败，同一轮里的普通对话照常领走，下一轮不再撞上它。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    capable = {**BEAT, "claude": {"installed": True, "assistant_sandbox_v1": True}}
    beat = await client.post("/api/runtime/heartbeat", headers=headers, json=capable)
    assert beat.status_code == 200, beat.text
    if fault == "database":

        async def broken(session, *_: object) -> None:
            await session.execute(text("SELECT 1 / 0"))

        monkeypatch.setattr(managed_skills, "claim", broken)
    async with calling(app, db_engine, node_id) as caller:
        # 请求里缺字段：真的领取函数读到这里就会抛异常。
        skill = asyncio.create_task(
            caller.post(
                "/assistant-skill-run", json={}, extensions={**CHAT, SANDBOX_EXTENSION: True}
            )
        )
        failing = str((await call_in(db_session, node_id, "queued")).id)
        chat = await put_call(db_session, app, node_id)
        assert claimed(await poll(client, headers, slots=4)) == {chat}
        with pytest.raises(httpx.ConnectError, match="execution_failed"):
            await asyncio.wait_for(skill, 5)
    row = await stored(db_session, failing)
    assert (row.status, row.error, row.request_enc) == ("failed", "execution_failed", "")
    assert (await stored(db_session, chat)).status == "running"
    assert claimed(await poll(client, headers, slots=4)) == set()
