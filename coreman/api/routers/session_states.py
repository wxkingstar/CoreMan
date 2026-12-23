"""会话状态进对象存储的节点接口（见 coreman/core/session_states.py）。

用实例令牌，只认最近一轮开在本实例上的会话；没配 S3 存储时回 404。"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.errors import ApiError
from coreman.api.routers.infra_relay import ReportTarget
from coreman.api.routers.workspace_archives import node, storage_error
from coreman.core import session_states as states
from coreman.core.db.models import SessionState
from coreman.core.timeutils import utcnow

router = APIRouter(tags=["session-states"])
NODE = "/api/infra/session-states"
Area = Literal["project", "worktree", "codex", "relay"]


class FileItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    area: Area
    path: str = Field(min_length=1, max_length=1000)
    size: int = Field(ge=0, le=states.MAX_SIZE)


class Write(FileItem):
    offset: int = Field(ge=0, le=states.MAX_SIZE)


class Blob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: uuid.UUID
    size: int = Field(ge=0, le=states.MAX_SIZE)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    writes: list[Write] = Field(max_length=1000)


class UploadIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    size: int = Field(ge=0, le=states.MAX_SIZE)


class CommitIn(ReportTarget):
    model_config = ConfigDict(extra="forbid")
    turn: int = Field(ge=1)
    base: int = Field(ge=0)
    full: bool
    ttl_hours: int = Field(ge=1, le=720)
    files: list[FileItem] = Field(max_length=1000)
    blob: Blob | None = None


async def owned(
    identity: uuid.UUID, request: Request, body: ReportTarget, session: AsyncSession
) -> SessionState:
    relay = await node(request, body, session)
    state = await states.owned(session, identity, relay.id)
    if state is None:
        raise ApiError(410, 410, "这个会话已经不在本实例上")
    return state


@router.post(NODE + "/{identity}/upload")
async def upload(
    identity: uuid.UUID,
    body: UploadIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    state = await owned(identity, request, body, session)
    blob, url = await states.upload_url(
        session, request.app.state.settings, state, body.size, utcnow()
    )
    await session.commit()
    return {"code": 0, "data": {"id": str(blob), "url": url}}


@router.post(NODE + "/{identity}/commit")
async def commit(
    identity: uuid.UUID,
    body: CommitIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    state = await owned(identity, request, body, session)
    try:
        await states.commit(
            session,
            request.app.state.settings,
            state,
            turn=body.turn,
            base=body.base,
            full=body.full,
            files=[item.model_dump() for item in body.files],
            blob=body.blob.model_dump(mode="json") if body.blob else None,
            writer=str(state.relay_id),
            ttl_hours=body.ttl_hours,
            now=utcnow(),
        )
    except states.Conflict:
        raise ApiError(409, 409, "内容接不上，需要重新存一份完整的") from None
    except Exception:  # noqa: BLE001 存储侧的任何错误对节点都是「稍后再试」
        raise storage_error() from None
    await session.commit()
    return {
        "code": 0,
        "data": {"generation": state.generation, "blobs": [item["id"] for item in state.blobs]},
    }


@router.post(NODE + "/{identity}/fetch")
async def fetch(
    identity: uuid.UUID,
    body: ReportTarget,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    state = await owned(identity, request, body, session)
    data = states.contents(request.app.state.settings, state)
    await session.rollback()
    return {"code": 0, "data": data}
