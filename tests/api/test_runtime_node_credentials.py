"""节点接口只认本节点自己的令牌：不带令牌、拿别的节点的令牌，领取、心跳、回帧都不放行。"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from coreman.core.db.models import RuntimeCall, RuntimeNode
from coreman.core.runtime_nodes.common import token_digest
from coreman.core.runtime_nodes.transport import now
from tests.api.test_runtime_nodes import enrollment

OTHER_TOKEN = "m" * 43


@pytest.mark.parametrize("credential", ["missing", "another_node"])
async def test_only_the_nodes_own_token_is_accepted(client, db_session, credential):
    _, body, headers = await enrollment(client, db_session)
    _, other, _ = await enrollment(client, db_session)
    neighbour = await db_session.get(RuntimeNode, uuid.UUID(other["node_id"]))
    neighbour.token_hash = token_digest(OTHER_TOKEN)
    call_id = uuid.uuid4()
    db_session.add(
        RuntimeCall(
            id=call_id,
            node_id=uuid.UUID(body["node_id"]),
            provider="claude",
            request_enc="",
            status="running",
            deadline=now() + timedelta(hours=1),
            consumer_at=now(),
        )
    )
    await db_session.commit()
    beat = {"claude": {}, "codex": {}, "version": "test", "service_status": "foreground"}
    # 这张令牌本身有效，只是不属于这个节点。
    theirs = {"X-Runtime-ID": other["node_id"], "Authorization": f"Bearer {OTHER_TOKEN}"}
    accepted = await client.post("/api/runtime/heartbeat", headers=theirs, json=beat)
    assert accepted.status_code == 200, accepted.text

    claimed = {"X-Runtime-ID": body["node_id"]}
    if credential == "another_node":
        claimed["Authorization"] = theirs["Authorization"]
    for path, payload in (
        ("poll", {"slots": 0, "abandoned": [str(call_id)]}),
        ("heartbeat", beat),
        (f"calls/{call_id}/frames", {"seq": 0, "status_code": 200, "done": True}),
    ):
        response = await client.post(f"/api/runtime/{path}", headers=claimed, json=payload)
        assert response.status_code == 401, (path, response.text)
    row = select(RuntimeCall.status, RuntimeCall.next_seq).where(RuntimeCall.id == call_id)
    assert (await db_session.execute(row)).one() == ("running", 0)
    done = {"seq": 0, "status_code": 200, "done": True}
    answered = await client.post(f"/api/runtime/calls/{call_id}/frames", headers=headers, json=done)
    assert answered.status_code == 200, answered.text
