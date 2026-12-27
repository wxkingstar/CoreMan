"""节点在不在线按心跳算：心跳接着来就在线、收得到消息；断得久了，新消息当场回绝，不去排队。"""

import asyncio
import base64
import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.core.db.models import RuntimeCall, RuntimeNode
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import ChatRequest, RelayClient, RelayError
from coreman.core.relay.sse import TextDelta
from coreman.core.runtime_nodes import transport
from coreman.core.runtime_nodes.transport import NODE_OFFLINE, ReverseTransport
from runtime_daemon.daemon import HEARTBEAT_SECONDS
from tests.api.test_runtime_nodes import enrollment, poll_command
from tests.fakes.fake_relay import DONE, FINISH, _text


class Node:
    """注册好的一个节点，平台上发给它的消息走真实的反向通道。"""

    def __init__(self, client, app, db_engine, body: dict[str, Any], headers: dict[str, str]):
        self.client, self.app, self.headers = client, app, headers
        self.id = uuid.UUID(body["node_id"])
        self.factory = make_session_factory(db_engine)

    async def change(self, **values: Any) -> None:
        async with self.factory() as session:
            await session.execute(
                update(RuntimeNode).where(RuntimeNode.id == self.id).values(**values)
            )
            await session.commit()

    async def shown_online(self) -> bool:
        listed = (await self.client.get("/api/admin/runtime-nodes")).json()["data"]
        return next(row["online"] for row in listed if row["id"] == str(self.id))

    async def beat(self) -> None:
        body = {
            "claude": {},
            "codex": {},
            "version": "test",
            "service_status": "foreground",
            "protocol": 2,
        }
        response = await self.client.post("/api/runtime/heartbeat", headers=self.headers, json=body)
        assert response.status_code == 200, response.text

    async def ask(self) -> str:
        """员工收到一条消息：发给这个节点，返回它的回答。"""
        request = ChatRequest(
            model="demo-model",
            system_prompt="",
            user_content="hello",
            working_dir="/home/ai/projects/demo-bot",
            session_id="session-1",
            backend="claude",
        )
        relay = RelayClient(
            transport=ReverseTransport(
                self.id, "claude", factory=self.factory, cipher=self.app.state.cipher
            )
        )
        try:
            events = [event async for event in relay.chat_stream(request, total_timeout=60)]
        finally:
            await relay.aclose()
        return "".join(event.text for event in events if isinstance(event, TextDelta))

    async def answer(self, text: str) -> None:
        """节点领走排着的消息并答完。"""
        command = await poll_command(self.client, self.headers)
        frame = {
            "seq": 0,
            "status_code": 200,
            "content_type": "text/event-stream",
            "data": base64.b64encode((_text(text) + FINISH + DONE).encode()).decode(),
            "done": True,
        }
        response = await self.client.post(
            f"/api/runtime/calls/{command['id']}/frames", headers=self.headers, json=frame
        )
        assert response.status_code == 200, response.text

    async def gets_messages(self) -> bool:
        asking = asyncio.create_task(self.ask())
        try:
            await self.answer("got it")
            return await asyncio.wait_for(asking, 5) == "got it"
        finally:
            asking.cancel()
            await asyncio.gather(asking, return_exceptions=True)


@pytest.fixture
async def node(client, db_session, app, db_engine) -> Node:
    _, body, headers = await enrollment(client, db_session)
    return Node(client, app, db_engine, body, headers)


async def test_a_heartbeat_puts_a_silent_node_back_online(node):
    """注册时记的时间很快就过期，之后全靠心跳更新：不更新，所有节点都会变成离线。"""
    await node.change(heartbeat_at=transport.now() - timedelta(minutes=10))
    assert await node.shown_online() is False
    await node.beat()
    assert await node.shown_online() is True
    assert await node.gets_messages()


async def test_a_node_that_missed_two_beats_still_gets_messages(node, monkeypatch):
    """节点每隔一段时间才报一次，网络抖一下还会漏：在线窗口要容得下，否则消息时好时坏。"""
    moment = transport.now()
    monkeypatch.setattr(transport, "now", lambda: moment)
    await node.change(heartbeat_at=moment - timedelta(seconds=3 * HEARTBEAT_SECONDS))
    assert await node.shown_online() is True
    assert await node.gets_messages()


@pytest.mark.parametrize(
    "change",
    [{"silent": timedelta(minutes=2)}, {"heartbeat_at": None}, {"is_active": False}, None],
    ids=["silent", "never-reported", "disabled", "removed"],
)
async def test_messages_for_an_unreachable_node_are_refused_at_once(node, monkeypatch, change):
    """提交时就说清楚是节点离线：不留下排队的调用，不让人白等，也不报成连接失败。"""
    monkeypatch.setattr(transport, "NODE_CHECK_SECONDS", 0.05)
    if change is None:
        node.id = uuid.uuid4()
    else:
        values = dict(change)
        if silent := values.pop("silent", None):
            values["heartbeat_at"] = transport.now() - silent
        await node.change(**values)
    with pytest.raises(RelayError) as refused:
        await asyncio.wait_for(node.ask(), 5)
    assert str(refused.value) == f"HTTP 503: {NODE_OFFLINE}"
    assert refused.value.unavailable == NODE_OFFLINE
    async with node.factory() as session:
        assert (await session.scalars(select(RuntimeCall))).all() == []
