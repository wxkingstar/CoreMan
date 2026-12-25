"""会话状态存进对象存储：每轮结束节点把 relay 会话的原生文件增量传上来，换到别的实例后开轮前取回。

不经工作目录，也就不随换机搬。平台只记账、发预签名地址，数据在节点与对象存储之间直传（节点一侧见
runtime_daemon/session_state.py）。

- 开轮时（`open_turn`）记下这一轮在哪个实例上：之后只有它能写、能取，换走的实例晚到的写入被拒。
  存下的内容覆盖到最近一轮（`stored_turn == turn`）才算最新。
- 一次存一个对象（`StoredObject`）：这一轮新增、改动的各段字节首尾相接，`writes` 记着每段属于哪个
  文件、从哪个位置写起。按顺序应用全部对象就得到 `files` 列的那些文件。对象攒多了，节点改传一份
  完整的，旧对象随即到期，由调度器现有的对象清理删掉。
- 每存一次把有效期顺延到会话有效期之后；到期的记录由 `sweep` 删掉。

只在配了 S3 存储时可用；没配或节点太旧时会话状态照旧镜像在工作目录里
（core/runtime_nodes/state_mirror.py）。见 docs/features/workspace-files.md。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import workspace_archives as archives
from coreman.core.config import Settings
from coreman.core.db.models import RelayServer, RuntimeNode, SessionState, StoredObject
from coreman.core.object_store import disk_io

RUNTIME_CAPABILITY = "session_state_store_v1"
# 一个会话最多存这么大（与节点镜像的上限一致），一次最多一个对象。
MAX_SIZE = 1024**3
# 比会话有效期多留一天：会话在最后一刻续聊时内容还在。
GRACE = timedelta(days=1)
# 传到一半没提交的对象留这么久。
UPLOAD_EXPIRY = timedelta(days=1)
URL_SECONDS = 3600


class Conflict(Exception):
    """交上来的不能接在现有内容后面：节点改传一份完整的。"""


def configured(cfg: Settings) -> bool:
    return bool(cfg.s3_bucket and cfg.s3_access_key and cfg.s3_secret_key)


def node_capable(node: RuntimeNode | None, backend: str) -> bool:
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    return isinstance(capability, dict) and capability.get(RUNTIME_CAPABILITY) is True


async def open_turn(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    backend: str,
    relay_session_id: uuid.UUID,
    relay_id: uuid.UUID,
    ttl_hours: int,
    now: datetime,
) -> dict[str, Any]:
    """记下这个会话在 relay_id 上又开了一轮，返回随请求带给节点的参数；调用方负责提交。"""
    until = now + timedelta(hours=ttl_hours) + GRACE
    await session.execute(
        insert(SessionState)
        .values(
            id=uuid.uuid4(),
            bot_id=bot_id,
            backend=backend,
            relay_session_id=relay_session_id,
            relay_id=relay_id,
            expires_at=until,
        )
        .on_conflict_do_nothing()
    )
    row = (
        await session.scalars(
            select(SessionState)
            .where(
                SessionState.bot_id == bot_id,
                SessionState.backend == backend,
                SessionState.relay_session_id == relay_session_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()
    if row.expires_at <= now:
        # 对象可能已经被清掉：当作没存过，节点重新传一份完整的。
        row.generation, row.files, row.blobs, row.expires_at = 0, [], [], until
    latest = row.stored_turn == row.turn
    row.turn += 1
    row.relay_id = relay_id
    await session.flush()
    return {
        "id": str(row.id),
        "turn": row.turn,
        "generation": row.generation,
        "latest": latest,
    }


async def owned(
    session: AsyncSession, identity: uuid.UUID, relay_id: uuid.UUID
) -> SessionState | None:
    """最近一轮开在这个实例上的那条记录，带锁。"""
    return (
        await session.scalars(
            select(SessionState)
            .where(SessionState.id == identity, SessionState.relay_id == relay_id)
            .with_for_update()
        )
    ).first()


async def upload_url(
    session: AsyncSession, cfg: Settings, state: SessionState, size: int, now: datetime
) -> tuple[uuid.UUID, str]:
    """给下一个对象建记录，返回（编号, 上传地址）。"""
    store, public = archives.stores(cfg)
    identity = uuid.uuid4()
    session.add(
        StoredObject(
            id=identity,
            backend="s3",
            filename="session-state",
            content_type="application/octet-stream",
            size=size,
            sha256="",
            expires_at=now + UPLOAD_EXPIRY,
            storage_metadata={"store_id": store.store_id, "session_state": str(state.id)},
        )
    )
    await session.flush()
    url = public.client().generate_presigned_url(
        "put_object",
        Params={"Bucket": store.bucket, "Key": archives.object_name(store, identity)},
        ExpiresIn=URL_SECONDS,
    )
    return identity, str(url)


async def commit(
    session: AsyncSession,
    cfg: Settings,
    state: SessionState,
    *,
    turn: int,
    base: int,
    full: bool,
    files: Sequence[dict[str, Any]],
    blob: dict[str, Any] | None,
    writer: str,
    ttl_hours: int,
    now: datetime,
) -> None:
    """存下到第 turn 轮为止的内容。full 时 blob 是一份完整的，换掉以前的；否则接在第 base 代后面。
    接不上、对象不在或大小不对抛 Conflict。"""
    if (
        not state.stored_turn <= turn <= state.turn
        or (full and blob is None)
        or (not full and (base != state.generation or not base or state.expires_at <= now))
    ):
        raise Conflict
    blobs = [] if full else list(state.blobs)
    dropped = [uuid.UUID(item["id"]) for item in state.blobs] if full else []
    if blob is not None:
        stored = await session.get(StoredObject, uuid.UUID(blob["id"]))
        if stored is None or stored.storage_metadata.get("session_state") != str(state.id):
            raise Conflict
        store, _ = archives.stores(cfg)
        key = archives.object_name(store, stored.id)

        def head() -> dict[str, Any]:
            result: dict[str, Any] = store.client().head_object(Bucket=store.bucket, Key=key)
            return result

        found = await disk_io(head)
        if found.get("ContentLength") != stored.size or stored.size != blob["size"]:
            raise Conflict
        stored.sha256 = blob["sha256"]
        stored.storage_metadata = {**stored.storage_metadata, "version_id": found.get("VersionId")}
        blobs.append(blob)
    until = now + timedelta(hours=ttl_hours) + GRACE
    state.files, state.blobs = list(files), blobs
    state.generation += 1
    state.stored_turn = turn
    state.writer = writer
    state.expires_at = until
    await session.flush()
    await _expire(session, [uuid.UUID(item["id"]) for item in blobs], until)
    await _expire(session, dropped, now)


async def _expire(session: AsyncSession, identities: list[uuid.UUID], when: datetime) -> None:
    if identities:
        await session.execute(
            update(StoredObject).where(StoredObject.id.in_(identities)).values(expires_at=when)
        )


def contents(cfg: Settings, state: SessionState) -> dict[str, Any]:
    """节点取回用的清单：每个对象带短时有效的下载地址。"""
    store, public = archives.stores(cfg)
    client = public.client()
    return {
        "generation": state.generation,
        "writer": state.writer,
        "files": state.files,
        "blobs": [
            {
                **item,
                "url": str(
                    client.generate_presigned_url(
                        "get_object",
                        Params={
                            "Bucket": store.bucket,
                            "Key": archives.object_name(store, uuid.UUID(item["id"])),
                        },
                        ExpiresIn=URL_SECONDS,
                    )
                ),
            }
            for item in state.blobs
        ],
    }


async def latest_on(
    session: AsyncSession,
    bot_id: uuid.UUID,
    source: RelayServer,
    target: RelayServer,
    now: datetime,
) -> set[uuid.UUID]:
    """换到 target 之后能从对象存储原生续上的会话：最近一轮在 source 上开的、那一轮已经存好、还没
    到期，而且 target 的节点会取。"""
    if source.model_provider != target.model_provider or target.runtime_node_id is None:
        return set()
    node = await session.get(RuntimeNode, target.runtime_node_id)
    if not node_capable(node, target.model_provider):
        return set()
    return set(
        await session.scalars(
            select(SessionState.relay_session_id).where(
                SessionState.bot_id == bot_id,
                SessionState.backend == source.model_provider,
                SessionState.relay_id == source.id,
                SessionState.generation > 0,
                SessionState.stored_turn == SessionState.turn,
                SessionState.expires_at > now,
            )
        )
    )


async def sweep(session: AsyncSession, now: datetime) -> int:
    """删掉到期的记录；它们的对象与记录同一时刻到期，由对象清理删。"""
    result = await session.execute(delete(SessionState).where(SessionState.expires_at <= now))
    return int(getattr(result, "rowcount", 0) or 0)
