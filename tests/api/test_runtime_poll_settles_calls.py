"""节点来领取时，平台顺手了结它手上的调用：超过期限的叫停，放弃的记失败，停用的节点不再派活。"""

import asyncio
import base64
import json
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.db import outage
from coreman.core.db.models import RuntimeCall, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import (
    LEASE_REFRESH_SECONDS,
    ReverseTransport,
    envelope_aad,
    notify_node,
    now,
)
from tests.api.test_runtime_nodes import enrollment, poll_command


def call_for(app, node_id: uuid.UUID, path: str = "/v1/chat/completions", **fields) -> RuntimeCall:
    """一条节点的调用，默认提问的人还在等、离期限还早。"""
    call_id = uuid.uuid4()
    payload = json.dumps({"method": "POST", "path": path, "body": ""})
    values = {"deadline": now() + timedelta(hours=1), "consumer_at": now(), **fields}
    return RuntimeCall(
        id=call_id,
        node_id=node_id,
        provider="claude",
        request_enc=app.state.cipher.encrypt(payload, envelope_aad(call_id)),
        **values,
    )


async def poll(client, headers, **body: Any) -> dict[str, Any]:
    response = await client.post("/api/runtime/poll", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def statuses(db_engine) -> dict[uuid.UUID, str]:
    async with make_session_factory(db_engine)() as session:
        rows = await session.execute(select(RuntimeCall.id, RuntimeCall.status))
        return dict(rows.tuples().all())


async def test_a_call_past_its_deadline_is_stopped_on_the_node(client, db_session, app, db_engine):
    """总时限到了、提问那头的进程刚崩溃：租约还没过期也要叫停；没到期限的接着答。"""
    # 续约隔一阵子才写一次，赶上库断开还要更久：这么旧的仍然有人在等。
    oldest = now() - timedelta(seconds=LEASE_REFRESH_SECONDS + outage.WAIT_SECONDS)
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    overdue = call_for(app, node_id, status="running", deadline=now() - timedelta(seconds=1))
    answering = call_for(app, node_id, status="running", consumer_at=oldest)
    db_session.add_all([overdue, answering])
    await db_session.commit()
    told = await poll(client, headers, running=[str(overdue.id), str(answering.id)], slots=0)
    assert told["cancelled"] == [str(overdue.id)]
    assert await statuses(db_engine) == {overdue.id: "cancelled", answering.id: "running"}


async def test_a_finished_answer_survives_being_reported_as_given_up(
    client, db_session, app, db_engine
):
    """最后一帧平台收下了、回执却丢在路上，节点随后失联并报成放弃：答完的回答照样完整交出去。"""
    _, body, headers = await enrollment(client, db_session)
    reverse = ReverseTransport(
        uuid.UUID(body["node_id"]),
        "claude",
        factory=make_session_factory(db_engine),
        cipher=app.state.cipher,
    )

    async def push(seq: int, text: str, **extra: Any) -> None:
        frame = {"seq": seq, "data": base64.b64encode(text.encode()).decode(), **extra}
        path = f"/api/runtime/calls/{command['id']}/frames"
        response = await client.post(path, headers=headers, json=frame)
        assert response.status_code == 200, response.text

    async with httpx.AsyncClient(
        transport=reverse, base_url="http://node/claude", timeout=10
    ) as worker:
        request = worker.build_request("POST", "/v1/chat/completions", json={})
        opening = asyncio.create_task(worker.send(request, stream=True))
        try:
            command = await poll_command(client, headers)
            await push(0, "前半句，", status_code=200)
            response = await asyncio.wait_for(opening, 10)
            await push(1, "后半句。", done=True)
            await poll(client, headers, abandoned=[command["id"]], slots=0)
            answer = await asyncio.wait_for(response.aread(), 10)
        finally:
            opening.cancel()
            await asyncio.gather(opening, return_exceptions=True)
    assert answer.decode() == "前半句，后半句。"
    assert await statuses(db_engine) == {uuid.UUID(command["id"]): "done"}


@pytest.mark.parametrize("draining", [False, True], ids=["in_service", "draining"])
async def test_a_node_disabled_while_waiting_gets_no_more_work(
    client, db_session, app, db_engine, draining: bool
):
    """停用那一刻正好又来了消息：挂着的这次领取只叫停在跑的，两种排着的都不派；先排空再停用也一样。"""
    _, body, headers = await enrollment(client, db_session)
    node_id = uuid.UUID(body["node_id"])
    await db_session.execute(
        update(RuntimeNode).where(RuntimeNode.id == node_id).values(draining=draining)
    )
    running = call_for(app, node_id, status="running")
    db_session.add(running)
    await db_session.commit()
    waiting = asyncio.create_task(
        poll(client, headers, running=[str(running.id)], slots=4, wait=20)
    )
    try:
        deadline = time.monotonic() + 10
        while str(node_id) not in transport._NODES.waiters:
            assert time.monotonic() < deadline and not waiting.done(), "领取没有挂住"
            await asyncio.sleep(0.005)
        message = call_for(app, node_id)
        # 不占槽位的调用在普通调用之前单独领，也要拦住。
        observe = call_for(app, node_id, path="/live/observe", slotless=True)
        async with make_session_factory(db_engine)() as session:
            await session.execute(
                update(RuntimeNode).where(RuntimeNode.id == node_id).values(is_active=False)
            )
            session.add_all([message, observe])
            await notify_node(session, node_id)
            await session.commit()
        result = await asyncio.wait_for(waiting, 10)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
    assert (result["commands"], result["cancelled"]) == ([], [str(running.id)])
    after = await statuses(db_engine)
    assert (after[message.id], after[observe.id]) == ("queued", "queued")
