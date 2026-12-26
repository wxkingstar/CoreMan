"""文件存储：清理不碰还在保留期的文件、按配置选后端、大小上限、分页清理与部分失败、缩略图。"""

from __future__ import annotations

import io
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from botocore.awsrequest import AWSResponse
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import s3_store
from coreman.core.db.models import StoredObject
from coreman.core.object_store import LocalObjectStore, object_store
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_s3_store import FakeS3, config
from tests.api.test_work_task_attachments import _task

KEEP = timedelta(days=30)
WEBP = b"RIFFsmall-webp"


async def chunks(*parts: bytes) -> Any:
    for part in parts:
        yield part


async def _kept(store: LocalObjectStore, session: AsyncSession, now: datetime) -> uuid.UUID:
    """存一份保留 30 天的文件：存下时默认 24 小时到期，业务方再把到期时间往后改。"""
    row = await store.put(
        session, chunks(b"kept"), filename="report.pdf", content_type="application/pdf", now=now
    )
    row.expires_at = now + KEEP
    await session.commit()
    return row.id


async def _ids(session: AsyncSession) -> set[uuid.UUID]:
    return set(await session.scalars(select(StoredObject.id)))


async def test_local_cleanup_keeps_old_files_that_still_have_a_record(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    now = utcnow()
    store = LocalObjectStore(str(tmp_path), b"x" * 32, "https://example.com")
    kept = await _kept(store, db_session, now)
    orphan = store.root / uuid.uuid4().hex
    orphan.write_bytes(b"orphan")
    # 两个文件都是两天前写的，只有一个在库里有记录。
    for path in (store.path(kept), orphan):
        os.utime(path, (now.timestamp() - 2 * 86400,) * 2)
    assert await store.cleanup(db_session, now) == 1
    await db_session.commit()
    assert not orphan.exists()
    assert store.path(kept).read_bytes() == b"kept" and await _ids(db_session) == {kept}


async def test_s3_cleanup_keeps_old_objects_that_still_have_a_record(
    api_settings: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: fake)
    store, now = S3ObjectStore(config(api_settings)), utcnow()
    kept = await _kept(store, db_session, now)
    kept_key, orphan = store.prefix + kept.hex, store.prefix + uuid.uuid4().hex
    fake.files[orphan] = {"body": b"orphan"}
    for item in fake.files.values():
        item["modified"] = now - timedelta(days=2)
    assert await store.cleanup(db_session, now) == 1
    assert fake.deleted == [{"Key": orphan}]
    assert set(fake.files) == {kept_key} and await _ids(db_session) == {kept}


class PagedS3(FakeS3):
    """按页列出（每页 2 个），可以让指定的键删不掉。"""

    def __init__(self) -> None:
        super().__init__()
        self.stuck: set[str] = set()

    def list_objects_v2(self, **args: Any) -> dict[str, Any]:
        keys = sorted(self.files)
        start = int(args.get("ContinuationToken", 0))
        page: dict[str, Any] = {
            "Contents": [
                {"Key": key, "LastModified": self.files[key]["modified"]}
                for key in keys[start : start + 2]
            ]
        }
        if start + 2 < len(keys):
            page["NextContinuationToken"] = str(start + 2)
        return page

    def delete_objects(self, **args: Any) -> dict[str, Any]:
        wanted = args["Delete"]["Objects"]
        done = [item for item in wanted if item["Key"] not in self.stuck]
        for item in done:
            self.files.pop(item["Key"], None)
        failed = [{"Key": i["Key"], "Code": "InternalError"} for i in wanted if i not in done]
        return {"Deleted": done, **({"Errors": failed} if failed else {})}


@pytest.fixture
def paged(monkeypatch: pytest.MonkeyPatch) -> PagedS3:
    fake = PagedS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: fake)
    return fake


def _put(fake: PagedS3, store: S3ObjectStore, first: str, age: timedelta) -> str:
    """直接放一个没有库记录的对象；`first` 是键的开头，决定它排在第几页。"""
    key = store.prefix + first + uuid.uuid4().hex[1:]
    fake.files[key] = {"body": b"x", "modified": utcnow() - age}
    return key


