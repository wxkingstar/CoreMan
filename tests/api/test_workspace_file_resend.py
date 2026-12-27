"""同一份上传的完成请求还没答复时，节点又发来一次完成或开始：照样答复成功，文件还在。"""

import asyncio
import threading

import pytest
from sqlalchemy import select, text

from coreman.core.db.models import StoredObject
from tests.api.test_workspace_archives import NODE as PARTS
from tests.api.test_workspace_archives import configure, prepare
from tests.api.test_workspace_files import NODE

SHA = "a" * 64


@pytest.mark.parametrize("again", ["complete", "begin"])
async def test_a_request_resent_during_the_merge_keeps_the_file(
    client, app, db_session, monkeypatch, again
):
    _, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    file = {**server, "working_dir": bot.working_dir, "path": "v.mp4"}
    begin = {**file, "kind": "file", "size": 4, "sha256": SHA}
    begun = await client.post(f"{NODE}/begin", json={**begin, "keep": "30d"}, headers=headers)
    assert begun.status_code == 200, begun.text
    complete = f"{PARTS}/{begun.json()['data']['id']}/complete"
    done = {**server, "parts": [{"number": 1, "etag": "xxxx"}], "size": 4, "sha256": SHA}
    merged, release = threading.Event(), threading.Event()
    merge = fake.complete_multipart_upload

    def held(**args):
        result = merge(**args)
        merged.set()
        assert release.wait(10)
        return result

    fake.complete_multipart_upload = held
    jobs = [asyncio.create_task(client.post(complete, json=done, headers=headers))]
    try:
        assert await asyncio.to_thread(merged.wait, 10)
        # 第一次已在对象存储合并、还没提交：第二次等在这份记录的行锁上。
        url, body = (
            (complete, done)
            if again == "complete"
            else (f"{NODE}/begin", {**begin, "keep": "180d"})
        )
        jobs.append(asyncio.create_task(client.post(url, json=body, headers=headers)))
        async with asyncio.timeout(10):
            while not jobs[1].done() and not await db_session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                await db_session.rollback()
                await asyncio.sleep(0.01)
    finally:
        release.set()
        first, second = await asyncio.gather(*jobs)
    assert (first.status_code, second.status_code) == (200, 200), second.text
    if again == "begin":
        data = second.json()["data"]
        assert (data["state"], data["size"], data["sha256"]) == ("ready", 4, SHA)
    shown = await client.post(f"{NODE}/show", json=file, headers=headers)
    assert shown.status_code == 200, shown.text
    assert shown.json()["data"]["keep"] == ("30d" if again == "complete" else "180d")
    assert len(fake.objects) == 1
    # 到期清理按这个版本删对象，不能被后一次请求冲掉。
    stored = (await db_session.scalars(select(StoredObject))).one()
    assert stored.storage_metadata["version_id"] == "v1"
