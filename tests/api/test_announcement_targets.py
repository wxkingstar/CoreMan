"""公告的目标运行时必须存在；对不存在的公告操作要明说不存在。"""

import uuid

import pytest
from sqlalchemy import select

from coreman.core.db.models import Announcement, RelayServer
from tests.api.conftest import login_as

BASE = "/api/admin/announcements"


def for_relay(relay_id):
    return {"scope": "relay", "relay_server_id": str(relay_id), "content": "今晚维护"}


async def test_announcement_needs_an_existing_runtime(client, db_session):
    await login_as(client, db_session, role="ai_committee")
    refused = await client.post(BASE, json=for_relay(uuid.uuid4()))
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == "目标运行时不存在"
    assert await db_session.scalar(select(Announcement)) is None

    relay = RelayServer(name="r-ann", host="ann.test", clawrelay_port=80, model_provider="claude")
    db_session.add(relay)
    await db_session.commit()
    created = await client.post(BASE, json=for_relay(relay.id))
    assert created.status_code == 201, created.text
    ann_id = created.json()["data"]["id"]
    # 改目标走同一条规则：改错了，原来的目标和正文都不动。
    refused = await client.put(
        f"{BASE}/{ann_id}", json={**for_relay(uuid.uuid4()), "content": "改到别处"}
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["message"] == "目标运行时不存在"
    row = await db_session.scalar(select(Announcement))
    assert (row.relay_server_id, row.content) == (relay.id, "今晚维护")


@pytest.mark.parametrize("action", ["edit", "toggle", "delete"])
async def test_unknown_announcement_is_reported_as_missing(client, db_session, action):
    await login_as(client, db_session, role="ai_committee")
    kept = await client.post(BASE, json={"scope": "global", "content": "保留"})
    assert kept.status_code == 201, kept.text
    url = f"{BASE}/{uuid.uuid4()}"
    if action == "edit":
        response = await client.put(url, json={"scope": "global", "content": "改写"})
    elif action == "toggle":
        response = await client.post(f"{url}/toggle")
    else:
        response = await client.delete(url)
    assert response.status_code == 404, response.text
    assert response.json()["message"] == "公告不存在"
    row = await db_session.scalar(select(Announcement))
    assert (str(row.id), row.content, row.is_active) == (kept.json()["data"]["id"], "保留", True)
