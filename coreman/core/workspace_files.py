"""员工主动存进平台对象存储的文件（节点命令 `coreman-files`，见 docs/features/workspace-files.md）。

和交付物转存（workspace_archives）共用一张表、同一套分片上传与签名下载，这里只多几件事：

- 路径由员工起名（`posters/a.png`），同名再存是新的一份，按名字取到的是最新一份，旧的到期自然删掉；
- 保留期由员工选（`KEEP_DAYS`），默认 30 天；
- 断点续传：上传前报大小与 sha256，同一份内容没传完的那次在 `UPLOAD_WINDOW` 内接着传，
  已经在的不重传。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import workspace_archives as archives
from coreman.core.assistants.records import is_assistant
from coreman.core.config import Settings
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, StoredObject, WorkspaceArchive
from coreman.core.object_store import disk_io

RUNTIME_CAPABILITY = "workspace_files_v1"
DEFAULT_KEEP = "30d"
# forever 也有个日子：对象记录必须有到期时间，一百年等于不删。
KEEP_DAYS = {"30d": 30, "180d": 180, "forever": 36500}
# 分享链接不需要登录就能下，长期保留的文件也只给这么久，过后再要一条。
LINK_DAYS = 30
MAX_PATH = 400
MAX_DEPTH = 16


def file_path(value: str) -> str:
    """员工起的名字：规范的相对路径，不含 `..`、反斜杠和控制字符。"""
    path = PurePosixPath(value)
    if (
        not value
        or len(value) > MAX_PATH
        or "\\" in value
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or path.is_absolute()
        or str(path) != value
        or not 1 <= len(path.parts) <= MAX_DEPTH
        or any(part in (".", "..") or len(part.encode()) > 255 for part in path.parts)
    ):
        raise ValueError("invalid path")
    return value


async def offered(session: AsyncSession, bot: Bot, relay: RelayServer | None, backend: str) -> bool:
    """这位员工的对话里有没有临时区和 `coreman-files`：个人助理（在沙箱里）和没升级的节点没有。"""
    if is_assistant(bot) or relay is None or relay.runtime_node_id is None:
        return False
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    return isinstance(capability, dict) and capability.get(RUNTIME_CAPABILITY) is True


def keep_of(archive: WorkspaceArchive, stored: StoredObject) -> timedelta:
    if archive.purpose != "file":
        return archives.KEEP
    return timedelta(days=KEEP_DAYS[stored.storage_metadata.get("keep", DEFAULT_KEEP)])


def link(cfg: Settings, archive: WorkspaceArchive, stored: StoredObject, now: datetime) -> str:
    expires = stored.expires_at
    if archive.purpose == "file":
        expires = min(expires, now + timedelta(days=LINK_DAYS))
    return archives.link(cfg, archive.id, expires)


def view(
    cfg: Settings, archive: WorkspaceArchive, stored: StoredObject, now: datetime
) -> dict[str, Any]:
    return {
        "id": str(archive.id),
        "state": archive.state,
        "path": archive.path,
        "kind": archive.kind,
        "size": stored.size,
        "sha256": stored.sha256,
        "stored_at": archive.archived_at,
        "expires_at": stored.expires_at,
        "keep": stored.storage_metadata.get("keep", DEFAULT_KEEP),
        "url": link(cfg, archive, stored, now),
    }


async def same_content(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    path: str,
    kind: str,
    size: int,
    sha256: str,
    now: datetime,
) -> tuple[WorkspaceArchive, StoredObject] | None:
    """同名同内容的一份：已经存好的优先，其次是还能接着传的。"""
    rows = await session.execute(
        select(WorkspaceArchive, StoredObject)
        .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
        .where(
            WorkspaceArchive.bot_id == bot_id,
            WorkspaceArchive.purpose == "file",
            WorkspaceArchive.path == path,
            WorkspaceArchive.kind == kind,
            StoredObject.expires_at > now,
            StoredObject.storage_metadata["sha256"].astext == sha256,
            StoredObject.storage_metadata["size"].astext == str(size),
        )
        .order_by(WorkspaceArchive.state, WorkspaceArchive.created_at.desc())
        # 对象记录一起锁：只锁转存的话，等锁期间刚完成的那次写下的内容看不见，还会被旧值盖掉。
        .with_for_update(of=(WorkspaceArchive, StoredObject))
    )
    for archive, stored in rows:
        # 快到放弃时限的不接：清扫随时可能中止它，不如重新来。
        limit = archives.UPLOAD_WINDOW - timedelta(hours=1)
        if archive.state == "ready" or archive.created_at > now - limit:
            return archive, stored
    return None


async def uploaded_parts(cfg: Settings, archive: WorkspaceArchive) -> list[dict[str, Any]]:
    """这次分片上传里已经传到的分片。"""
    store, _ = archives.stores(cfg)

    def read() -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        marker = 0
        while True:
            page = store.client().list_parts(
                Bucket=store.bucket,
                Key=archives.object_name(store, archive.id),
                UploadId=archive.upload_id,
                PartNumberMarker=marker,
            )
            parts = page.get("Parts", [])
            found += [
                {"number": p["PartNumber"], "etag": p["ETag"], "size": p["Size"]} for p in parts
            ]
            if not page.get("IsTruncated") or not parts:
                return found
            marker = parts[-1]["PartNumber"]

    return await disk_io(read)


async def begin(
    session: AsyncSession,
    cfg: Settings,
    *,
    bot_id: uuid.UUID,
    path: str,
    kind: str,
    size: int,
    sha256: str,
    keep: str,
    now: datetime,
) -> dict[str, Any]:
    """开始（或接着）存一份。已经有同样的一份时只按这次的保留期延长（不缩短），不用再传。"""
    # 同名的并发开始串行：否则两边都找不到对方那次，各传一份。
    await session.execute(
        select(
            func.pg_advisory_xact_lock(func.hashtextextended(f"workspace-file:{bot_id}:{path}", 0))
        )
    )
    found = await same_content(
        session, bot_id=bot_id, path=path, kind=kind, size=size, sha256=sha256, now=now
    )
    if found is not None:
        archive, stored = found
        if archive.state == "ready":
            if now + timedelta(days=KEEP_DAYS[keep]) > stored.expires_at:
                set_keep(stored, keep, now)
            return view(cfg, archive, stored, now)
        stored.storage_metadata = {**stored.storage_metadata, "keep": keep}
        parts = await uploaded_parts(cfg, archive)
        return {"id": str(archive.id), "state": "uploading", "parts": parts}
    archive = await archives.begin(
        session,
        cfg,
        bot_id=bot_id,
        path=path,
        kind=kind,
        now=now,
        purpose="file",
        metadata={"size": size, "sha256": sha256, "keep": keep},
    )
    return {"id": str(archive.id), "state": "uploading", "parts": []}


def set_keep(stored: StoredObject, keep: str, now: datetime) -> None:
    stored.expires_at = now + timedelta(days=KEEP_DAYS[keep])
    stored.storage_metadata = {**stored.storage_metadata, "keep": keep}


async def listing(
    session: AsyncSession, cfg: Settings, bot_id: uuid.UUID, prefix: str, now: datetime
) -> list[dict[str, Any]]:
    """名字以 prefix 开头、还没过期的文件，新的在前。"""
    rows = await session.execute(
        select(WorkspaceArchive, StoredObject)
        .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
        .where(
            WorkspaceArchive.bot_id == bot_id,
            WorkspaceArchive.purpose == "file",
            WorkspaceArchive.state == "ready",
            StoredObject.expires_at > now,
            WorkspaceArchive.path.startswith(prefix, autoescape=True),
        )
        .order_by(WorkspaceArchive.archived_at.desc())
        .limit(archives.LIST_LIMIT)
    )
    return [view(cfg, archive, stored, now) for archive, stored in rows]


async def latest(
    session: AsyncSession, bot_id: uuid.UUID, path: str, now: datetime
) -> tuple[WorkspaceArchive, StoredObject] | None:
    """这个名字最新的一份。"""
    row = (
        await session.execute(
            select(WorkspaceArchive, StoredObject)
            .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
            .where(
                WorkspaceArchive.bot_id == bot_id,
                WorkspaceArchive.purpose == "file",
                WorkspaceArchive.state == "ready",
                WorkspaceArchive.path == path,
                StoredObject.expires_at > now,
            )
            .order_by(WorkspaceArchive.archived_at.desc())
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row else None


async def remove(session: AsyncSession, bot_id: uuid.UUID, path: str, now: datetime) -> int:
    """删掉这个名字的每一份：改成已过期，对象由调度器的到期清理删。"""
    rows = list(
        await session.scalars(
            select(StoredObject)
            .join(WorkspaceArchive, WorkspaceArchive.id == StoredObject.id)
            .where(
                WorkspaceArchive.bot_id == bot_id,
                WorkspaceArchive.purpose == "file",
                WorkspaceArchive.state == "ready",
                WorkspaceArchive.path == path,
                StoredObject.expires_at > now,
            )
        )
    )
    for stored in rows:
        stored.expires_at = now
    return len(rows)
