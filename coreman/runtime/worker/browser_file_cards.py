"""Only Feishu's verified action on the outbound card can sign a file decision."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.extensions import system_digest
from coreman.core.auth.private_mcp_turn import file_origin
from coreman.core.bus import outbox, tasks
from coreman.core.db.models import (
    Bot,
    ChatSession,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
)
from coreman.core.feishu_personal import browser_files as files
from coreman.core.feishu_personal import browser_receipts, policy
from coreman.core.systems_catalog import confirm, member
from coreman.core.systems_catalog.context import carried
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.personal_cards import card_owner_scope


async def handle(
    session: AsyncSession, ctx: TaskContext, bot: Bot, inbound: InboundEvent, action: dict[str, Any]
) -> str:
    if (
        ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    try:
        ref = uuid.UUID(action["level"].split(":")[0])
        original = await session.get(Task, int(action["task_id"].split(":")[1]))
        raw = inbound.payload["raw"]["event"]["action"]["value"]
        if (
            not original
            or original.bot_id != bot.id
            or original.status not in (*tasks.ACTIVE, "succeeded")
        ):
            return "ignored"
        scope = await card_owner_scope(session, original, inbound)
        if scope is None or not file_origin(scope):
            return "ignored"
        state = await session.get(InteractionState, ref, with_for_update=True)
        if (
            not state
            or state.kind != files.CARD_EVENT
            or state.bot_id != bot.id
            or state.status != "open"
        ):
            return "ignored"
        data = state.state
        sid = uuid.UUID(data["session_id"])
        kind = data["kind"]
        decision = files.choice(action, original.id, ref, kind)
        if (
            not decision
            or files.choice(raw, original.id, ref, kind) != decision
            or data["origin_task_id"] != original.id
            or str(scope.user_id) != data["user_id"]
            or scope.chat_id != data["chat_id"]
            or not data.get("card_key")
        ):
            return "ignored"
        sent = await session.scalar(
            select(OutboxItem.id).where(
                OutboxItem.bot_id == bot.id,
                OutboxItem.status == "sent",
                OutboxItem.dedupe_key == data["card_key"],
                OutboxItem.target["chat_id"].astext == scope.chat_id,
                OutboxItem.payload["_feishu_message_id"].astext
                == inbound.reply_context["message_id"],
            )
        )
        if not sent:
            return "ignored"
        chat = await session.get(ChatSession, (bot.id, scope.chat_id))
        system = await files.system_for(session, scope, sid, resume=True)
        if not system or chat is None or chat.relay_session_id != sid:
            return "ignored"
        name, args = files.open_request(state, ctx.cipher, scope, sid, system)
        registered = system_digest(system)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        return "ignored"
    if kind == "upload":
        # MCP serializes web and Feishu decisions. Only a signed, live click
        # can submit one. The background check can only read the resulting receipt.
        try:
            issuance = await member.issuance(
                ctx.cipher,
                ctx.settings_store,
                external_key=ctx.external_jwt_key,
                providers=ctx.business_token_providers,
            )
            answer = None
            if state.expires_at and state.expires_at > utcnow():
                async with await files.client_for(
                    session, issuance, scope, system, decision=(data["request_id"], kind, decision)
                ) as client:
                    answer = await files.invoke(
                        client, "personal_file_decide", {"request_id": data["request_id"]}
                    )
            if answer and answer.get("error") in files.ERROR_HINTS:
                code = answer["error"]
                await outbox.add(
                    session,
                    bot_id=bot.id,
                    platform="feishu",
                    kind="send",
                    target={"chat_id": scope.chat_id},
                    dedupe_key=f"browser-file:{ref}:notice:{code}",
                    payload={"text": files.ERROR_HINTS[code]},
                )
                return "pending"
            return await browser_receipts.reconcile(session, ref, issuance, answer)
        except Exception:
            await session.rollback()
            return "unknown"
    key = f"browser-file:{ref}"
    if state.expires_at is None or state.expires_at <= utcnow():
        state.status = "expired"
        outcome = "expired"
    else:
        # Claim before the first network operation. A lost answer must never replay a side effect.
        state.status = "submitted" if decision == "allow" else "cancelled"
        state.state = {
            **{k: v for k, v in data.items() if k != "enc"},
            confirm.RUN_TASK: ctx.task.id,
        }
        await session.commit()
        outcome = "unknown"
        try:
            issuance = await member.issuance(
                ctx.cipher,
                ctx.settings_store,
                external_key=ctx.external_jwt_key,
                providers=ctx.business_token_providers,
            )
            async with await files.client_for(
                session, issuance, scope, system, decision=(data["request_id"], kind, decision)
            ) as client:
                answer = await files.invoke(
                    client, "personal_file_decide", {"request_id": data["request_id"]}
                )
            if answer.get("kind") == kind and answer.get("state") in (
                "allowed",
                "declined",
                "expired",
            ):
                outcome = answer["state"]
            if outcome == "allowed" and decision == "allow":
                # Recheck actor, session, cancellation, system grants and principal after the click.
                original = await session.get(Task, original.id, populate_existing=True)
                if not original or original.status not in (*tasks.ACTIVE, "succeeded"):
                    raise ValueError("task_changed")
                scope = await policy.verified_origin_scope(session, original, data["user_id"])
                chat = await session.get(
                    ChatSession, (bot.id, scope.chat_id), populate_existing=True
                )
                fresh = await files.system_for(session, scope, sid, resume=True)
                if (
                    not chat
                    or chat.relay_session_id != sid
                    or not fresh
                    or registered != system_digest(fresh)
                    or state.expires_at <= utcnow()
                ):
                    raise ValueError("context_changed")
                result = await files.run(
                    session, issuance, scope, sid, fresh, name, args, replay=True
                )
                token = ctx.cipher.encrypt(
                    json.dumps({"tool": name, "result": result}, ensure_ascii=False),
                    files.result_aad(scope.bot.id, scope.user_id, sid, original.inbound_event_id),
                )
                await tasks.enqueue(
                    session,
                    tasks.NewTask(
                        bot_id=bot.id,
                        user_id=scope.user_id,
                        session_key=scope.chat_id,
                        kind="chat",
                        inbound_event_id=original.inbound_event_id,
                        dedupe_key=key + ":resume",
                        payload={
                            **carried(original.payload),
                            files.RESULT: token,
                            "serialize_session": True,
                            "stale_confirmed": True,
                        },
                    ),
                )
            elif outcome == "allowed":
                outcome = "unknown"
        except Exception:
            # Do not put remote exceptions, names or arguments in task logs.
            await session.rollback()
            state = await session.get(InteractionState, ref)
            if state is None:
                return "unknown"
            outcome = "unknown"
    title = {
        "expired": confirm.file_card_expiry(kind),
        "declined": "已拒绝",
        "unknown": "授权结果未确认，请到 MCP「我的权限」核对。",
        "allowed": "已允许，继续处理",
    }[outcome]
    await confirm.update_card(
        session, state, confirm.result_card("个人空间", "blue", title), dedupe_key=key + ":answer"
    )
    return outcome
