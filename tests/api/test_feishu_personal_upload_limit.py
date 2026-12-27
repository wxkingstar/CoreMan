"""上传链接的 30 MB 上限：从管道上传时请求不带长度，边收边数，超了就停。"""

import pytest
from sqlalchemy import select

from coreman.core.db.models import StoredObject
from coreman.core.feishu_personal import files
from tests.api.test_feishu_personal import URL, grant, headers, rpc, setup, value


async def piped(*chunks):
    for chunk in chunks:
        yield chunk


@pytest.fixture
async def link(client, app, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    monkeypatch.setattr(files, "UPLOAD_LIMIT", 8)
    bot, user, task = await setup(db_session, app)
    scopes = ["im:message", "im:resource", "drive:file:upload"]
    await grant(
        db_session,
        app,
        bot,
        user,
        authorization_level="all",
        scopes=scopes,
        requested_scopes=scopes,
    )
    prepared = await client.post(
        URL,
        headers=await headers(app, task, user),
        json=rpc("feishu_prepare_upload", {"filename": "a.bin"}),
    )
    return value(prepared)["upload_url"].removeprefix("http://testserver")


async def test_a_piped_upload_over_the_limit_leaves_nothing_behind(
    client, db_session, tmp_path, link
):
    response = await client.put(link, content=piped(b"12345", b"6789"))
    assert "content-length" not in response.request.headers
    assert response.status_code == 413 and response.json()["message"] == "文件超过 30 MB"
    assert (await db_session.scalars(select(StoredObject))).all() == []
    assert list((tmp_path / "objects").iterdir()) == []


async def test_a_piped_upload_at_the_limit_is_kept(client, db_session, link):
    response = await client.put(link, content=piped(b"12345", b"678"))
    assert response.status_code == 200, response.text
    assert response.json()["size"] == 8
    assert (await db_session.scalars(select(StoredObject))).one().size == 8
