"""AI 员工的任务工具 MCP 端点：一轮一张能力令牌，只能以这一轮的执行员工身份领取。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api import mcp_rpc
from coreman.api.deps import get_session
from coreman.api.errors import ApiError
from coreman.api.routers.objects import serve
from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.chat.dispatch import DISCUSSION, is_lead
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    Bot,
    StoredObject,
    Task,
    WorkTask,
    WorkTaskAttachment,
)
from coreman.core.systems_catalog.service import Issuance
from coreman.core.work_tasks import (
    agent_tools,
    attachments,
    group_create,
    group_manage,
    handover,
    retest,
    stop,
    tiers,
    tools,
    watch,
)

router = APIRouter(tags=["work-tasks"])
MAX_BODY = 65_536


async def _current(
    session: AsyncSession, task: Task, bot: Bot, *, lock: bool, below: bool = False
) -> WorkTask | None:
    """`below`：要调用的工具会改下面的子任务：先锁回合，再由下往上锁任务，和任务页、点卡、一轮
    收尾同一个顺序。"""
    session_key = task.session_key or ""
    if not session_key.startswith("work:"):
        return None
    code = session_key.removeprefix("work:")
    if below:
        await stop.lock_turns(session, code)
        await handover.lock_below(session, code)
    stmt = select(WorkTask).where(WorkTask.code == code)
    row = await session.scalar(stmt.with_for_update() if lock else stmt)
    if row is None or row.assignee_bot_id != bot.id or row.status not in WORK_TASK_OPEN:
        return None
    return row


def _webhook_on(request: Request) -> bool:
    secret = request.app.state.settings.github_webhook_secret
    return bool(secret and secret.get_secret_value())


async def _issuance(request: Request) -> Issuance:
    state = request.app.state
    return Issuance(
        cipher=state.cipher,
        issuer=str(await state.settings_store.get("jwt_issuer", default="coreman")),
        external_key=state.settings.external_jwt_key,
        providers=state.settings.business_token_providers,
    )


@router.post(tools.API_PATH)
async def mcp(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    if "origin" in request.headers:
        raise ApiError(403, 403, "Browser origins are not supported")
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or len(auth) > 4096:
        raise ApiError(401, 401, "Invalid task capability")
    try:
        capability = tools.read_capability(request.app.state.cipher, auth[7:])
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ApiError(401, 401, "Invalid task capability") from None
    # 这一轮还在跑、属于这位员工，员工还启用着：令牌才算数。
    task = await session.get(Task, capability.task_id)
    bot = await session.get(Bot, capability.bot_id)
    if (
        task is None
        or task.bot_id != capability.bot_id
        or task.status not in tasks.ACTIVE
        or bot is None
        or not bot.enabled
    ):
        raise ApiError(403, 403, "Task turn is no longer active")
    parsed = mcp_rpc.parse(await mcp_rpc.read_body(request, MAX_BODY), request.headers)
    if isinstance(parsed, Response):
        return parsed
    rid, method, params = parsed
    # 任务会话（work:<编号>）里、这件事此刻在这位员工手上而且没结束：另有做任务用的工具。
    # 只有调用这些工具时才锁任务行，列工具、领取别的任务都不锁。
    locking = method == "tools/call" and params.get("name") in agent_tools.NAMES
    below = locking and agent_tools.changes_below(str(params["name"]), params.get("arguments"))
    current = await _current(session, task, bot, lock=locking, below=below)
    # 私聊的对话回合：find_assignees、create_task 是提议建任务的那两个（与做任务的同名）。
    private = capability.private and current is None
    # 牵头的调度员派活时能选模型档位（见 core/work_tasks/tiers.py）。
    tiered = (
        current is not None
        and is_lead(current)
        and await tiers.mode(request.app.state.settings_store) != "off"
    )
    hello = mcp_rpc.hello(rid, method, params, "coreman-tasks")
    if hello is not None:
        return hello
    result: dict[str, Any]
    if method in ("ping", "tools/list"):
        if params:
            return mcp_rpc.error(rid, -32602, "Invalid params")
        listed = tools.definitions(
            private=private,
            assistant=is_assistant(bot),
            dispatcher=group_create.is_dispatcher(bot),
            chat=capability.kind == "chat",
        ) + (
            agent_tools.definitions(
                group_lead=await group_manage.own_group(session, current, bot),
                # 讨论汇总那一轮：只列能用的几个（调用时 agent_tools.invoke 也会拦）。
                discussion=(task.payload or {}).get("work_mode") == DISCUSSION,
                ci=_webhook_on(request),
                verify=await retest.assigned(session, current),
                watching=bool(watch.of(current)),
                tiered=tiered,
            )
            if current
            else []
        )
        result = {} if method == "ping" else {"tools": listed}
    elif method == "tools/call":
        if (
            set(params) - {"name", "arguments"}
            or not isinstance(params.get("name"), str)
            or not isinstance(params.get("arguments", {}), dict)
        ):
            return mcp_rpc.error(rid, -32602, "Invalid params")
        name, arguments = params["name"], params.get("arguments", {})
        value: dict[str, Any] | str
        if name in agent_tools.NAMES and not (private and name in tools.PRIVATE_NAMES):
            value = (
                await agent_tools.invoke(
                    session,
                    current,
                    bot,
                    name,
                    arguments,
                    chat_task_id=task.id,
                    base_url=request.app.state.settings.public_base_url,
                    cipher=request.app.state.cipher,
                    # 发布卡发出前以被问的人的身份查发布范围，要签发业务系统令牌。
                    issuance=await _issuance(request) if name == "ask_human" else None,
                    tiered=tiered,
                )
                if current is not None
                else {"error": "not_in_task", "stop": True, "message": "这一轮不在做任务"}
            )
        else:
            value = await tools.invoke(
                session,
                capability,
                bot,
                name,
                arguments,
                cipher=request.app.state.cipher,
            )
        await session.commit()
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        result = {
            "content": [{"type": "text", "text": text}],
            "isError": not isinstance(value, str) and "error" in value,
        }
    else:
        return mcp_rpc.error(rid, -32601, "Method not found")
    return mcp_rpc.response({"jsonrpc": "2.0", "id": rid, "result": result})


@router.get(tools.API_PATH)
async def no_sse() -> Response:
    return Response(status_code=405, headers={"Allow": "POST", **mcp_rpc.NO_STORE})


@router.get(attachments.DOWNLOAD_PATH)
async def attachment_download(
    request: Request,
    token: str = Query("", max_length=4096),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """任务附件的限时下载链接：AI 员工用 read_attachment 取到，在节点上用 curl 下载。"""
    target = attachments.link_target(request.app.state.cipher, token, datetime.now(UTC))
    found = await session.get(WorkTaskAttachment, target) if target is not None else None
    row = await session.get(StoredObject, found.object_id) if found is not None else None
    # 伪造、过期、附件已删都是同一个回答。
    if row is None:
        raise ApiError(404, 404, "附件不存在或链接已过期")
    return await serve(request.app.state.settings, row)
