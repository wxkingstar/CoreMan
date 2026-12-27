"""节点接口认人与隔离：令牌校验、只碰自己的调用、安装链接一次性且限时、密钥与正文不留明文。"""

import asyncio
import base64
import json
import logging
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from io import StringIO
from typing import Any

import httpx
import uvicorn
from sqlalchemy import func, select, text
from uvicorn.logging import AccessFormatter

from coreman.core.db.models import RuntimeCall, RuntimeChunk, RuntimeInstallLink, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes.transport import ReverseTransport, envelope_aad, now
from tests.api.conftest import login_as
from tests.api.test_runtime_nodes import enrollment

BEAT = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}


async def until(condition: Callable[[], Awaitable[Any]], seconds: float = 5.0) -> Any:
    """反复查到条件成立为止，返回查到的值；到时仍不成立就判失败。"""
    deadline = time.monotonic() + seconds
    while True:
        if value := await condition():
            return value
        assert time.monotonic() < deadline, "等待的条件一直没有成立"
        await asyncio.sleep(0.01)


async def put_call(
    db_session, app, node_id: uuid.UUID, path: str = "/v1/chat/completions", **fields: Any
) -> str:
    """直接落一条调用（默认排队中、调用方还在等），返回编号。"""
    call_id = uuid.uuid4()
    payload = json.dumps({"method": "POST", "path": path, "body": ""})
    values: dict[str, Any] = {
        "provider": "claude",
        "request_enc": app.state.cipher.encrypt(payload, envelope_aad(call_id)),
        "deadline": now() + timedelta(hours=1),
        "consumer_at": now(),
        **fields,
    }
    db_session.add(RuntimeCall(id=call_id, node_id=node_id, **values))
    await db_session.commit()
    return str(call_id)


async def stored(db_session, call_id: str) -> RuntimeCall | None:
    return await db_session.get(RuntimeCall, uuid.UUID(call_id), populate_existing=True)


async def chunk_count(db_session, call_id: str) -> int:
    return await db_session.scalar(
        select(func.count())
        .select_from(RuntimeChunk)
        .where(RuntimeChunk.call_id == uuid.UUID(call_id))
    )