async def test_s3_cleanup_walks_every_page_and_starts_over(
    api_settings: Any, db_session: AsyncSession, paged: PagedS3
) -> None:
    store = S3ObjectStore(config(api_settings))
    old, fresh = timedelta(days=2), timedelta(minutes=5)
    first_page = [_put(paged, store, "0", fresh), _put(paged, store, "1", fresh)]
    second_page = _put(paged, store, "a", old)
    # 一轮扫一页：第一页都是新文件，第二页的旧孤儿由下一轮删掉。
    assert await store.cleanup(db_session, utcnow()) == 0
    assert await store.cleanup(db_session, utcnow()) == 1
    assert second_page not in paged.files
    # 扫到最后一页之后回到开头，后来变旧的也清得掉。
    paged.files[first_page[0]]["modified"] = utcnow() - old
    assert await store.cleanup(db_session, utcnow()) == 1
    assert set(paged.files) == {first_page[1]}


async def test_s3_expired_object_that_fails_to_delete_is_reported_and_retried(
    api_settings: Any, db_session: AsyncSession, paged: PagedS3
) -> None:
    store, now = S3ObjectStore(config(api_settings)), utcnow()
    ids = [
        (
            await store.put(
                db_session, chunks(b"x"), filename="a", content_type="text/plain", now=now
            )
        ).id
        for _ in range(2)
    ]
    await db_session.commit()
    paged.stuck = {store.prefix + ids[0].hex}
    later = now + timedelta(hours=25)
    with pytest.raises(ValueError, match="partially failed"):
        await store.cleanup(db_session, later)
    await db_session.rollback()
    # 记录都还在，下一轮接着删。
    assert await _ids(db_session) == set(ids)
    paged.stuck = set()
    assert await store.cleanup(db_session, later) == 2
    await db_session.commit()
    assert await _ids(db_session) == set() and paged.files == {}


async def test_s3_orphan_that_fails_to_delete_is_reported(
    api_settings: Any, db_session: AsyncSession, paged: PagedS3
) -> None:
    store = S3ObjectStore(config(api_settings))
    orphan = _put(paged, store, "0", timedelta(days=2))
    paged.stuck = {orphan}
    with pytest.raises(ValueError, match="partially failed"):
        await store.cleanup(db_session, utcnow())
    paged.stuck = set()
    assert await store.cleanup(db_session, utcnow()) == 1 and paged.files == {}


