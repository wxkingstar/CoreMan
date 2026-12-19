"""Reconcile signed upload decisions. Reading a receipt never issues an upload or a decision."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.auth.private_mcp_turn import file_origin, files_enabled
from coreman.core.bus import tasks
from coreman.core.db.models import BusinessSystem, ChatSession, InteractionState, Task
from coreman.core.feishu_personal import browser_files as files
from coreman.core.feishu_personal import policy
from coreman.core.systems_catalog import confirm, service
from coreman.core.systems_catalog.context import carried
from coreman.core.timeutils import utcnow


async def reconcile(
    session: AsyncSession,
    ref: uuid.UUID,
    issuance: service.Issuance,
    answer: dict[str, Any] | None = None,
) -> str:
    state = await session.get(InteractionState, ref)
    if not state or state.kind != files.CARD_EVENT or state.status not in ("open", "expired"):
        return "ignored"
    data = state.state
    if (
        data.get("kind") != "upload"
        or not data.get("job_id")
        or not data.get("enc")
        or not state.expires_at
        or state.expires_at + confirm.FILE_RECEIPT_GRACE <= utcnow()
    ):
        return "ignored"
    job = data["job_id"]
    sid = uuid.UUID(data["session_id"])

    async def origin() -> tuple[policy.Scope, BusinessSystem]:
        original = await session.get(Task, data["origin_task_id"], populate_existing=True)
        if (
            not original
            or original.bot_id != state.bot_id
            or original.status not in (*tasks.ACTIVE, "succeeded")
        ):
            raise ValueError("task_changed")
        scope = await policy.verified_origin_scope(session, original, data["user_id"])
        chat = await session.get(ChatSession, (scope.bot.id, scope.chat_id), populate_existing=True)
        if (
            not file_origin(scope)
            or scope.chat_id != data["chat_id"]
            or not chat
            or chat.relay_session_id != sid
        ):
            raise ValueError("session_changed")
        system = await files.system_for(session, scope, sid, resume=True)
        if not system:
            raise ValueError("permission_changed")
        files.open_request(state, issuance.cipher, scope, sid, system)
        return scope, system

    scope, system = await origin()
    # Only a verified card click can provide a decision. Pollers have read-only proofs.
    choice = None
    if answer and answer.get("kind") == "upload" and answer.get("job_id") == job:
        choice = answer.get("state")
    result: dict[str, Any] = {}
    if choice not in ("declined", "expired"):
        async with await files.client_for(session, issuance, scope, system) as client:
            result = await files.invoke(client, "file_status", {"job_id": job})
        if result.get("job_id") != job or result.get("state") in files.CHALLENGES:
            return "pending"
        choice = result.get("decision", choice)
    if choice not in ("allowed", "declined", "expired"):
        return "pending"
    # Serialize the receipt, continuation and card update in one transaction. A
    # simultaneous click may already have finished while the HTTP call was in flight.
    current = await session.get(InteractionState, ref, with_for_update=True, populate_existing=True)
    if (
        not current
        or current.status not in ("open", "expired")
        or current.state.get("job_id") != job
        or current.state.get("request_id") != data["request_id"]
        or current.state.get("enc") != data["enc"]
    ):
        return "ignored"
    scope, _ = await origin()
    key = f"browser-file:{ref}"
    if choice == "allowed":
        token = issuance.cipher.encrypt(
            json.dumps({"tool": "file_status", "result": result}),
            files.result_aad(scope.bot.id, scope.user_id, sid, scope.task.inbound_event_id),
        )
        await tasks.enqueue(
            session,
            tasks.NewTask(
                bot_id=scope.bot.id,
                user_id=scope.user_id,
                session_key=scope.chat_id,
                kind="chat",
                inbound_event_id=scope.task.inbound_event_id,
                dedupe_key=key + ":resume",
                payload={
                    **carried(scope.task.payload),
                    files.RESULT: token,
                    "serialize_session": True,
                    "stale_confirmed": True,
                },
            ),
        )
    current.status = {"allowed": "submitted", "declined": "cancelled", "expired": "expired"}[choice]
    current.state = {k: v for k, v in data.items() if k != "enc"}
    if choice == "expired":
        current.state = {**current.state, "receipt_closed": True}
    message = {
        "declined": "已拒绝本次上传。",
        "expired": "本次上传确认已过期，请重新核对文件和网页。",
        "allowed": {
            "attached": "文件已交给网页，请核对网站预览。",
            "failed": "已允许，但上传失败。请查看传输记录。",
            "outcome_unknown": "上传结果未确认，请先核对网站记录，避免重复上传。",
            "cancelled": "本次上传已停止。",
            "expired": "上传任务已到期，请先核对网站记录。",
        }.get(str(result.get("state")), "已允许，正在处理。请在传输记录中核对结果。"),
    }[choice]
    await confirm.update_card(
        session,
        current,
        confirm.result_card("个人空间", "blue", message),
        dedupe_key=key + ":answer",
    )
    return str(choice)


async def tick(factory: async_sessionmaker[AsyncSession], issuance: service.Issuance) -> int:
    if not files_enabled():
        return 0
    async with factory() as session:
        refs = list(
            await session.scalars(
                select(InteractionState.id)
                .where(
                    InteractionState.kind == files.CARD_EVENT,
                    InteractionState.status.in_(("open", "expired")),
                    InteractionState.expires_at > utcnow() - confirm.FILE_RECEIPT_GRACE,
                )
                .order_by(InteractionState.expires_at)
            )
        )
    done = 0
    for ref in refs:
        async with factory() as session:
            try:
                async with asyncio.timeout(8):
                    # Multiple workers can see the same row. Take only a short
                    # database lock and release it before contacting SSO or MCP.
                    state = await session.get(
                        InteractionState, ref, with_for_update={"skip_locked": True}
                    )
                    if (
                        not state
                        or state.status not in ("open", "expired")
                        or state.state.get("kind") != "upload"
                        or not state.state.get("enc")
                    ):
                        continue
                    now = utcnow().timestamp()
                    if state.state.get("receipt_after", 0) > now:
                        continue
                    state.state = {**state.state, "receipt_after": now + 10}
                    await session.commit()
                    outcome = await reconcile(session, ref, issuance)
                    if outcome in ("allowed", "declined", "expired"):
                        await session.commit()
                        done += 1
            except Exception:
                # Fail closed per card. Retry on a later tick, without logging private data.
                await session.rollback()
    return done
