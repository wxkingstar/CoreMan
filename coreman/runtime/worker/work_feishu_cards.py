"""「以你的身份操作飞书文档」授权卡的点击：只认卡上点名的那个人本人。

调用方（`card_actions`）已核对卡片确实是这位员工发到这个会话的。身份取自这次点击的原始回调
（operator 的 open_id、user_id 与 tenant），之后以他的身份调飞书都要和它一致。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.chat.card_replies import CLICK_EVENT
from coreman.core.db.models import Bot, InboundEvent, WorkTaskFeishuGrant
from coreman.core.feishu_personal import inflow, policy, service
from coreman.core.feishu_personal.service import PersonalError
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import feishu_access as fa
from coreman.core.work_tasks.service import name_of
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker


def click_identity(inbound: InboundEvent) -> tuple[str, str, str] | None:
    """原始回调里点击人的 open_id、user_id、tenant：与落库的列、卡片所在会话都一致才算。"""
    raw = (inbound.payload or {}).get("raw")
    if not isinstance(raw, dict):
        return None
    header, source = raw.get("header") or {}, raw.get("event") or {}
    if not isinstance(header, dict) or not isinstance(source, dict):
        return None
    operator, context = source.get("operator") or {}, source.get("context") or {}
    if (
        header.get("event_type") != CLICK_EVENT
        or not header.get("app_id")
        or not isinstance(operator, dict)
        or not isinstance(context, dict)
        or context.get("open_chat_id") != inbound.chat_id
        or not operator.get("open_id")
        or not operator.get("user_id")
        or operator.get("open_id") != inbound.sender_open_id
        or operator.get("user_id") != inbound.sender_platform_user_id
    ):
        return None
    tenant = header.get("tenant_key") or operator.get("tenant_key")
    if not tenant:
        return None
    return str(operator["open_id"]), str(operator["user_id"]), str(tenant)


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb, _, raw_id = str(action.get("level") or "").partition(":")
    if verb not in ("approve", "decline"):
        return "ignored"
    try:
        grant_id = uuid.UUID(raw_id)
    except ValueError:
        return "ignored"
    if (
        str(action.get("task_id") or "") != f"{fa.CARD_PREFIX}{grant_id}"
        or ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    grant = await session.scalar(
        select(WorkTaskFeishuGrant)
        .where(WorkTaskFeishuGrant.id == grant_id, WorkTaskFeishuGrant.bot_id == bot.id)
        .with_for_update()
    )
    # 私信发的卡（chat_id 为空）：card_actions 已核对这张卡是按点击人的 user_id 直接发给他的。
    if grant is None or (grant.chat_id and grant.chat_id != inbound.chat_id):
        return "ignored"
    user = await clicker(session, inbound)
    identity = click_identity(inbound)
    if user is None or user.id != grant.user_id or identity is None:
        # 别人点的：不动，卡片照旧等本人。
        return "ignored"
    if grant.status != "asked":
        return "expired"
    if grant.expires_at <= utcnow():
        await fa.close(
            session,
            grant,
            "expired",
            "卡片过期没人点",
            f"{name_of(user)}点授权卡片时卡片已过期：可以再调一次 request_feishu_access，"
            "或改用别的办法。",
        )
        await _update(session, bot, inbound, "这张卡片已过期，没有授权。")
        return "work_feishu_grant_expired"
    if verb == "decline":
        await fa.close(
            session,
            grant,
            "declined",
            "本人不同意",
            f"{name_of(user)}不同意你以他的身份操作飞书文档：不要再请求，改用别的办法交付"
            "（例如交付文件），交付说明里写清楚。",
        )
        await _update(session, bot, inbound, f"{name_of(user)}没有同意，不会以你的身份操作飞书。")
        return "work_feishu_grant_declined"
    grant.open_id, grant.platform_user_id, grant.tenant_key = identity
    grant.chat_id = grant.chat_id or inbound.chat_id
    grant.click_task_id = ctx.task.id
    if await fa.personal(session, ctx.cipher, grant, ctx.task) is not None:
        await fa.activate(session, grant, user)
        await _update(session, bot, inbound, f"{name_of(user)}已同意，{bot.name}接着做。")
        return "work_feishu_grant_active"
    # 还没授权过这位员工的飞书应用，或授权不够：发起授权，链接只私信给他本人。
    try:
        app_id, _ = policy.app_credentials(ctx.cipher, bot)
    except ValueError:
        return await _app_missing(session, bot, inbound, grant)
    scope = policy.Scope(
        ctx.task,
        bot,
        user.id,
        identity[2],
        app_id,
        identity[0],
        identity[1],
        grant.chat_id,
        inbound,
    )
    try:
        begun = await service.begin_in_flow(
            session, ctx.cipher, scope, inflow.TARGET_LEVEL["general"]
        )
    except PersonalError as exc:
        if exc.code == "app_scope_discovery_permission_missing":
            return await _app_missing(
                session, bot, inbound, grant, "application:application:self_manage（查询自身权限）"
            )
        if exc.code not in (
            "app_send_permission_missing",
            "app_message_permission_missing",
            "authorization_unavailable",
            "feishu_app_unavailable",
        ):
            raise
        return await _app_missing(session, bot, inbound, grant)
    grant.status = "authorizing"
    grant.expires_at = utcnow() + fa.AUTH_TTL
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-feishu-grant:{grant.id}:auth",
        target={"user_id": identity[1]},
        payload={
            "card": inflow.link_card(
                begun["authorization_url"], "以你的身份操作飞书文档", "all_except_send", group=True
            ),
            "_dm_fallback": {
                "chat_id": grant.chat_id,
                "user_id": identity[1],
                "text": "我没法私信你发授权卡片，可能是你不在这个机器人的可用范围内，"
                "请联系机器人管理员。",
            },
        },
    )
    await _update(
        session,
        bot,
        inbound,
        f"{name_of(user)}已同意。还差一步：在和{bot.name}的私聊里点「一键授权」完成飞书授权，"
        "完成后自动接着做。",
    )
    return "work_feishu_grant_authorizing"


async def _app_missing(
    session: AsyncSession,
    bot: Bot,
    inbound: InboundEvent,
    grant: WorkTaskFeishuGrant,
    missing: str = "云文档、电子表格的用户权限",
) -> str:
    await fa.close(
        session,
        grant,
        "failed",
        "机器人的飞书应用权限不够",
        f"{bot.name}的飞书应用权限不够，没法以他的身份授权：用 report_stuck 请机器人管理员"
        f"在飞书开放平台给应用补上{missing}。",
    )
    await _update(
        session, bot, inbound, f"{bot.name}的飞书应用权限不够，暂时没法授权，已告诉它找管理员。"
    )
    return "work_feishu_grant_app_missing"


async def _update(session: AsyncSession, bot: Bot, inbound: InboundEvent, text: str) -> None:
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={
            "card": {
                "schema": "2.0",
                "header": {
                    "template": "grey",
                    "title": {"tag": "plain_text", "content": "以你的身份操作飞书文档"},
                },
                "body": {
                    "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]
                },
            }
        },
    )
