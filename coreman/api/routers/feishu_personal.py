"""Owner-scoped personal MCP and interactive management of the caller's Feishu grants."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api import mcp_rpc
from coreman.api.deps import current_user, get_session, via_bot_token
from coreman.api.errors import ApiError, not_found
from coreman.api.routers.objects import serve
from coreman.api.security import verify_csrf
from coreman.core import personal_schedules as schedules
from coreman.core.assistants import compiling, extension_tools
from coreman.core.assistants import tools as assistant_tools
from coreman.core.assistants.approvals import tower
from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import Bot, ChatSession, FeishuPersonalGrant, StoredObject, User
from coreman.core.feishu_personal import browser_files, files, policy, service, tools

router = APIRouter(tags=["feishu-personal"])
# Mail bodies, sheet rows and document paragraphs arrive as tool arguments.
MAX_BODY = 262_144
# 无人在场的轮次调本人定时任务工具时的答复（代码与授权工具、设置工具在这类轮次里的相同）。
SCHEDULE_OWNER_TURN = {
    "error": "owner_turn_required",
    "hint": "Nobody is present in this turn. Scheduled tasks are created, changed or listed only"
    " when the owner asks for it in the private chat; tell the owner what you would schedule.",
}


@router.post("/api/runtime/feishu-personal/mcp")
async def mcp(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    """One owner's personal tools for one task: a private chat turn or an owner-only job.

    Feishu tools are further fenced by the grant generation the capability was issued for;
    a revoked, reselected or re-bound grant makes them report `authorization_changed` while
    the owner's schedule tools keep working for the rest of the turn.
    """
    if "origin" in request.headers:
        raise ApiError(403, 403, "Browser origins are not supported")
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or len(auth) > 4096:
        raise ApiError(401, 401, "Invalid personal capability")
    cipher = request.app.state.cipher
    try:
        capability = policy.read_capability(cipher, auth[7:])
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ApiError(401, 401, "Invalid personal capability") from None
    try:
        scope = await policy.capability_scope(session, capability.task_id, capability.actor)
    except (ValueError, KeyError, TypeError):
        raise ApiError(403, 403, "Verified private owner task required") from None
    if scope.scheduled != (capability.session_id is None):
        raise ApiError(403, 403, "Verified private owner task required")
    if not scope.scheduled:
        # Session then grant is also the worker opening lock order. Hold both through
        # dispatch/commit: a reset cannot acknowledge while an older operation still runs.
        base = await session.get(
            ChatSession, (scope.bot.id, scope.task.session_key), with_for_update=True
        )
        if base is None or base.relay_session_id != capability.session_id:
            raise ApiError(403, 403, "Private conversation changed")
    try:
        grant = await service.existing_row(session, cipher, scope)
        # Revalidate task cancellation after waiting for competing transactions.
        await policy.capability_scope(session, capability.task_id, capability.actor)
    except (ValueError, service.PersonalError):
        raise ApiError(403, 403, "Private authorization changed") from None
    current = (grant.context_epoch if grant else policy.NO_GRANT_EPOCH) == capability.epoch
    assistant = is_assistant(scope.bot)
    # 个人助理这一轮能用哪几组自有工具，由任务类型决定（子任务只有 knowledge 与 subtask）。
    groups = assistant_tools.groups_for(scope.task.kind) if assistant else ()
    # 所有者没授权消息时，平台自己派的每日整理不带任何飞书工具。
    personal = not (assistant and await compiling.offline(session, scope.bot, scope.task, grant))
    parsed = mcp_rpc.parse(await mcp_rpc.read_body(request, MAX_BODY), request.headers)
    if isinstance(parsed, Response):
        return parsed
    rid, method, params = parsed
    hello = mcp_rpc.hello(rid, method, params, "coreman-feishu-personal")
    if hello is not None:
        return hello
    result: dict[str, Any]
    if method in ("ping", "tools/list"):
        if params:
            return mcp_rpc.error(rid, -32602, "Invalid params")
        live = grant if current else None
        level: str | None = None
        granted: set[str] = set()
        if live is not None and live.status == "connected" and live.token_enc:
            level = live.authorization_level
            granted = set(live.requested_scopes or []) & set(live.scopes or [])
        elif live is not None and live.status == "pending" and not scope.scheduled:
            # List what was asked for, so the tools are there once the owner confirms.
            level, granted = live.authorization_level, set(live.requested_scopes or [])
        definitions = tools.definitions(
            auth=current and not scope.scheduled,
            # 无人在场的一轮（平台来源的轮次、审批结果回合）：授权工具只列查询。
            owner_present=not scope.unattended,
            level=level,
            scopes=granted,
            shared_run=scope.shared_run,
        )
        if assistant:
            # 个人助理：写类工具改为提交审批（没有 approval 组的轮次不列出），另加助理自有的工具。
            definitions = assistant_tools.definitions(definitions, groups=groups, personal=personal)
            if personal and current:
                definitions += await extension_tools.definitions(
                    session, scope, capability.session_id
                )
        # 本人定时任务只在所有者亲自发起的轮次里有：无人在场的轮次（交回、审批结果、下班整理、
        # 冷启动的口吻样本）输入可能来自别人，不能替所有者建定时任务，所以不列出。
        if not scope.scheduled and not scope.unattended:
            definitions += schedules.definitions()
        if (
            current
            and personal
            and await browser_files.system_for(session, scope, capability.session_id)
        ):
            definitions.append(browser_files.definition(scope))
        result = {} if method == "ping" else {"tools": definitions}
    elif method == "tools/call":
        if (
            set(params) - {"name", "arguments"}
            or not isinstance(params.get("name"), str)
            or not isinstance(params.get("arguments", {}), dict)
        ):
            return mcp_rpc.error(rid, -32602, "Invalid params")
        name, arguments = params["name"], params.get("arguments", {})
        try:
            if name in schedules.TOOLS:
                value = (
                    dict(SCHEDULE_OWNER_TURN)
                    if scope.unattended
                    else await schedules.dispatch(session, scope, name, arguments)
                )
            elif assistant and assistant_tools.group_of(name) in assistant_tools.LOCAL_GROUPS:
                # 知识库、待跟进、设置、子任务与口吻页都在平台自己的库里、不调飞书：授权换代之后
                # 同一轮里照常可用，所以排在授权代数判断之前。这一轮有没有这个组仍由 dispatch 按
                # groups 把关。
                value = await assistant_tools.dispatch(
                    assistant_tools.Context(session, cipher, scope),
                    name,
                    arguments,
                    groups=groups,
                    personal=personal,
                )
            elif not current:
                value = {"error": "authorization_changed"}
            elif personal and name == browser_files.TOOL:
                from coreman.api.routers.systems_catalog import issuance

                value = await browser_files.dispatch(
                    session, await issuance(request), scope, capability.session_id, arguments
                )
            elif assistant and personal and name in extension_tools.TOOLS:
                from coreman.api.routers.systems_catalog import issuance

                value = await extension_tools.dispatch(
                    session,
                    cipher,
                    scope,
                    capability.session_id,
                    name,
                    arguments,
                    lambda: issuance(request),
                    tower.config(request.app.state.settings),
                )
            else:
                relay = files.FileRelay(request.app.state.settings, cipher)
                if assistant:
                    value = await assistant_tools.dispatch(
                        assistant_tools.Context(
                            session, cipher, scope, relay, tower.config(request.app.state.settings)
                        ),
                        name,
                        arguments,
                        groups=groups,
                        personal=personal,
                    )
                else:
                    value = await tools.dispatch(session, cipher, scope, name, arguments, relay)
        except service.PersonalError as exc:
            value = exc.payload()
        except Exception:
            # Do not let an upstream exception enter the global traceback logger: it
            # can contain OAuth response bodies, authorization URLs or credentials.
            await session.rollback()
            raise ApiError(502, 502, "Personal data service unavailable") from None
        # Identity mismatch and expired/revoked authorization clear persisted secrets.
        await session.commit()
        result = {
            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "isError": "error" in value,
        }
    else:
        return mcp_rpc.error(rid, -32601, "Method not found")
    return mcp_rpc.response({"jsonrpc": "2.0", "id": rid, "result": result})


@router.get("/api/runtime/feishu-personal/mcp")
async def no_sse() -> Response:
    return Response(status_code=405, headers={"Allow": "POST", **mcp_rpc.NO_STORE})


async def _sealed_owner(
    session: AsyncSession, relay: files.FileRelay, kind: str, token: str
) -> tuple[files.Claims, FeishuPersonalGrant]:
    # One answer for forged, expired and revoked links: nothing to learn from the difference.
    try:
        claims = relay.open(kind, token)
    except ValueError:
        raise not_found("链接无效或已过期") from None
    grant = await session.get(
        FeishuPersonalGrant, (claims.bot_id, claims.user_id), populate_existing=True
    )
    if grant is None or not files.current(grant, claims):
        raise not_found("链接无效或已过期")
    return claims, grant


@router.get(files.DOWNLOAD_PATH + "{token}")
async def personal_download(
    token: str, request: Request, session: AsyncSession = Depends(get_session)
) -> Response:
    """A file a personal tool fetched from Feishu, for the agent to download with curl."""
    relay = files.FileRelay(request.app.state.settings, request.app.state.cipher)
    claims, _ = await _sealed_owner(session, relay, "download", token)
    try:
        row = await session.get(StoredObject, uuid.UUID(str(claims.extra["o"])))
    except (KeyError, ValueError):
        row = None
    if row is None or row.expires_at <= datetime.now(UTC):
        raise not_found("文件不存在或已过期")
    return await serve(request.app.state.settings, row)


@router.put(files.UPLOAD_PATH + "{token}")
async def personal_upload(
    token: str, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """The agent PUTs a local file here; the returned upload ID goes to the send tools."""
    if "origin" in request.headers:
        raise ApiError(403, 403, "Browser origins are not supported")
    relay = files.FileRelay(request.app.state.settings, request.app.state.cipher)
    claims, grant = await _sealed_owner(session, relay, "upload", token)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > files.UPLOAD_LIMIT:
        raise ApiError(413, 413, "文件超过 30 MB")

    async def body() -> AsyncIterator[bytes]:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > files.UPLOAD_LIMIT:
                raise ApiError(413, 413, "文件超过 30 MB")
            yield chunk

    row = await relay.save(
        session, body(), filename=str(claims.extra.get("n") or "file"), mime=str(claims.extra["c"])
    )
    if row.size == 0:
        raise ApiError(400, 400, "文件为空")
    upload_id = relay.upload_id(grant, row)
    await session.commit()
    return {"upload_id": upload_id, "filename": row.filename, "size": row.size}


async def interactive_user(request: Request, actor: User = Depends(current_user)) -> User:
    login = getattr(request.state, "admin_session", None)
    if via_bot_token(request) or login is None or login.user_id != actor.id:
        raise ApiError(403, 403, "Interactive login required")
    return actor


@router.get("/api/me/feishu-authorizations")
async def authorizations(
    request: Request,
    response: Response,
    actor: User = Depends(interactive_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    rows = (
        await session.execute(
            select(FeishuPersonalGrant, Bot.name)
            .join(Bot, Bot.id == FeishuPersonalGrant.bot_id)
            .where(FeishuPersonalGrant.user_id == actor.id)
            .order_by(Bot.name, Bot.id)
        )
    ).all()
    response.headers.update(mcp_rpc.NO_STORE)
    return {
        "code": 0,
        "data": {
            "items": [
                {
                    **(state := service._state(grant, request.app.state.cipher)),
                    "bot_id": str(grant.bot_id),
                    "bot_name": name,
                    "status": (
                        "expired"
                        if grant.status in ("pending", "selecting")
                        and grant.pending_expires_at
                        and grant.pending_expires_at <= datetime.now(UTC)
                        else state["status"]
                    ),
                    "scopes": list(grant.scopes or []),
                    "authorization_level": grant.authorization_level,
                    "requested_scopes": list(grant.requested_scopes or []),
                    "missing_scopes": sorted(
                        set(grant.requested_scopes or []) - set(grant.scopes or [])
                    )
                    if grant.status == "connected"
                    else [],
                    "expires_at": (
                        (
                            grant.pending_expires_at
                            if grant.status in ("pending", "selecting")
                            else grant.expires_at
                        ).isoformat()
                        if (
                            grant.pending_expires_at
                            if grant.status in ("pending", "selecting")
                            else grant.expires_at
                        )
                        else None
                    ),
                }
                for grant, name in rows
            ]
        },
    }


@router.delete("/api/me/feishu-authorizations/{bot_id}", dependencies=[Depends(verify_csrf)])
async def revoke(
    bot_id: uuid.UUID,
    request: Request,
    response: Response,
    actor: User = Depends(interactive_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    result = await service.revoke_grant(session, bot_id, actor.id, request.app.state.cipher)
    await session.commit()
    response.headers.update(mcp_rpc.NO_STORE)
    return {"code": 0, "data": {"ok": True, "remote_revoked": result["remote_revoked"]}}
