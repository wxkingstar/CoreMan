"""库短暂不可用时，反向通道上在读的响应流不断：等库回来接着读完。

消费者（worker 一侧）经可掐断的代理连库；节点照常写帧（掐断期间节点那边的 503 重发由
runtime_daemon 的单测覆盖）。
"""

from __future__ import annotations

import asyncio
import base64
import uuid

import httpx
from sqlalchemy import select
from structlog.testing import capture_logs

from coreman.core.db import outage
from coreman.core.db.models import RuntimeCall
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.runtime_nodes.transport import ReverseTransport
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.fakes.db_proxy import database_proxy


def _frame(seq: int, data: bytes = b"", **extra: object) -> dict[str, object]:
    return {"seq": seq, "data": base64.b64encode(data).decode(), **extra}


async def _until(predicate, failure: str) -> None:  # type: ignore[no-untyped-def]
    try:
        async with asyncio.timeout(10):
            while not predicate():  # noqa: ASYNC110 条件是列表内容，没有事件可等
                await asyncio.sleep(0.02)
    except TimeoutError:
        raise AssertionError(failure) from None


async def test_stream_keeps_reading_across_a_database_outage(
    client, db_session, app, migrated_database, monkeypatch
):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(outage, "_MAX_DELAY", 0.2)
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    received: list[bytes] = []
    async with database_proxy(migrated_database) as proxy:
        engine = make_engine(proxy.url)
        reverse = ReverseTransport(
            node_id, "claude", factory=make_session_factory(engine), cipher=app.state.cipher
        )
        caller = httpx.AsyncClient(transport=reverse, base_url="http://node/claude", timeout=10)

        async def consume() -> int:
            async with caller.stream("POST", "/v1/chat/completions", json={}) as response:
                async for piece in response.aiter_bytes():
                    received.append(piece)
                return response.status_code

        try:
            with capture_logs() as logs:
                consumer = asyncio.create_task(consume())
                command = await poll_command(client, headers)
                endpoint = f"/api/runtime/calls/{command['id']}/frames"
                first = {"frames": [_frame(0, b"a", status_code=200)]}
                assert (await client.post(endpoint, headers=headers, json=first)).status_code == 200
                await _until(lambda: received == [b"a"], "第一段没有读到")

                await proxy.cut()
                middle = {"frames": [_frame(1, b"b")]}
                assert (
                    await client.post(endpoint, headers=headers, json=middle)
                ).status_code == 200
                await asyncio.sleep(1.5)
                assert not consumer.done() and received == [b"a"]

                await proxy.restore()
                last = {"frames": [_frame(2, b"c", done=True)]}
                assert (await client.post(endpoint, headers=headers, json=last)).status_code == 200
                assert await asyncio.wait_for(consumer, 10) == 200
        finally:
            await caller.aclose()
            await engine.dispose()
    assert b"".join(received) == b"abc"
    waits = [
        entry["event"]
        for entry in logs
        if entry.get("what") == "runtime_stream_read" and entry["event"].startswith("db_")
    ]
    assert waits[0] == "db_unavailable_waiting" and waits[-1] == "db_available_again"
    status = await db_session.scalar(
        select(RuntimeCall.status).where(RuntimeCall.id == uuid.UUID(command["id"]))
    )
    assert status == "done"
