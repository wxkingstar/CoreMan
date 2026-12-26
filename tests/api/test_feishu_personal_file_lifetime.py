"""个人文件的中转：链接半小时、文件一小时后失效；文件放在对象存储时照样原样发出去。

下载链接不用登录就能打开，又会留在对话记录里，所以链接与文件各有各的期限，任一到期都取不到。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import StoredObject
from coreman.core.feishu_personal import files
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from tests.api.test_feishu_personal import URL, rpc, value
from tests.api.test_feishu_personal_files import FEISHU, _path, owner  # noqa: F401
from tests.api.test_s3_store import FakeS3, config

SEND = {"receive_id": "oc_team", "receive_id_type": "chat_id", "uuid": "file-1"}


def later(monkeypatch: Any, minutes: int) -> None:
    """只拨快判断链接的时钟；文件自己的期限另看库里的记录。"""
    monkeypatch.setattr(files, "utcnow", lambda: utcnow() + timedelta(minutes=minutes))


async def fetched(client: Any, auth: dict[str, str]) -> str:
    """把群里的一个附件取到平台，返回给员工的下载链接。"""
    with respx.mock as mock:
        mock.get(f"{FEISHU}/im/v1/messages/om_1/resources/fk_1").mock(
            return_value=httpx.Response(200, content=b"quarterly numbers")
        )
        asked = rpc("feishu_download_message_file", {"message_id": "om_1", "file_key": "fk_1"})
        out = value(await client.post(URL, headers=auth, json=asked))
    return _path(out["download_url"])


async def prepared(client: Any, auth: dict[str, str]) -> str:
    asked = rpc("feishu_prepare_upload", {"filename": "方案.pdf"})
    return _path(value(await client.post(URL, headers=auth, json=asked))["upload_url"])


async def send(client: Any, auth: dict[str, str], upload_id: str) -> dict[str, Any]:
    asked = rpc("feishu_send_file", {**SEND, "upload_id": upload_id})
    return value(await client.post(URL, headers=auth, json=asked))


def accepts(mock: Any) -> Any:
    """飞书收下文件并发出消息；返回收文件的那个接口。"""
    mock.post(f"{FEISHU}/im/v1/messages").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_9"}})
    )
    return mock.post(f"{FEISHU}/im/v1/files").mock(
        return_value=httpx.Response(200, json={"code": 0, "data": {"file_key": "file_9"}})
    )


async def the_file(session: Any) -> StoredObject:
    query = select(StoredObject).execution_options(populate_existing=True)
    return (await session.scalars(query)).one()


async def test_a_download_link_stops_working_after_half_an_hour(
    client,
    owner,  # noqa: F811
    monkeypatch,
):
    link = await fetched(client, owner[2])
    later(monkeypatch, 29)
    assert (await client.get(link)).content == b"quarterly numbers"
    later(monkeypatch, 31)
    response = await client.get(link)
    assert response.status_code == 404 and b"quarterly" not in response.content


async def test_an_upload_link_stops_working_after_half_an_hour(
    client,
    db_session,
    owner,  # noqa: F811
    monkeypatch,
):
    link = await prepared(client, owner[2])
    later(monkeypatch, 31)
    assert (await client.put(link, content=b"late")).status_code == 404
    assert await db_session.scalar(select(StoredObject.id)) is None
    later(monkeypatch, 29)
    assert (await client.put(link, content=b"in time")).status_code == 200
    assert (await the_file(db_session)).size == len(b"in time")


async def test_a_fetched_file_is_kept_for_an_hour_only(client, db_session, owner):  # noqa: F811
    before = utcnow()
    link = await fetched(client, owner[2])
    row = await the_file(db_session)
    assert before + files.OBJECT_TTL <= row.expires_at <= utcnow() + files.OBJECT_TTL
    assert timedelta(minutes=59) < row.expires_at - before < timedelta(minutes=62)
    # 链接还在有效期内，文件自己到期了（定期清理还没轮到它）。
    row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    response = await client.get(link)
    assert response.status_code == 404 and b"quarterly" not in response.content


async def test_an_upload_is_still_sendable_near_the_end_of_the_hour(
    client,
    owner,  # noqa: F811
    monkeypatch,
):
    """上传编号比链接活得久：传完过了大半个小时才发，照样发得出去。"""
    auth = owner[2]
    stored = (await client.put(await prepared(client, auth), content=b"%PDF-1.4 plan")).json()
    later(monkeypatch, 59)
    with respx.mock as mock:
        uploaded = accepts(mock)
        assert (await send(client, auth, stored["upload_id"]))["message_id"] == "om_9"
    assert b"%PDF-1.4 plan" in uploaded.calls[0].request.content


@pytest.mark.parametrize("expired", ["upload_id", "file"])
async def test_an_upload_can_be_sent_for_an_hour_only(
    client,
    db_session,
    owner,  # noqa: F811
    monkeypatch,
    expired,
):
    auth = owner[2]
    stored = (await client.put(await prepared(client, auth), content=b"%PDF-1.4 plan")).json()
    row = await the_file(db_session)
    if expired == "upload_id":
        row.expires_at = utcnow() + timedelta(days=1)
        later(monkeypatch, 61)
    else:
        row.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    # 飞书那边一个请求都不该收到。
    with respx.mock:
        assert await send(client, auth, stored["upload_id"]) == {"error": "upload_not_found"}


@pytest.mark.parametrize("sent_while", ["on_object_storage", "back_on_local_disk"])
async def test_a_file_kept_in_object_storage_is_sent_whole(
    client,
    app,
    db_session,
    owner,  # noqa: F811
    monkeypatch,
    sent_while,
):
    """部署用对象存储时，发出去的内容与员工上传的逐字节一致（大到要分几块读）。

    传完之后部署改回本地磁盘（存储桶的配置还留着）也一样：文件存在哪里按它自己的记录，不按当前配置。
    """
    bucket = FakeS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: bucket)
    cfg = config(app.state.settings).model_copy(update={"object_storage": "s3"})
    monkeypatch.setattr(app.state, "settings", cfg)
    auth = owner[2]
    content = b"%PDF-1.4 " + bytes(range(256)) * 8192
    stored = (await client.put(await prepared(client, auth), content=content)).json()
    assert (await the_file(db_session)).backend == "s3" and len(bucket.files) == 1
    if sent_while == "back_on_local_disk":
        monkeypatch.setattr(
            app.state, "settings", cfg.model_copy(update={"object_storage": "local"})
        )
    with respx.mock as mock:
        uploaded = accepts(mock)
        assert (await send(client, auth, stored["upload_id"]))["message_id"] == "om_9"
    assert content in uploaded.calls[0].request.content
