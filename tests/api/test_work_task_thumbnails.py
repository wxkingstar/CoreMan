"""任务附件缩略图：OSS 处理参数随请求一起签名；本地存储没有缩略图，页面退回原图。"""

from __future__ import annotations

import httpx
import pytest
from botocore.awsrequest import AWSResponse
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import s3_store
from coreman.core.db.models import StoredObject, WorkTaskAttachment
from coreman.core.s3_store import THUMBNAIL_PROCESS, S3ObjectStore
from tests.api.conftest import login_as
from tests.api.test_work_task_attachments import _task


@pytest.fixture(autouse=True)
def local_store(app: FastAPI, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))


def test_oss_process_is_added_before_signing(api_settings, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cfg = api_settings.model_copy(
        update={
            "s3_endpoint": "https://oss.example.test",
            "s3_bucket": "test-bucket",
            "s3_access_key": SecretStr("synthetic-access-key"),
            "s3_secret_key": SecretStr("synthetic-secret-key"),
        }
    )
    # 缩略图用的共用客户端建好时就带着图片处理参数；下面再注册的探针不能留到别的测试里。
    monkeypatch.setattr(s3_store, "_CLIENTS", {})
    client = S3ObjectStore(cfg)._shared(THUMBNAIL_PROCESS)
    sent: list[tuple[str, str]] = []

    def capture(request, **_):  # type: ignore[no-untyped-def]
        sent.append((request.url, request.headers["Authorization"].decode()))
        return AWSResponse(request.url, 200, {}, None)

    client.meta.events.register("before-send.s3.GetObject", capture)
    client.get_object(Bucket="test-bucket", Key="a.png", VersionId="v1")
    url, auth = sent[0]
    assert url.endswith(
        "?versionId=v1&x-oss-process=image%2Fauto-orient%2C1%2Fresize%2Cm_lfit%2Cw_320%2Ch_320"
        "%2Fformat%2Cwebp%2Fquality%2CQ_75"
    )
    assert auth.startswith("AWS4-HMAC-SHA256")
    # 普通读写用的客户端不带图片处理参数。
    plain = S3ObjectStore(cfg).client()
    plain.meta.events.register("before-send.s3.GetObject", capture)
    plain.get_object(Bucket="test-bucket", Key="a.png")
    assert "x-oss-process" not in sent[1][0]


async def test_thumbnail_is_webp_from_oss_and_local_files_have_none(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = await _task(db_session)
    await login_as(client, db_session, role="member", display_name="王五")
    path = f"/api/admin/work-tasks/{row.code}/attachments"
    up = await client.post(path, files={"file": ("现场.png", b"\x89PNG", "image/png")})
    item = up.json()["data"]["id"]
    local = await client.get(f"{path}/{item}/thumbnail")
    assert local.status_code == 415

    found = await db_session.get(WorkTaskAttachment, item)
    assert found is not None
    stored = await db_session.get(StoredObject, found.object_id)
    assert stored is not None
    stored.backend = "s3"
    await db_session.commit()
    monkeypatch.setattr(app.state.settings, "s3_bucket", "test-bucket")
    monkeypatch.setattr(app.state.settings, "s3_access_key", SecretStr("synthetic-access-key"))
    monkeypatch.setattr(app.state.settings, "s3_secret_key", SecretStr("synthetic-secret-key"))

    async def thumb(self, row):  # type: ignore[no-untyped-def]
        assert row.id == stored.id
        return b"RIFFwebp"

    monkeypatch.setattr(S3ObjectStore, "thumbnail", thumb)
    ok = await client.get(f"{path}/{item}/thumbnail")
    assert ok.status_code == 200 and ok.content == b"RIFFwebp"
    assert ok.headers["content-type"] == "image/webp"
    assert ok.headers["cache-control"] == "private, no-store"

    async def broken(self, row):  # type: ignore[no-untyped-def]
        raise RuntimeError("oss refused")

    monkeypatch.setattr(S3ObjectStore, "thumbnail", broken)
    assert (await client.get(f"{path}/{item}/thumbnail")).status_code == 415
