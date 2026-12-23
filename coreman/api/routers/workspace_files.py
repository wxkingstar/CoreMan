"""员工主动存文件的节点接口（见 coreman/core/workspace_files.py），由节点命令 `coreman-files` 调用。

开始之后的取分片地址、完成、作废与交付物转存共用 `/api/infra/workspace-archives/{id}/*`。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.routers.infra_relay import ReportTarget
from coreman.api.routers.workspace_archives import assigned, node, storage_error
from coreman.core import workspace_archives as archives
from coreman.core import workspace_files as files
from coreman.core.db.models import Bot
from coreman.core.timeutils import utcnow

router = APIRouter(tags=["workspace-files"])
NODE = "/api/infra/workspace-files"
Keep = Literal["30d", "180d", "forever"]


class FileTarget(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    working_dir: str = Field(min_length=1, max_length=500)


class BeginIn(FileTarget):
    path: str = Field(min_length=1, max_length=files.MAX_PATH)
    kind: Literal["file", "tar"]
    size: int = Field(ge=1, le=archives.MAX_SIZE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    keep: Keep = "30d"


class ListIn(FileTarget):
    prefix: str = Field(default="", max_length=files.MAX_PATH)


class PathIn(FileTarget):
    path: str = Field(min_length=1, max_length=files.MAX_PATH)


class KeepIn(PathIn):
    keep: Keep


async def employee(request: Request, body: FileTarget, session: AsyncSession) -> Bot:
    # 目录是节点从开轮请求里原样留下的，与员工登记的写法一致，直接比。
    return await assigned(session, await node(request, body, session), body.working_dir)


@router.post(NODE + "/begin")
async def begin(
    body: BeginIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    bot = await employee(request, body, session)
    try:
        path = files.file_path(body.path)
    except ValueError:
        raise ApiError(422, 422, "文件名无效") from None
    try:
        data = await files.begin(
            session,
            request.app.state.settings,
            bot_id=bot.id,
            path=path,
            kind=body.kind,
            size=body.size,
            sha256=body.sha256,
            keep=body.keep,
            now=utcnow(),
        )
    except Exception:  # noqa: BLE001 存储侧的任何错误对节点都是「稍后再试」
        raise storage_error() from None
    await session.commit()
    return {"code": 0, "data": data}


@router.post(NODE + "/list")
async def listing(
    body: ListIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    bot = await employee(request, body, session)
    items = await files.listing(session, request.app.state.settings, bot.id, body.prefix, utcnow())
    return {"code": 0, "data": {"items": items}}


@router.post(NODE + "/show")
async def show(
    body: PathIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    bot = await employee(request, body, session)
    now = utcnow()
    found = await files.latest(session, bot.id, body.path, now)
    if found is None:
        raise not_found("没有这个文件，或已过期")
    return {"code": 0, "data": files.view(request.app.state.settings, *found, now)}


@router.post(NODE + "/keep")
async def keep(
    body: KeepIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    bot = await employee(request, body, session)
    now = utcnow()
    found = await files.latest(session, bot.id, body.path, now)
    if found is None:
        raise not_found("没有这个文件，或已过期")
    files.set_keep(found[1], body.keep, now)
    data = files.view(request.app.state.settings, *found, now)
    await session.commit()
    return {"code": 0, "data": data}


@router.post(NODE + "/remove")
async def remove(
    body: PathIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    bot = await employee(request, body, session)
    count = await files.remove(session, bot.id, body.path, utcnow())
    if not count:
        raise not_found("没有这个文件，或已过期")
    await session.commit()
    return {"code": 0, "data": {"removed": count}}
