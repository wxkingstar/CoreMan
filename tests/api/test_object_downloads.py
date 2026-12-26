"""签名附件下载：大文件完整返回；过期的链接和附件打不开；存储出故障时给出明确的错误。"""

from __future__ import annotations

import io

import pytest
from sqlalchemy import delete, update

from coreman.core.db.models import StoredObject
from coreman.core.object_store import LocalObjectStore, object_store
from coreman.core.s3_store import S3ObjectStore
from coreman.core.systems_catalog import uploads
from coreman.core.timeutils import utcnow
from tests.api.test_s3_store import FakeS3, config

SMALL = b"private-attachment"
# 200KB、每行都不同：漏掉、重复或颠倒任何一段都看得出来。
LARGE = b"".join(b"%07d\n" % n for n in range(25600))


class Storage(FakeS3):
    """可以出故障的对象存储。"""

    down = False
    # 声明的长度；None 表示照实声明。
    declared: int | None = None

    def get_object(self, **args):
        if self.down:
            raise ConnectionError("storage unreachable")
        value = self.files[args["Key"]]["body"]
        length = len(value) if self.declared is None else self.declared
        return {"Body": io.BytesIO(value), "ContentLength": length}


@pytest.fixture
def cfg(app, api_settings, tmp_path):
    """本地存储落在临时目录；用 `s3` fixture 的用例再换成对象存储。"""
    app.state.settings = api_settings.model_copy(update={"object_storage_root": str(tmp_path)})
    return app.state.settings


@pytest.fixture
def s3(app, cfg, monkeypatch) -> Storage:
    app.state.settings = config(cfg).model_copy(update={"object_storage": "s3"})
    fake = Storage()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: fake)
    return fake


async def _stored(app, db_session, content: bytes) -> tuple[LocalObjectStore, StoredObject]:
    async def source():
        yield content

    store = object_store(app.state.settings)
    row = await store.put(
        db_session, source(), filename="报表.csv", content_type="text/csv", now=utcnow()
    )
    await db_session.commit()
    return store, row


async def test_a_large_file_comes_back_whole(client, app, db_session, s3):
    store, row = await _stored(app, db_session, LARGE)
    link = store.url(row)
    response = await client.get(link)
    assert response.status_code == 200, response.text
    assert response.content == LARGE
    # 不压缩传输时带着总长度：下载方靠它发现文件没收全。
    plain = await client.get(link, headers={"Accept-Encoding": "identity"})
    assert plain.headers["content-length"] == str(len(LARGE))
    assert plain.content == LARGE


async def test_a_link_stops_working_after_its_time(client, app, db_session, cfg):
    store, row = await _stored(app, db_session, SMALL)
    assert (await client.get(store.url(row))).content == SMALL
    # 附件本身还在保留期里，签名也对，只是链接自己的时间过了。
    past = int(utcnow().timestamp()) - 1
    expired = await client.get(
        f"/api/objects/{row.id}", params={"expires": past, "signature": store.token(row.id, past)}
    )
    assert expired.status_code == 403 and "已过期" in expired.json()["message"]


@pytest.mark.parametrize("gone", ["expired", "deleted"])
async def test_an_old_link_does_not_open_a_file_that_is_gone(client, app, db_session, cfg, gone):
    store, row = await _stored(app, db_session, SMALL)
    link = store.url(row)
    assert (await client.get(link)).content == SMALL
    # 链接还在有效期里；附件的保留期提前结束（文件还没被清理），或记录已经删掉。
    mine = StoredObject.id == row.id
    if gone == "expired":
        await db_session.execute(update(StoredObject).where(mine).values(expires_at=utcnow()))
    else:
        await db_session.execute(delete(StoredObject).where(mine))
    await db_session.commit()
    refused = await client.get(link)
    assert refused.status_code == 404 and "附件不存在或已过期" in refused.json()["message"]


async def test_a_local_file_missing_from_disk_is_not_found(client, app, db_session, cfg):
    store, row = await _stored(app, db_session, SMALL)
    store.path(row.id).unlink()
    missing = await client.get(store.url(row))
    assert missing.status_code == 404 and "附件文件不存在" in missing.json()["message"]


async def test_storage_outage_is_reported_as_bad_gateway(client, app, db_session, s3):
    store, row = await _stored(app, db_session, SMALL)
    s3.down = True
    failed = await client.get(store.url(row))
    assert failed.status_code == 502 and "附件存储暂时不可用" in failed.json()["message"]
    assert "unreachable" not in failed.text


async def test_a_replaced_file_of_another_size_is_not_served(client, app, db_session, s3):
    store, row = await _stored(app, db_session, SMALL)
    s3.files[store.object_key(row)]["body"] = SMALL[:-3]
    failed = await client.get(store.url(row))
    assert failed.status_code == 502 and "附件存储暂时不可用" in failed.json()["message"]


@pytest.mark.parametrize(
    "content", [LARGE[:-8], LARGE + b"0025600\n"], ids=["truncated", "too long"]
)
async def test_a_file_that_does_not_match_its_record_is_never_passed_on(
    app, db_session, s3, content
):
    """存储声明的长度没错、实际内容却对不上：转交给业务系统时要报错，不能当成完整的文件。"""
    store, row = await _stored(app, db_session, LARGE)
    assert await uploads.read(app.state.settings, row) == LARGE
    s3.files[store.object_key(row)]["body"] = content
    s3.declared = len(LARGE)
    with pytest.raises(ValueError):
        await uploads.read(app.state.settings, row)
