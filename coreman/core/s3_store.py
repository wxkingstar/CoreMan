"""S3 私有对象存储，签名入口保持 CoreMan URL，不把存储凭据交给浏览器。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import boto3
from botocore.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.config import Settings
from coreman.core.db.models import StoredObject
from coreman.core.object_store import LINK_TTL, MAX_SIZE, LocalObjectStore, disk_io
from coreman.core.relay.safe_transport import validate_host


def _content_md5(request: Any, **kwargs: Any) -> None:
    # 阿里云 OSS 的批量删除只认 Content-MD5；新版 boto 只带 CRC32 校验头，OSS 会拒绝。
    body = request.body if isinstance(request.body, bytes) else str(request.body or "").encode()
    request.headers["Content-MD5"] = base64.b64encode(hashlib.md5(body).digest()).decode()


# 阿里云 OSS 图片处理：在 OSS 侧缩成小图再取回，附件缩略图不用拉整张原图。
THUMBNAIL_PROCESS = "image/auto-orient,1/resize,m_lfit,w_320,h_320/format,webp/quality,Q_75"
# OSS 图片处理的原图上限 20MB；缩出来的小图正常几十 KB，超过 2MB 视为异常。
THUMBNAIL_SOURCE_MAX = 20 * 1024 * 1024
THUMBNAIL_MAX = 2 * 1024 * 1024


def _oss_process(value: str) -> Callable[..., None]:
    def add(request: Any, **kwargs: Any) -> None:
        # 要在签名前加进地址，和其他参数一起签；签完再拼上会签名不符。
        separator = "&" if urlsplit(request.url).query else "?"
        request.url += separator + "x-oss-process=" + quote(value, safe="")

    return add


# 本进程共用的 SDK 客户端，按（进程，配置）各建一个。每次操作都新建 Session 和客户端的话，
# 每次都要重新解析 S3 服务模型（几 MB 的字典），而且多在工作线程里分配：glibc 不把这些内存
# 还给系统，接口进程的常驻内存随上传、下载、缩略图的次数一路上涨直到被 OOM 杀掉。客户端是
# 线程安全的，但建好之后再注册事件不是，所以缩略图的图片处理参数用单独一个客户端。
# 按进程区分：客户端的连接不能跨进程共用。
_CLIENTS: dict[tuple[int, str], Any] = {}
_CLIENTS_LOCK = threading.Lock()
# 默认线程池最多 32 个线程，可能同时用同一个客户端；连接池小于它时多出来的连接用完即丢。
MAX_POOL_CONNECTIONS = 32


class S3ObjectStore(LocalObjectStore):
    def __init__(self, cfg: Settings):
        super().__init__(cfg.object_storage_root, cfg.master_key_bytes, cfg.public_base_url)
        if not cfg.s3_bucket or not cfg.s3_access_key or not cfg.s3_secret_key:
            raise ValueError("S3 bucket and explicit credentials are required")
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", cfg.s3_bucket):
            raise ValueError("invalid S3 bucket")
        if not re.fullmatch(r"[A-Za-z0-9/_-]{1,100}", cfg.s3_prefix) or not re.fullmatch(
            r"[a-z0-9-]{1,50}", cfg.s3_region
        ):
            raise ValueError("invalid S3 prefix or region")
        if cfg.s3_endpoint:
            endpoint = urlsplit(cfg.s3_endpoint)
            if (
                endpoint.scheme != "https"
                or not endpoint.hostname
                or endpoint.username
                or endpoint.password
                or endpoint.query
                or endpoint.fragment
                or endpoint.path not in ("", "/")
            ):
                raise ValueError("S3 endpoint must be HTTPS without credentials or path")
            validate_host(endpoint.hostname)
        if not cfg.s3_prefix.strip("/"):
            raise ValueError("S3 prefix must not be empty")
        self.cfg = cfg
        self.bucket = cfg.s3_bucket
        self.prefix = cfg.s3_prefix.strip("/") + "/"
        self.store_id = hashlib.sha256(
            json.dumps([cfg.s3_endpoint, cfg.s3_region, cfg.s3_bucket, self.prefix]).encode()
        ).hexdigest()
        self._cursor: str | None = None

    def client(self) -> Any:
        """本进程共用的客户端：线程安全，调用方不要关闭它，也不要再往上注册事件。"""
        return self._shared(None)

    def _shared(self, process: str | None) -> Any:
        assert self.cfg.s3_access_key and self.cfg.s3_secret_key
        settings = [
            self.cfg.s3_endpoint,
            self.cfg.s3_region,
            self.cfg.s3_addressing,
            self.cfg.s3_access_key.get_secret_value(),
            self.cfg.s3_secret_key.get_secret_value(),
            self.cfg.s3_session_token.get_secret_value() if self.cfg.s3_session_token else None,
            process,
        ]
        key = (os.getpid(), hashlib.sha256(json.dumps(settings).encode()).hexdigest())
        client = _CLIENTS.get(key)
        if client is None:
            with _CLIENTS_LOCK:
                client = _CLIENTS.get(key)
                if client is None:
                    client = _CLIENTS[key] = self._build(process)
        return client

    def _build(self, process: str | None) -> Any:
        # 使用独立 SDK session，显式凭据，不尝试机器元数据凭据链；不继承代理。
        assert self.cfg.s3_access_key and self.cfg.s3_secret_key
        client = boto3.session.Session().client(
            "s3",
            endpoint_url=self.cfg.s3_endpoint,
            region_name=self.cfg.s3_region,
            aws_access_key_id=self.cfg.s3_access_key.get_secret_value(),
            aws_secret_access_key=self.cfg.s3_secret_key.get_secret_value(),
            aws_session_token=self.cfg.s3_session_token.get_secret_value()
            if self.cfg.s3_session_token
            else None,
            config=Config(
                signature_version="s3v4",
                ignore_configured_endpoint_urls=True,
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                connect_timeout=5,
                read_timeout=30,
                retries={"total_max_attempts": 2, "mode": "standard"},
                proxies={},
                max_pool_connections=MAX_POOL_CONNECTIONS,
                s3={"addressing_style": self.cfg.s3_addressing},
            ),
        )
        client.meta.events.register("before-sign.s3.DeleteObjects", _content_md5)
        if process is not None:
            client.meta.events.register("before-sign.s3.GetObject", _oss_process(process))
        return client

    def object_key(self, row: StoredObject) -> str:
        if row.backend != "s3" or row.storage_metadata.get("store_id") != self.store_id:
            raise ValueError("object storage configuration changed")
        return self.prefix + row.id.hex

    async def put(
        self,
        session: AsyncSession,
        source: AsyncIterator[bytes],
        *,
        filename: str,
        content_type: str,
        now: datetime,
    ) -> StoredObject:
        identity = uuid.uuid4()
        digest = hashlib.sha256()
        md5 = hashlib.md5(usedforsecurity=False)
        size = 0
        with tempfile.TemporaryFile(mode="w+b") as output:
            async for chunk in source:
                size += len(chunk)
                if size > MAX_SIZE:
                    raise ValueError("object size limit")
                await disk_io(partial(output.write, chunk))
                digest.update(chunk)
                md5.update(chunk)
            await disk_io(partial(output.seek, 0))

            def upload() -> dict[str, Any]:
                client = self.client()
                result: dict[str, Any] = client.put_object(
                    Bucket=self.bucket,
                    Key=self.prefix + identity.hex,
                    Body=output,
                    ContentLength=size,
                    ContentMD5=base64.b64encode(md5.digest()).decode(),
                    ContentType="application/octet-stream",
                    # 元数据键会成为签名里的 x-amz-meta-* 请求头；阿里云 OSS 丢弃带下划线
                    # 的请求头，签名对不上（SignatureDoesNotMatch），所以只用连字符。
                    Metadata={"coreman-expires-at": str(int(now.timestamp()) + LINK_TTL)},
                )
                return result

            result = await disk_io(upload)
        safe_name = (
            Path(filename.replace("\\", "/"))
            .name.replace("\r", "")
            .replace("\n", "")
            .replace("\x00", "")[:200]
            or "attachment"
        )
        row = StoredObject(
            id=identity,
            backend="s3",
            filename=safe_name,
            content_type=content_type[:200],
            size=size,
            sha256=digest.hexdigest(),
            expires_at=now + timedelta(seconds=LINK_TTL),
            storage_metadata={"store_id": self.store_id, "version_id": result.get("VersionId")},
        )
        session.add(row)
        await session.flush()
        return row

    async def thumbnail(self, row: StoredObject) -> bytes:
        """由 OSS 缩成 320px 以内的 WebP 取回；原图不是 OSS 能处理的图片时抛错。"""
        key = self.object_key(row)
        if row.size > THUMBNAIL_SOURCE_MAX:
            raise ValueError("image too large for thumbnail")
        client = self._shared(THUMBNAIL_PROCESS)
        body = None
        try:
            args = {"Bucket": self.bucket, "Key": key}
            if row.storage_metadata.get("version_id"):
                args["VersionId"] = row.storage_metadata["version_id"]
            result = await disk_io(partial(client.get_object, **args))
            body = result["Body"]
            data: bytes = await disk_io(partial(body.read, THUMBNAIL_MAX + 1))
            if len(data) > THUMBNAIL_MAX:
                raise ValueError("thumbnail too large")
            return data
        finally:
            if body is not None:
                await disk_io(body.close)

    async def read(self, row: StoredObject) -> AsyncGenerator[bytes, None]:
        key = self.object_key(row)
        client = self.client()
        body = None
        try:
            args = {"Bucket": self.bucket, "Key": key}
            if row.storage_metadata.get("version_id"):
                args["VersionId"] = row.storage_metadata["version_id"]
            result = await disk_io(partial(client.get_object, **args))
            body = result["Body"]
            if result.get("ContentLength") != row.size or row.size > MAX_SIZE:
                raise ValueError("object size mismatch")
            count = 0
            while part := await disk_io(partial(body.read, 65536)):
                count += len(part)
                if count > row.size:
                    raise ValueError("object size mismatch")
                yield part
            if count != row.size:
                raise ValueError("incomplete object")
        finally:
            if body is not None:
                await disk_io(body.close)

    async def cleanup(self, session: AsyncSession, now: datetime) -> int:
        rows = list(
            await session.scalars(
                select(StoredObject)
                .where(
                    StoredObject.backend == "s3",
                    StoredObject.storage_metadata["store_id"].astext == self.store_id,
                    StoredObject.expires_at <= now,
                )
                .order_by(StoredObject.expires_at)
                .limit(500)
                .with_for_update(skip_locked=True)
            )
        )
        objects = [
            {
                "Key": self.object_key(row),
                **(
                    {"VersionId": row.storage_metadata["version_id"]}
                    if row.storage_metadata.get("version_id")
                    else {}
                ),
            }
            for row in rows
        ]
        count = 0
        if objects:

            def remove() -> dict[str, Any]:
                client = self.client()
                result: dict[str, Any] = client.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": objects, "Quiet": False}
                )
                return result

            result = await disk_io(remove)
            if result.get("Errors"):
                raise ValueError("S3 object cleanup partially failed")
            deleted = {item["Key"] for item in result.get("Deleted", [])}
            for row in rows:
                if self.object_key(row) in deleted:
                    await session.delete(row)
                    count += 1
            await session.flush()

        # 一轮仅扫一页；游标跨轮推进，避免长期只检查前 1000 个对象。
        def listing() -> dict[str, Any]:
            client = self.client()
            result: dict[str, Any] = client.list_objects_v2(
                Bucket=self.bucket,
                Prefix=self.prefix,
                MaxKeys=1000,
                **({"ContinuationToken": self._cursor} if self._cursor else {}),
            )
            return result

        page = await disk_io(listing)
        self._cursor = page.get("NextContinuationToken")
        cutoff = now - timedelta(seconds=LINK_TTL + 3600)
        candidates: dict[uuid.UUID, str] = {}
        for item in page.get("Contents", []):
            key = item["Key"]
            suffix = key.removeprefix(self.prefix)
            if (
                not key.startswith(self.prefix)
                or not re.fullmatch(r"[a-f0-9]{32}", suffix)
                or item["LastModified"] >= cutoff
            ):
                continue
            candidates[uuid.UUID(hex=suffix)] = key
        existing = (
            set(
                await session.scalars(
                    select(StoredObject.id).where(StoredObject.id.in_(candidates))
                )
            )
            if candidates
            else set()
        )
        orphan_keys = [
            {"Key": key} for identity, key in candidates.items() if identity not in existing
        ]
        if orphan_keys:

            def remove_orphans() -> dict[str, Any]:
                client = self.client()
                result: dict[str, Any] = client.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": orphan_keys, "Quiet": False}
                )
                return result

            removed = await disk_io(remove_orphans)
            if removed.get("Errors"):
                raise ValueError("S3 orphan cleanup partially failed")
            count += len(removed.get("Deleted", []))
        return count
