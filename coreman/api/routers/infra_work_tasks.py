"""业务系统给人或 AI 员工建任务：调用方签名（`work_tasks`），见 docs/infrastructure-api.md。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError, not_found
from coreman.api.infra_auth import require_scope
from coreman.core.api_tasks.service import REQUEST_ID_MAX
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.audit import record_audit
from coreman.core.db.models import ApiClient
from coreman.core.work_tasks import client_tasks, service

router = APIRouter(tags=["work-tasks"])
work_tasks_client = require_scope(client_tasks.CLIENT_SCOPE)


class SystemTaskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 同一个编号只建一件：重复请求返回已有的那件。
    request_id: str = Field(min_length=1, max_length=REQUEST_ID_MAX)
    # 邮箱前缀，要在调用方登记的名单里。
    creator: str = Field(min_length=1, max_length=128)
    # 交给人时 assignee 是邮箱前缀，交给 AI 员工时是它的 bot_key。
    assignee_type: Literal["human", "bot"] = "human"
    assignee: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=service.TITLE_MAX)
    summary: str = Field(default="", max_length=service.SUMMARY_MAX)
    brief: str = Field(default="", max_length=service.BRIEF_MAX)
    priority: Literal["normal", "high", "urgent"] = "normal"
    due_at: AwareDatetime | None = None
    # 下面两项只用于 AI 员工：任务归到哪个群（不带就走创建人的私聊），建好要不要马上开工。
    chat_id: str | None = Field(default=None, min_length=1, max_length=128)
    start: bool = False

    @model_validator(mode="after")
    def only_for_bots(self) -> SystemTaskIn:
        if self.assignee_type != "bot" and (self.chat_id is not None or self.start):
            raise ValueError("chat_id、start 只能在交给 AI 员工（assignee_type=bot）时使用")
        return self


@router.post("/api/infra/work-tasks", status_code=201)
async def create_system_task(
    body: SystemTaskIn,
    request: Request,
    response: Response,
    client: ApiClient = Depends(work_tasks_client),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    base_url = request.app.state.settings.public_base_url
    try:
        row, created = await client_tasks.create(
            session,
            client,
            base_url=base_url,
            cipher=request.app.state.cipher,
            **body.model_dump(),
        )
    except (TokenError, service.WorkTaskError) as exc:
        await session.rollback()
        raise ApiError(exc.status, exc.status, exc.message) from None
    if created:
        await record_audit(
            session,
            action="work_task.create",
            actor_id=row.requester_user_id,
            actor_login=body.creator.strip().lower(),
            target_type="work_task",
            target_id=row.code,
            diff={"api_client": client.app_key, "request_id": body.request_id},
            ip=client_ip(request),
        )
    data = await client_tasks.view(session, row, base_url)
    await session.commit()
    if not created:
        response.status_code = 200
    return {"code": 0, "data": data}


@router.get("/api/infra/work-tasks/{code}")
async def get_system_task(
    code: str,
    request: Request,
    client: ApiClient = Depends(work_tasks_client),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """只查得到这个调用方自己建的任务，别的一律 404。"""
    row = await client_tasks.find(session, client, code)
    if row is None:
        raise not_found("任务不存在")
    base_url = request.app.state.settings.public_base_url
    return {"code": 0, "data": await client_tasks.view(session, row, base_url)}