async def poll(client, headers, **body: Any) -> dict[str, Any]:
    response = await client.post("/api/runtime/poll", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def push(client, headers, call_id: str, body: dict[str, Any]) -> httpx.Response:
    return await client.post(f"/api/runtime/calls/{call_id}/frames", headers=headers, json=body)


def frame(seq: int, data: bytes = b"", **extra: Any) -> dict[str, Any]:
    return {"seq": seq, "data": base64.b64encode(data).decode(), **extra}


def claimed(result: dict[str, Any]) -> set[str]:
    return {command["id"] for command in result["commands"]}


async def test_known_node_id_with_a_wrong_token_is_refused(client, db_session, app):
    """节点编号在管理台就看得到：光有编号、令牌不对，领不到调用、报不了心跳、也回不了帧。"""
    _, body, headers = await enrollment(client, db_session)
    waiting = await put_call(db_session, app, uuid.UUID(body["node_id"]))
    wrong = {**headers, "Authorization": "Bearer " + "x" * 43}
    for path, payload in (
        ("poll", {"slots": 4}),
        ("heartbeat", BEAT),
        (f"calls/{waiting}/frames", frame(0, b"fake", status_code=200, done=True)),
    ):
        response = await client.post(f"/api/runtime/{path}", headers=wrong, json=payload)
        assert response.status_code == 401, (path, response.text)
    # 调用还在队列里，拿对令牌的节点照常领到。
    assert claimed(await poll(client, headers, slots=4)) == {waiting}


async def test_a_node_only_claims_calls_queued_for_itself(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    _, _, other = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    chat = await put_call(db_session, app, node_id)
    live = await put_call(db_session, app, node_id, "/live/close", slotless=True)
    assert claimed(await poll(client, other, slots=4)) == set()
    assert claimed(await poll(client, headers, slots=4)) == {chat, live}


async def test_assistant_calls_are_claimed_and_limited_per_node(client, db_session, app):
    """个人助理的调用同样只由自己的节点领；别的节点跑满了，不占这台的并发上限。"""
    _, body, headers = await enrollment(client, db_session)
    _, other_body, other = await enrollment(client, db_session)
    capable = {**BEAT, "claude": {"installed": True, "assistant_sandbox_v1": True}}
    for node in (headers, other):
        beat = await client.post("/api/runtime/heartbeat", headers=node, json=capable)
        assert beat.status_code == 200, beat.text
    turn = await put_call(db_session, app, uuid.UUID(body["node_id"]), sandbox=True)
    assert claimed(await poll(client, other, slots=4)) == set()
    for _ in range(2):
        await put_call(
            db_session, app, uuid.UUID(other_body["node_id"]), sandbox=True, status="running"
        )
    assert claimed(await poll(client, headers, slots=4)) == {turn}


async def test_a_node_cannot_answer_another_nodes_call(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    _, _, other = await enrollment(client, db_session)
    call = await put_call(db_session, app, uuid.UUID(body["node_id"]), status="running")
    answer = frame(0, b"answer", status_code=200, done=True)
    refused = await push(client, other, call, answer)
    assert refused.status_code == 404, refused.text
    row = await stored(db_session, call)
    assert (row.status, row.next_seq, row.status_code) == ("running", 0, None)
    assert await chunk_count(db_session, call) == 0
    assert (await push(client, headers, call, answer)).status_code == 200


async def test_a_node_cannot_end_another_nodes_calls(client, db_session, app):
    """放弃与租约过期取消都只对自己的调用生效；报告在跑别人的调用时，只叫它自己停下。"""
    _, body, headers = await enrollment(client, db_session)
    _, _, other = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    call = await put_call(db_session, app, node_id, status="running")
    left = await put_call(
        db_session, app, node_id, status="running", consumer_at=now() - timedelta(hours=1)
    )
    result = await poll(client, other, slots=0, abandoned=[call], running=[left])
    assert result["cancelled"] == [left]
    assert (await stored(db_session, call)).status == "running"
    assert (await stored(db_session, left)).status == "running"
    await poll(client, headers, slots=0, abandoned=[call], running=[left])
    assert (await stored(db_session, call)).status == "failed"
    assert (await stored(db_session, left)).status == "cancelled"


async def install_link(client, db_session) -> tuple[uuid.UUID, str]:
    await login_as(client, db_session, role="platform_admin")
    response = await client.post(
        "/api/admin/runtime-nodes/install-links", json={"workspace_root": "/home/ai/projects"}
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    return uuid.UUID(data["id"]), data["url"].split("/install/")[1].split("/")[0]


def enroll_body(token: str, hostname: str = "testhost") -> dict[str, str]:
    return {
        "install_token": token,
        "node_id": str(uuid.uuid4()),
        "node_token": "n" * 43,
        "hostname": hostname,
        "username": "ai",
        "platform": "linux",
        "architecture": "amd64",
        "version": "test",
        "workspace_root": "/home/ai/projects",
    }


async def test_expired_install_link_cannot_enroll_a_node(client, db_session):
    link_id, token = await install_link(client, db_session)
    link = await db_session.get(RuntimeInstallLink, link_id)
    link.expires_at = now() - timedelta(seconds=1)
    await db_session.commit()
    response = await client.post("/api/runtime/enroll", json=enroll_body(token))
    assert response.status_code == 410, response.text
    assert await db_session.scalar(select(func.count()).select_from(RuntimeNode)) == 0
    await db_session.refresh(link)
    assert link.used_at is None


async def test_two_machines_racing_for_one_install_link_leave_one_node(
    client, db_session, db_engine
):
    link_id, token = await install_link(client, db_session)
    bodies = [enroll_body(token, hostname) for hostname in ("first", "second")]
    factory = make_session_factory(db_engine)
    async with factory() as holder, factory() as probe:
        # 先占住链接这一行，等两个注册都停在它上面再放开：两边一定是同时在注册。
        await holder.scalar(
            select(RuntimeInstallLink.id).where(RuntimeInstallLink.id == link_id).with_for_update()
        )

        async def both_waiting() -> bool:
            waiting = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await probe.rollback()
            return waiting == 2

        racing = [
            asyncio.create_task(client.post("/api/runtime/enroll", json=body)) for body in bodies
        ]
        try:
            await until(both_waiting)
        finally:
            await holder.rollback()
            responses = await asyncio.gather(*racing)
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    winner = next(
        body["node_id"]
        for body, response in zip(bodies, responses, strict=True)
        if response.status_code == 200
    )
    nodes = list(await db_session.scalars(select(RuntimeNode.id)))
    assert nodes == [uuid.UUID(winner)]
    link = await db_session.get(RuntimeInstallLink, link_id, populate_existing=True)
    assert link.node_id == uuid.UUID(winner)


async def test_install_token_never_reaches_the_access_log(client, db_session, app):
    """令牌就在安装脚本的网址里。跑真的 uvicorn：访问日志的参数顺序由它定，过滤要对得上。"""
    _, token = await install_link(client, db_session)
    lines = StringIO()
    handler = logging.StreamHandler(lines)
    handler.setFormatter(AccessFormatter('"%(request_line)s" %(status_code)s', use_colors=False))
    access = logging.getLogger("uvicorn.access")
    level = access.level
    access.addHandler(handler)
    access.setLevel(logging.INFO)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None))
    serving = asyncio.create_task(server.serve(sockets=[sock]))

    async def started() -> bool:
        return server.started

    try:
        await until(started)
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        async with httpx.AsyncClient(base_url=base, timeout=10) as machine:
            script = await machine.get(f"/api/runtime/install/{token}/install.sh")
            bundle = await machine.get(f"/api/runtime/install/{token}/linux/amd64/unknown")
            other = await machine.get("/api/runtime/unknown?page=2")
    finally:
        server.should_exit = True
        await serving
        access.removeHandler(handler)
        access.setLevel(level)
    assert (script.status_code, bundle.status_code, other.status_code) == (200, 404, 404)
    assert token not in lines.getvalue()
    assert lines.getvalue().splitlines() == [
        '"GET /api/runtime/install/[REDACTED] HTTP/1.1" 200 OK',
        '"GET /api/runtime/install/[REDACTED] HTTP/1.1" 404 Not Found',
        # 别的路径原样记，不影响排查问题。
        '"GET /api/runtime/unknown?page=2 HTTP/1.1" 404 Not Found',
    ]


async def test_request_and_answer_are_only_stored_encrypted(client, db_session, app, db_engine):
    """密钥与聊天正文经数据库中转：排队的请求、没读走的回答在库里都只有密文。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    question = json.dumps({"env_vars": {"KEY": "private-value"}}).encode()
    answer = "只给提问的人看的回答".encode()

    def readable(blob: str, content: bytes) -> bool:
        encoded = base64.b64encode(content).decode()
        return content.decode() in blob or encoded in blob

    reverse = ReverseTransport(
        node_id, "claude", factory=make_session_factory(db_engine), cipher=app.state.cipher
    )
    async with httpx.AsyncClient(
        transport=reverse, base_url="http://node/claude", timeout=10
    ) as caller:
        request = caller.build_request("POST", "/v1/chat/completions", content=question)
        pending = asyncio.create_task(caller.send(request, stream=True))

        async def queued() -> str | None:
            return await db_session.scalar(
                select(RuntimeCall.request_enc).where(RuntimeCall.node_id == node_id)
            )

        request_enc = await until(queued)
        assert request_enc.startswith("enc:") and not readable(request_enc, question)
        [command] = (await poll(client, headers, slots=1))["commands"]
        assert base64.b64decode(command["body"]) == question

        sent = await push(client, headers, command["id"], frame(0, answer, status_code=200))
        assert sent.status_code == 200, sent.text
        # 拿到响应头、还没开始读正文：分片此刻在库里。
        response = await asyncio.wait_for(pending, 5)
        data_enc = await db_session.scalar(
            select(RuntimeChunk.data_enc).where(RuntimeChunk.call_id == uuid.UUID(command["id"]))
        )
        assert data_enc.startswith("enc:") and not readable(data_enc, answer)
        assert (await push(client, headers, command["id"], frame(1, done=True))).status_code == 200
        assert await asyncio.wait_for(response.aread(), 5) == answer