async def test_s3_upload_over_the_size_limit_stores_nothing(
    api_settings: Any, db_session: AsyncSession, paged: PagedS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert s3_store.MAX_SIZE == 100 * 1024 * 1024
    monkeypatch.setattr(s3_store, "MAX_SIZE", 6)
    store = S3ObjectStore(config(api_settings))

    async def put(*parts: bytes) -> StoredObject:
        return await store.put(
            db_session, chunks(*parts), filename="a", content_type="text/plain", now=utcnow()
        )

    # 每一块都不大，加起来超了：拒绝，存储和库里都没有留下东西。
    with pytest.raises(ValueError, match="size limit"):
        await put(b"abc", b"def", b"g")
    assert paged.files == {} and await _ids(db_session) == set()
    assert (await put(b"abc", b"def")).size == 6 and len(paged.files) == 1


class Bucket:
    """对象存储的 HTTP 端：真实的 SDK 客户端照常签名，请求在发出之前由这里应答。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.gets: list[str] = []
        self.thumbnail = WEBP
        self.bodies: list[io.BytesIO] = []

    def answer(self, request: Any, **_: Any) -> AWSResponse:
        assert request.headers["Authorization"]
        path, _, query = request.url.partition("?")
        key = path.rsplit("/", 1)[1]
        if request.method == "PUT":
            self.objects[key] = request.body.read()
            empty = SimpleNamespace(stream=lambda: iter([b""]))
            return AWSResponse(request.url, 200, {"x-amz-version-id": "v1"}, empty)
        self.gets.append(query)
        data = self.thumbnail if "x-oss-process=" in query else self.objects[key]
        body = io.BytesIO(data)
        self.bodies.append(body)
        return AWSResponse(request.url, 200, {"content-length": str(len(data))}, body)


@pytest.fixture
def bucket(app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Bucket:
    """整个应用按对象存储配置跑；本地目录也配着，看得出有没有写错地方。"""
    fake = Bucket()
    build = S3ObjectStore._build

    def wired(self: S3ObjectStore, process: str | None) -> Any:
        client = build(self, process)
        client.meta.events.register("before-send.s3", fake.answer)
        return client

    monkeypatch.setattr(s3_store, "_CLIENTS", {})
    monkeypatch.setattr(S3ObjectStore, "_build", wired)
    app.state.settings = config(app.state.settings).model_copy(
        update={
            "object_storage": "s3",
            "object_storage_root": str(tmp_path / "disk"),
            "s3_endpoint": "https://oss.example.com",
        }
    )
    return fake


async def _upload(
    client: httpx.AsyncClient, db_session: AsyncSession, data: bytes = b"\x89PNG-original"
) -> tuple[str, StoredObject]:
    """在任务页上传一张图，返回附件地址和库里的那条文件记录。"""
    task = await _task(db_session)
    await login_as(client, db_session, role="member", display_name="王五")
    path = f"/api/admin/work-tasks/{task.code}/attachments"
    up = await client.post(path, files={"file": ("photo.png", data, "image/png")})
    assert up.status_code in (200, 201), up.text
    stored = (await db_session.scalars(select(StoredObject))).one()
    return f"{path}/{up.json()['data']['id']}", stored


async def test_uploads_go_to_object_storage_when_it_is_configured(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    bucket: Bucket,
    tmp_path: Path,
) -> None:
    path, stored = await _upload(client, db_session)
    assert stored.backend == "s3" and bucket.objects == {stored.id.hex: b"\x89PNG-original"}
    assert not (tmp_path / "disk").exists()
    assert (await client.get(f"{path}/download")).content == b"\x89PNG-original"
    # 之后改回本地存储：已经在桶里的文件照样下载得到。
    app.state.settings = app.state.settings.model_copy(update={"object_storage": "local"})
    assert (await client.get(f"{path}/download")).content == b"\x89PNG-original"


async def test_uploads_stay_on_local_disk_by_default(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    bucket: Bucket,
    tmp_path: Path,
) -> None:
    # 配着对象存储的凭据但没有启用它：照旧写本地。
    app.state.settings = app.state.settings.model_copy(update={"object_storage": "local"})
    path, stored = await _upload(client, db_session)
    assert stored.backend == "local" and bucket.objects == {}
    assert (tmp_path / "disk" / "objects" / stored.id.hex).read_bytes() == b"\x89PNG-original"
    assert (await client.get(f"{path}/download")).content == b"\x89PNG-original"


def test_a_files_own_backend_wins_over_the_configured_one(api_settings: Any) -> None:
    """已有文件按它自己记的后端取：换了配置之后，旧文件仍到原来的地方找。"""
    local = config(api_settings)
    remote = local.model_copy(update={"object_storage": "s3"})
    assert isinstance(object_store(local, "s3"), S3ObjectStore)
    assert not isinstance(object_store(remote, "local"), S3ObjectStore)


async def test_thumbnail_is_fetched_shrunk_from_object_storage(
    client: httpx.AsyncClient, db_session: AsyncSession, bucket: Bucket
) -> None:
    path, _ = await _upload(client, db_session)
    # 刚好等于上限的小图还算正常。
    for data in (WEBP, b"w" * s3_store.THUMBNAIL_MAX):
        bucket.thumbnail = data
        found = await client.get(f"{path}/thumbnail")
        assert found.status_code == 200 and found.content == data
        assert found.headers["content-type"] == "image/webp"
    # 取的是这一版原图、缩过的，读完就把连接还回去。
    assert all("versionId=v1" in q and "x-oss-process=" in q for q in bucket.gets)
    assert len(bucket.bodies) == 2 and all(body.closed for body in bucket.bodies)


async def test_thumbnail_too_large_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, bucket: Bucket
) -> None:
    path, stored = await _upload(client, db_session)
    bucket.thumbnail = b"w" * (s3_store.THUMBNAIL_MAX + 1)
    assert (await client.get(f"{path}/thumbnail")).status_code == 415
    assert len(bucket.gets) == 1 and bucket.bodies[0].closed

    # 原图超过图片处理的上限：不用去取，直接说没有缩略图；刚好等于上限的还能取。
    bucket.thumbnail = WEBP
    stored.size = s3_store.THUMBNAIL_SOURCE_MAX + 1
    await db_session.commit()
    assert (await client.get(f"{path}/thumbnail")).status_code == 415
    assert len(bucket.gets) == 1
    stored.size = s3_store.THUMBNAIL_SOURCE_MAX
    await db_session.commit()
    assert (await client.get(f"{path}/thumbnail")).content == WEBP
