"""业务系统用调用方签名给人建任务，并查自己建的任务做到哪了。

创建人只能是调用方 `task_creator_ids` 里登记的成员：名义上是他提的，执行人不接、有话要问、
做完都找他。同一个调用方的 `request_id` 只建一件，重复请求返回已有的那件，不管内容变没变。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks.service import resolve_member
from coreman.core.api_tasks.tokens import TokenError
from coreman.core.db.models import ApiClient, Bot, User, WorkTask
from coreman.core.work_tasks import cards, flow, service

CLIENT_SCOPE = "work_tasks"


async def create(
    session: AsyncSession,
    client: ApiClient,
    *,
    request_id: str,
    creator: str,
    assignee: str,
    title: str,
    summary: str,
    brief: str,
    priority: str,
    due_at: datetime | None,
    base_url: str,
) -> tuple[WorkTask, bool]:
    """建一件交给人的任务，返回任务和是不是新建的。调用方负责提交。"""
    # 锁住调用方行：同一个 request_id 并发到达时排队，后到的看得到先建的那件。
    await session.execute(
        select(ApiClient.app_key).where(ApiClient.app_key == client.app_key).with_for_update()
    )
    existing = await session.scalar(
        select(WorkTask).where(
            WorkTask.client_key == client.app_key, WorkTask.client_request_id == request_id
        )
    )
    if existing is not None:
        return existing, False
    owner = await resolve_member(session, creator)
    if owner.id not in client.task_creator_ids:
        raise TokenError(403, f"调用方没有登记可以用「{creator[:64]}」的名义建任务")
    person = await resolve_member(session, assignee)
    row = await service.create(
        session,
        owner,
        title=title,
        summary=summary,
        brief=brief,
        assignee=service.Assignee("human", person.id),
        priority=priority,
        due_at=due_at,
        source="system",
        via=client.name,
    )
    row.client_key, row.client_request_id = client.app_key, request_id
    await flow.settle(
        session, row, before_ask=None, before_status="", actor_id=owner.id, base_url=base_url
    )
    return row, True


async def find(session: AsyncSession, client: ApiClient, code: str) -> WorkTask | None:
    row: WorkTask | None = await session.scalar(
        select(WorkTask).where(
            WorkTask.code == code.strip().upper(), WorkTask.client_key == client.app_key
        )
    )
    return row


def _login(user: User | None) -> str | None:
    return (user.email or "").split("@", 1)[0].lower() or None if user else None


async def view(session: AsyncSession, row: WorkTask, base_url: str) -> dict[str, Any]:
    creator = await session.get(User, row.requester_user_id) if row.requester_user_id else None
    assignee: dict[str, Any] | None = None
    if row.assignee_user_id:
        person = await session.get(User, row.assignee_user_id)
        assignee = {"type": "human", "login": _login(person), "name": service.name_of(person)}
    elif row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        assignee = {"type": "bot", "login": None, "name": bot.name if bot else ""}
    return {
        "code": row.code,
        "request_id": row.client_request_id,
        "title": row.title,
        "summary": row.summary,
        "status": row.status,
        "waiting_on": (row.waiting_on or {}).get("human_text"),
        "priority": row.priority,
        "creator": _login(creator),
        "assignee": assignee,
        "url": cards.task_url(base_url, row.code),
        "due_at": row.due_at.astimezone(UTC).isoformat() if row.due_at else None,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
        "closed_at": row.closed_at.isoformat() if row.closed_at else None,
    }
