"""worker 来不及读时节点要等：等的只是积压的那条回答，同一节点上别的回答照常收。"""

import base64
import json
import uuid
from datetime import timedelta

from sqlalchemy import func, select

from coreman.api.routers.runtime_protocol import MAX_BATCH_FRAMES, MAX_BUFFERED_CHUNKS
from coreman.core.db.models import RuntimeCall, RuntimeChunk
from coreman.core.runtime_nodes.transport import envelope_aad, now
from tests.api.test_runtime_nodes import enrollment


async def test_one_answer_nobody_reads_does_not_hold_up_the_others(client, db_session, app):
    _, body, headers = await enrollment(client, db_session)
    unread, other = uuid.uuid4(), uuid.uuid4()
    for call in (unread, other):
        payload = json.dumps({"method": "POST", "path": "/v1/chat/completions", "body": ""})
        db_session.add(
            RuntimeCall(
                id=call,
                node_id=uuid.UUID(body["node_id"]),
                provider="claude",
                request_enc=app.state.cipher.encrypt(payload, envelope_aad(call)),
                deadline=now() + timedelta(hours=1),
                consumer_at=now(),
            )
        )
    await db_session.commit()
    claimed = await client.post("/api/runtime/poll", headers=headers, json={"slots": 2})
    assert {c["id"] for c in claimed.json()["data"]["commands"]} == {str(unread), str(other)}

    async def push(call: uuid.UUID, first: int, count: int) -> int:
        piece = base64.b64encode(b"x").decode()
        frames = [{"seq": first + i, "data": piece, "status_code": 200} for i in range(count)]
        response = await client.post(
            f"/api/runtime/calls/{call}/frames", headers=headers, json={"frames": frames}
        )
        return response.status_code

    for first in range(0, MAX_BUFFERED_CHUNKS, MAX_BATCH_FRAMES):
        count = min(MAX_BATCH_FRAMES, MAX_BUFFERED_CHUNKS - first)
        assert await push(unread, first, count) == 200
    # 429 节点会稍后重发；换成别的状态码，这条回答就断了。
    assert await push(unread, MAX_BUFFERED_CHUNKS, 1) == 429
    assert await push(other, 0, 1) == 200
    stored = await db_session.execute(
        select(RuntimeChunk.call_id, func.count()).group_by(RuntimeChunk.call_id)
    )
    assert dict(stored.tuples().all()) == {unread: MAX_BUFFERED_CHUNKS, other: 1}
