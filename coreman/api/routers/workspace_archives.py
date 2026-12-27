"""交付物转存（见 coreman/core/workspace_archives.py）。

- `/api/infra/workspace-archives/*`：节点用实例令牌开始、取分片地址、完成、作废一份转存。
  只认目录唯一分配给本实例的标准员工；没配 S3 存储时回 404，节点当作未启用。
- `/api/workspace-archives/{id}`：说明文件里的下载链接，验签后 302 到短时有效的预签名下载地址。
- `/api/admin/bots/{bot_id}/workspace/archives`：员工管理员看已转存的条目。
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import current_user, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.routers.bot_workspace import require_admin
from coreman.api.routers.infra_relay import ReportTarget, target
from coreman.core import workspace_archives as archives
from coreman.core import workspace_files as files
from coreman.core.db.models import Bot, RelayServer, StoredObject, User, WorkspaceArchive
from coreman.core.knowledge.memory import working_dir
from coreman.core.timeutils import utcnow

router = APIRouter(tags=["workspace-archives"])
NODE = "/api/infra/workspace-archives"


class BeginIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    working_dir: str = Field(min_length=1, max_length=500)
    path: str = Field(min_length=1, max_length=400)
    kind: Literal["file", "tar"]


class PartIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    number: int = Field(ge=1, le=archives.MAX_PARTS)


class PartDone(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: int = Field(ge=1, le=archives.MAX_PARTS)
    etag: str = Field(min_length=1, max_length=200)


class CompleteIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    parts: list[PartDone] = Field(min_length=1, max_length=archives.MAX_PARTS)
    size: int = Field(ge=1, le=archives.MAX_SIZE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


async def node(request: Request, body: ReportTarget, session: AsyncSession) -> RelayServer:
    # 只给节点用：API 客户端的 memories 权限不能顺带开转存。
    if not request.headers.get("Authorization", "").startswith("Bearer "):
        raise ApiError(401, 401, "需要实例令牌")
    relay = await target(request, body, session, scope="memories")
    try:
        archives.stores(request.app.state.settings)
    except archives.Disabled:
        raise ApiError(404, 404, "这个部署没有启用交付物转存") from None
    return relay


async def owned(
    session: AsyncSession, relay: RelayServer, identity: uuid.UUID
) -> tuple[WorkspaceArchive, StoredObject]:
    row = (
        await session.execute(
            select(WorkspaceArchive, StoredObject)
            .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
            .join(Bot, Bot.id == WorkspaceArchive.bot_id)
            .where(WorkspaceArchive.id == identity, Bot.relay_server_id == relay.id)
            # 对象记录一起锁：只锁转存的话，等锁期间刚完成的那次写下的大小、校验和看不见。
            .with_for_update(of=(WorkspaceArchive, StoredObject))
        )
    ).first()
    if row is None:
        raise ApiError(410, 410, "转存不存在或已作废")
    return row[0], row[1]


async def assigned(session: AsyncSession, relay: RelayServer, directory: str) -> Bot:
    """目录唯一分配给本实例的那位标准员工。"""
    bots = list(
        await session.scalars(
            select(Bot)
            .where(Bot.relay_server_id == relay.id, Bot.working_dir == directory)
            .limit(2)
        )
    )
    if len(bots) != 1 or bots[0].kind != "standard":
        raise ApiError(409, 409, "目录未唯一分配给本实例的员工")
    return bots[0]


def storage_error() -> ApiError:
    return ApiError(502, 502, "对象存储暂时不可用")


@router.post(NODE + "/begin")
async def begin(
    body: BeginIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    relay = await node(request, body, session)
    try:
        directory = working_dir(body.working_dir)
        path = archives.entry_path(body.path)
    except ValueError:
        raise ApiError(422, 422, "工作目录或条目路径无效") from None
    bot = await assigned(session, relay, directory)
    try:
        archive = await archives.begin(
            session,
            request.app.state.settings,
            bot_id=bot.id,
            path=path,
            kind=body.kind,
            now=utcnow(),
        )
    except archives.Disabled:
        raise ApiError(404, 404, "这个部署没有启用交付物转存") from None
    except Exception:  # noqa: BLE001 存储侧的任何错误对节点都是「稍后再试」
        raise storage_error() from None
    await session.commit()
    return {"code": 0, "data": {"id": str(archive.id)}}


@router.post(NODE + "/{identity}/part")
async def part(
    identity: uuid.UUID,
    body: PartIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await node(request, body, session)
    archive, _ = await owned(session, relay, identity)
    if archive.state != "uploading":
        raise ApiError(409, 409, "这份转存已经完成")
    url = archives.part_url(request.app.state.settings, archive, body.number)
    await session.rollback()
    return {"code": 0, "data": {"url": url}}


@router.post(NODE + "/{identity}/complete")
async def complete(
    identity: uuid.UUID,
    body: CompleteIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await node(request, body, session)
    archive, stored = await owned(session, relay, identity)
    cfg = request.app.state.settings
    try:
        await archives.complete(
            session,
            cfg,
            archive,
            stored,
            parts=[(p.number, p.etag) for p in body.parts],
            size=body.size,
            sha256=body.sha256,
            now=utcnow(),
            keep=files.keep_of(archive, stored),
        )
    except archives.Rejected:
        try:
            await archives.abort(session, cfg, archive, stored)
            await session.commit()
        except Exception:  # noqa: BLE001 删不掉由清扫和到期清理兜底
            await session.rollback()
        raise ApiError(422, 422, "分片或大小对不上，这份转存作废") from None
    except Exception:  # noqa: BLE001
        raise storage_error() from None
    await session.commit()
    return {
        "code": 0,
        "data": {
            "url": files.link(cfg, archive, stored, utcnow()),
            "expires_at": stored.expires_at,
        },
    }


@router.post(NODE + "/{identity}/abort")
async def abort(
    identity: uuid.UUID,
    body: ReportTarget,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    relay = await node(request, body, session)
    try:
        archive, stored = await owned(session, relay, identity)
    except ApiError:
        return {"code": 0, "data": {"result": "gone"}}
    try:
        await archives.abort(session, request.app.state.settings, archive, stored)
    except Exception:  # noqa: BLE001
        raise storage_error() from None
    await session.commit()
    return {"code": 0, "data": {"result": "aborted"}}


@router.get("/api/workspace-archives/{identity}")
async def download(
    identity: uuid.UUID,
    expires: int,
    signature: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    cfg = request.app.state.settings
    now = utcnow()
    if not archives.valid(cfg, identity, expires, signature, now):
        raise ApiError(403, 403, "下载链接无效或已过期")
    row = (
        await session.execute(
            select(WorkspaceArchive, StoredObject)
            .join(StoredObject, StoredObject.id == WorkspaceArchive.id)
            .where(
                WorkspaceArchive.id == identity,
                WorkspaceArchive.state == "ready",
                StoredObject.expires_at > now,
            )
        )
    ).first()
    if row is None:
        raise not_found("转存的文件不存在或已过期")
    try:
        url = archives.download_url(cfg, row[0], row[1])
    except archives.Disabled:
        raise not_found("转存的文件不存在或已过期") from None
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


@router.get("/api/admin/bots/{bot_id}/workspace/archives")
async def admin_listing(
    bot_id: uuid.UUID,
    request: Request,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    bot = await require_admin(session, bot_id, user)
    items = await archives.listing(session, request.app.state.settings, bot.id, utcnow())
    return {"code": 0, "data": {"items": items}}
