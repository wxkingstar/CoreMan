"""任务里以本人身份操作飞书文档的 MCP：一轮任务回合、本人在这件事里同意过（见 feishu_access）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api import mcp_rpc
from coreman.api.deps import get_session
from coreman.api.errors import ApiError
from coreman.core.db.models import ChatSession, Task
from coreman.core.feishu_personal import files
from coreman.core.work_tasks import feishu_access

router = APIRouter(tags=["work-feishu"])
MAX_BODY = 262_144


@router.post("/api/runtime/work-feishu/mcp")
async def mcp(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    if "origin" in request.headers:
        raise ApiError(403, 403, "Browser origins are not supported")
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or len(auth) > 4096:
        raise ApiError(401, 401, "Invalid work feishu capability")
    cipher = request.app.state.cipher
    try:
        capability = feishu_access.read_capability(cipher, auth[7:])
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ApiError(401, 401, "Invalid work feishu capability") from None
    task = await session.get(Task, capability.task_id, populate_existing=True)
    scope = (
        await feishu_access.usable(session, task, grant_id=capability.grant_id)
        if task is not None
        else None
    )
    if scope is None:
        raise ApiError(403, 403, "Granted task turn required")
    # 会话被重置（/new）之后，旧凭证不能接着用。
    base = await session.get(ChatSession, (scope.bot.id, scope.task.session_key))
    if base is None or base.relay_session_id != capability.session_id:
        raise ApiError(403, 403, "Task conversation changed")
    parsed = mcp_rpc.parse(await mcp_rpc.read_body(request, MAX_BODY), request.headers)
    if isinstance(parsed, Response):
        return parsed
    rid, method, params = parsed
    hello = mcp_rpc.hello(rid, method, params, "coreman-feishu-docs")
    if hello is not None:
        return hello
    result: dict[str, Any]
    if method in ("ping", "tools/list"):
        if params:
            return mcp_rpc.error(rid, -32602, "Invalid params")
        result = {} if method == "ping" else {"tools": feishu_access.definitions()}
    elif method == "tools/call":
        if (
            set(params) - {"name", "arguments"}
            or not isinstance(params.get("name"), str)
            or not isinstance(params.get("arguments", {}), dict)
        ):
            return mcp_rpc.error(rid, -32602, "Invalid params")
        try:
            value = await feishu_access.dispatch(
                session,
                cipher,
                scope,
                params["name"],
                params.get("arguments", {}),
                files.FileRelay(request.app.state.settings, cipher),
            )
        except Exception:
            # 上游异常可能带着令牌或文档内容，不进全局日志。
            await session.rollback()
            raise ApiError(502, 502, "Docs service unavailable") from None
        await session.commit()
        result = {
            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "isError": "error" in value,
        }
    else:
        return mcp_rpc.error(rid, -32601, "Method not found")
    return mcp_rpc.response({"jsonrpc": "2.0", "id": rid, "result": result})


@router.get("/api/runtime/work-feishu/mcp")
async def no_sse() -> Response:
    return Response(status_code=405, headers={"Allow": "POST", **mcp_rpc.NO_STORE})
