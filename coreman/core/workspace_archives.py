"""交付物转存：节点把员工工作目录里旧的交付物传进平台对象存储，保留 30 天。

节点没有存储凭据，按条目向平台要预签名地址分片直传（`begin` → 每片 `part_url` → `complete`，
出错 `abort`），数据不经平台。每份转存是一条 `StoredObject`（对象名照旧是 `前缀/<编号>`），
上传中 `expires_at` 先给 UPLOAD_EXPIRY，合并完成改成 KEEP 之后，到期由调度器现有的对象清理删掉
对象与记录；`workspace_archives` 随记录级联删除。超过 UPLOAD_WINDOW 还没完成的分片上传由 `sweep`
中止（没合并的分片不在对象列表里，孤儿扫描看不到）。

下载链接是平台地址加签名，有效到对象过期为止，打开后 302 到短时有效的预签名下载地址：人点开就下，
AI 员工用 curl 就能取回，不需要别的凭据。只在配了 S3 存储时可用。
见 docs/features/workspace-cleanup.md。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote, urlencode

from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.config import Settings
from coreman.core.db.models import StoredObject, WorkspaceArchive
from coreman.core.object_store import disk_io
from coreman.core.s3_store import S3ObjectStore

LOG = logging.getLogger(__name__)

# 工作目录根下这些目录里的顶层条目算交付物。
ROOTS = ("outputs", "deliverables", "jobs")
KEEP = timedelta(days=30)
# 分片上传多久没完成算放弃；StoredObject 的临时有效期更长，
# 保证 sweep 先中止上传、再由对象清理删记录。
UPLOAD_WINDOW = timedelta(days=1)
UPLOAD_EXPIRY = timedelta(days=2)
PART_URL_SECONDS = 3600
DOWNLOAD_URL_SECONDS = 600
MAX_PARTS = 10000
MAX_SIZE = 50 * 1024**3
SWEEP_BATCH = 100
LIST_LIMIT = 500


class Disabled(Exception):
    """这个部署没配 S3 存储，不做转存。"""


class Rejected(Exception):
    """节点交上来的结果对不上（分片、大小），这份转存作废。"""


def stores(cfg: Settings) -> tuple[S3ObjectStore, S3ObjectStore]:
    """平台自己用的存储，和签预签名地址用的（S3_PUBLIC_ENDPOINT，没配就是同一个）。"""
    if not (cfg.s3_bucket and cfg.s3_access_key and cfg.s3_secret_key):
        raise Disabled
    try:
        store = S3ObjectStore(cfg)
        public = (
            S3ObjectStore(cfg.model_copy(update={"s3_endpoint": cfg.s3_public_endpoint}))
            if cfg.s3_public_endpoint
            else store
        )
    except ValueError as exc:
        LOG.warning("workspace archive storage misconfigured: %s", exc)
        raise Disabled from exc
    return store, public


def entry_path(value: str) -> str:
    """`outputs/<名字>` 这样的两段相对路径；别的一律拒绝。"""
    if "\x00" in value or "\\" in value:
        raise ValueError("invalid path")
    path = PurePosixPath(value)
    if path.is_absolute() or len(path.parts) != 2 or str(path) != value:
        raise ValueError("invalid path")
    root, name = path.parts
    if root not in ROOTS or name in (".", "..") or len(name.encode()) > 255:
        raise ValueError("invalid path")
    return value


def object_name(store: S3ObjectStore, identity: uuid.UUID) -> str:
    return store.prefix + identity.hex


async def begin(
    session: AsyncSession,
    cfg: Settings,
    *,
    bot_id: uuid.UUID,
    path: str,
    kind: str,
    now: datetime,
    purpose: str = "archive",
    metadata: dict[str, Any] | None = None,
) -> WorkspaceArchive:
    """发起分片上传并建记录；调用方负责提交。metadata 随对象记录存着，合并完成后仍在。"""
    store, _ = stores(cfg)
    identity = uuid.uuid4()
    key = object_name(store, identity)

    def start() -> str:
        client = store.client()
        result = client.create_multipart_upload(
            Bucket=store.bucket, Key=key, ContentType="application/octet-stream"
        )
        return str(result["UploadId"])

    upload_id = await disk_io(start)
    name = PurePosixPath(path).name
    session.add(
        StoredObject(
            id=identity,
            backend="s3",
            filename=(name + ".tar" if kind == "tar" else name)[:200],
            content_type="application/x-tar" if kind == "tar" else "application/octet-stream",
            size=0,
            sha256="",
            expires_at=now + UPLOAD_EXPIRY,
            storage_metadata={**(metadata or {}), "store_id": store.store_id},
        )
    )
    await session.flush()
    archive = WorkspaceArchive(
        id=identity,
        bot_id=bot_id,
        path=path,
        kind=kind,
        purpose=purpose,
        state="uploading",
        upload_id=upload_id,
    )
    session.add(archive)
    await session.flush()
    return archive


def part_url(cfg: Settings, archive: WorkspaceArchive, number: int) -> str:
    store, public = stores(cfg)
    client = public.client()
    return str(
        client.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": store.bucket,
                "Key": object_name(store, archive.id),
                "UploadId": archive.upload_id,
                "PartNumber": number,
            },
            ExpiresIn=PART_URL_SECONDS,
        )
    )


async def complete(
    session: AsyncSession,
    cfg: Settings,
    archive: WorkspaceArchive,
    stored: StoredObject,
    *,
    parts: Sequence[tuple[int, str]],
    size: int,
    sha256: str,
    now: datetime,
    keep: timedelta = KEEP,
) -> None:
    """合并分片并核对大小；对不上抛 Rejected（对象已删，调用方再 abort 删记录）。"""
    if archive.state == "ready":
        if stored.size != size or stored.sha256 != sha256:
            raise Rejected("already completed with different content")
        return
    numbers = [number for number, _ in parts]
    if not parts or numbers != sorted(set(numbers)) or numbers[-1] > MAX_PARTS:
        raise Rejected("invalid parts")
    store, _ = stores(cfg)
    key = object_name(store, archive.id)

    def finish() -> dict[str, Any]:
        client = store.client()
        result: dict[str, Any] = client.complete_multipart_upload(
            Bucket=store.bucket,
            Key=key,
            UploadId=archive.upload_id,
            MultipartUpload={"Parts": [{"PartNumber": n, "ETag": e} for n, e in parts]},
        )
        head = client.head_object(Bucket=store.bucket, Key=key)
        if head.get("ContentLength") != size:
            client.delete_object(Bucket=store.bucket, Key=key)
            raise Rejected("size mismatch")
        return result

    result = await disk_io(finish)
    stored.size = size
    stored.sha256 = sha256
    stored.expires_at = now + keep
    stored.storage_metadata = {
        **stored.storage_metadata,
        "store_id": store.store_id,
        "version_id": result.get("VersionId"),
    }
    archive.state = "ready"
    archive.upload_id = None
    archive.archived_at = now
    await session.flush()


async def abort(
    session: AsyncSession, cfg: Settings, archive: WorkspaceArchive, stored: StoredObject | None
) -> None:
    """作废一份转存：中止分片上传或删掉已合并的对象，再删记录。存储出错时抛出，记录留着重试。"""
    store, _ = stores(cfg)
    key = object_name(store, archive.id)
    upload_id = archive.upload_id
    version = (stored.storage_metadata.get("version_id") if stored is not None else None) or None

    def remove() -> None:
        client = store.client()
        if upload_id:
            try:
                client.abort_multipart_upload(Bucket=store.bucket, Key=key, UploadId=upload_id)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                    raise
        args = {"Bucket": store.bucket, "Key": key}
        if version:
            args["VersionId"] = version
        client.delete_object(**args)

    await disk_io(remove)
    # 先删转存记录再删对象记录：ORM 不知道两者的级联，一起 flush 可能先删对象记录。
    await session.delete(archive)
    await session.flush()
    if stored is not None:
        await session.delete(stored)
        await session.flush()


async def sweep(session: AsyncSession, cfg: Settings, now: datetime) -> int:
    """中止超过 UPLOAD_WINDOW 还没完成的分片上传（节点中途断了、换机了）。"""
    rows = list(
        await session.execute(
            select(WorkspaceArchive, StoredObject)
            .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
            .where(
                WorkspaceArchive.state == "uploading",
                WorkspaceArchive.created_at < now - UPLOAD_WINDOW,
            )
            .order_by(WorkspaceArchive.created_at)
            .limit(SWEEP_BATCH)
            .with_for_update(of=WorkspaceArchive, skip_locked=True)
        )
    )
    count = 0
    for archive, stored in rows:
        try:
            await abort(session, cfg, archive, stored)
        except Exception:  # noqa: BLE001 存储暂时不可用：记录留着，下一轮再试
            LOG.warning("workspace archive sweep failed", exc_info=True)
            continue
        count += 1
    return count


def _signing_key(cfg: Settings) -> bytes:
    return hmac.digest(cfg.master_key_bytes, b"coreman-workspace-archive-link", "sha256")


def _signature(cfg: Settings, identity: uuid.UUID, expires: int) -> str:
    message = f"{identity}:{expires}".encode()
    return hmac.new(_signing_key(cfg), message, hashlib.sha256).hexdigest()


def link(cfg: Settings, identity: uuid.UUID, expires_at: datetime) -> str:
    """有效到对象过期为止的下载链接。"""
    expires = int(expires_at.timestamp())
    params = urlencode({"expires": expires, "signature": _signature(cfg, identity, expires)})
    return f"{cfg.public_base_url.rstrip('/')}/api/workspace-archives/{identity}?{params}"


def valid(cfg: Settings, identity: uuid.UUID, expires: int, signature: str, now: datetime) -> bool:
    return (
        expires > now.timestamp()
        and re.fullmatch(r"[0-9a-f]{64}", signature) is not None
        and hmac.compare_digest(_signature(cfg, identity, expires), signature)
    )


def download_url(cfg: Settings, archive: WorkspaceArchive, stored: StoredObject) -> str:
    store, public = stores(cfg)
    params = {
        "Bucket": store.bucket,
        "Key": object_name(store, archive.id),
        "ResponseContentDisposition": "attachment; filename*=UTF-8''"
        + quote(stored.filename, safe=""),
    }
    if stored.storage_metadata.get("version_id"):
        params["VersionId"] = stored.storage_metadata["version_id"]
    client = public.client()
    return str(
        client.generate_presigned_url("get_object", Params=params, ExpiresIn=DOWNLOAD_URL_SECONDS)
    )


async def listing(
    session: AsyncSession, cfg: Settings, bot_id: uuid.UUID, now: datetime
) -> list[dict[str, Any]]:
    """员工已转存、还没过期的条目，新的在前。"""
    rows = await session.execute(
        select(WorkspaceArchive, StoredObject)
        .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
        .where(
            WorkspaceArchive.bot_id == bot_id,
            WorkspaceArchive.purpose == "archive",
            WorkspaceArchive.state == "ready",
            StoredObject.expires_at > now,
        )
        .order_by(WorkspaceArchive.archived_at.desc())
        .limit(LIST_LIMIT)
    )
    return [
        {
            "id": str(archive.id),
            "path": archive.path,
            "kind": archive.kind,
            "size": stored.size,
            "archived_at": archive.archived_at,
            "expires_at": stored.expires_at,
            "url": link(cfg, archive.id, stored.expires_at),
        }
        for archive, stored in rows
    ]
