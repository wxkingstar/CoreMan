"""Human-only Feishu cards (consent, schedule confirmation), bound to a verified origin.

Consent cards live in a verified private chat; schedule confirmations may also live in the group
where the owner asked for the task, and only the owner's click there counts.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import feishu_open
from coreman.core import personal_schedules as schedules
from coreman.core.bus import outbox, tasks
from coreman.core.chat.identity import resolve_speaker
from coreman.core.db.models import Bot, InboundEvent, InteractionState, Task, User
from coreman.core.errors import ApiError
from coreman.core.feishu_personal import policy, service
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.context import TaskContext

OPTIONS = (
    ("all", "全部权限，可代发消息"),
    ("all_except_send", "全部权限，不代发消息"),
    ("messages_readonly", "仅读消息"),
    ("no_messages", "除消息外全部权限"),
)


def selection_card(task_id: int, *, remote_revoked: bool = True) -> dict[str, Any]:
    elements: list[dict[str, Any]] = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": f"{index}. {title}"},
            "type": "primary" if index == 1 else "default",
            "width": "fill",
            "behaviors": [
                {
                    "type": "callback",
                    "value": {
                        "task_id": f"personal:{task_id}",
                        "level": level,
                        "event_key": "personal_authorize",
                    },
                }
            ],
        }
        for index, (level, title) in enumerate(OPTIONS, 1)
    ]
    note = "10 分钟内有效 · " + service.RETENTION_NOTICE
    if not remote_revoked:
        note += "\n旧授权已停用，飞书端撤销未确认。"
    elements.append({"tag": "markdown", "content": f"<font color='grey'>{note}</font>"})
    return {
        "schema": "2.0",
        "header": {
            "template": "turquoise",
            "title": {"tag": "plain_text", "content": "连接飞书"},
        },
        "body": {"elements": elements},
    }


async def card_owner_scope(
    session: AsyncSession, original: Task, inbound: InboundEvent
) -> policy.Scope | None:
    """The clicker must be the verified private-chat speaker of `original`, in that chat.

    Callers must separately check that the card was sent by us to this chat and that
    `original` is the kind of task their card belongs to.
    """
    speaker = await resolve_speaker(
        session, platform="feishu", platform_user_id=inbound.sender_platform_user_id or ""
    )
    if not speaker.known or speaker.user_id is None:
        return None
    scope = await policy.verified_origin_scope(session, original, str(speaker.user_id))
    raw = inbound.payload.get("raw") or {}
    header, event = raw.get("header") or {}, raw.get("event") or {}
    operator, context = event.get("operator") or {}, event.get("context") or {}
    if (
        header.get("event_type") != "card.action.trigger"
        or header.get("app_id") != scope.app_id
        or (header.get("tenant_key") or operator.get("tenant_key")) != scope.tenant_key
        or inbound.chat_id != scope.chat_id
        or context.get("open_chat_id") != scope.chat_id
        or context.get("open_message_id") != inbound.reply_context.get("message_id")
        or operator.get("user_id") != scope.platform_user_id
        or operator.get("open_id") != scope.open_id
        or inbound.sender_open_id != scope.open_id
    ):
        return None
    return scope


async def group_card_scope(
    session: AsyncSession, original: Task, inbound: InboundEvent
) -> schedules.GroupOrigin | None:
    """群里的确认卡片：点的人必须就是 `original` 那条群消息的发言人，在同一个群里点。

    调用方另行核验卡片确实是我们发到这个群的。
    """
    speaker = await resolve_speaker(
        session, platform="feishu", platform_user_id=inbound.sender_platform_user_id or ""
    )
    if not speaker.known or speaker.user_id is None:
        return None
    try:
        scope = await schedules.verified_group_origin(session, original, str(speaker.user_id))
    except ValueError:
        return None
    raw = inbound.payload.get("raw") or {}
    header, event = raw.get("header") or {}, raw.get("event") or {}
    operator, context = event.get("operator") or {}, event.get("context") or {}
    if (
        header.get("event_type") != "card.action.trigger"
        or inbound.chat_id != scope.chat_id
        or context.get("open_chat_id") != scope.chat_id
        or context.get("open_message_id") != inbound.reply_context.get("message_id")
        or operator.get("user_id") != inbound.sender_platform_user_id
        or operator.get("open_id") != inbound.sender_open_id
        or operator.get("user_id") not in scope.sender_ids
        or operator.get("open_id") not in scope.sender_ids
    ):
        return None
    return scope


async def handle_selection(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    """Called only after CardActionHandler proves this card was sent to this chat."""
    level = action.get("level")
    if level not in {option[0] for option in OPTIONS}:
        return "ignored"
    try:
        original = await session.get(Task, int(str(action["task_id"]).split(":")[1]))
        if (
            original is None
            or original.bot_id != bot.id
            or original.kind != "chat"
            or original.status != "succeeded"
            or original.cancel_requested_at
            or not (original.result or {}).get("personal_authorization_flow")
            or original.payload.get("collaboration_id")
            or original.payload.get("collaboration_phase")
            or ctx.task.kind != "card_action"
            or ctx.task.status not in tasks.ACTIVE
            or ctx.task.cancel_requested_at
            or inbound.platform != "feishu"
            or inbound.kind != "card_action"
            or inbound.bot_id != bot.id
        ):
            return "ignored"
        scope = await card_owner_scope(session, original, inbound)
        if scope is None:
            return "ignored"
    except (ValueError, TypeError, KeyError, AttributeError):
        return "ignored"
    choice = str(next(i for i, option in enumerate(OPTIONS, 1) if option[0] == level))
    title = next(option[1] for option in OPTIONS if option[0] == level)
    try:
        result = await service.choose_authorization(
            session,
            ctx.cipher,
            scope,
            choice,
            selection_task_id=original.id,
        )
        elements = [
            {
                "tag": "markdown",
                "content": f"**已选择：{title}**\n授权后会自动继续。",
            },
            {
                "tag": "button",
                "type": "primary",
                "text": {"tag": "plain_text", "content": "前往飞书授权"},
                "behaviors": [
                    {
                        "type": "open_url",
                        "default_url": feishu_open.webpage(result["authorization_url"]),
                    }
                ],
            },
        ]
        outcome = "personal_authorization_pending"
    except (service.PersonalError, ValueError) as exc:
        if getattr(exc, "code", "") == "selection_required":
            # Do not overwrite a newer successful link on a double-click or replay.
            return "expired"
        ctx.log.warning(
            "personal_authorization_unavailable",
            level=level,
            code=getattr(exc, "code", type(exc).__name__),
            upstream_code=getattr(exc, "upstream_code", None),
        )
        text = "暂时无法生成授权链接，请稍后重新发送“连接飞书”。"
        if getattr(exc, "code", "") == "app_scope_discovery_permission_missing":
            text = (
                "应用缺少权限查询能力，请管理员开通 application:application:self_manage "
                "后重试，或重新连接并选择仅读消息。"
            )
        elif getattr(exc, "code", "") == "app_send_permission_missing":
            text = (
                "应用尚未开通以本人身份发送消息的权限，请管理员开通 "
                "im:message 和 im:message.send_as_user 后重试，或重新连接并选择其他范围。"
            )
        elements = [{"tag": "markdown", "content": text}]
        outcome = "personal_authorization_unavailable"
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
                "header": {"title": {"tag": "plain_text", "content": "飞书授权"}},
                "body": {"elements": elements},
            }
        },
    )
    return outcome


async def _schedule_card(session: AsyncSession, bot: Bot, inbound: InboundEvent, text: str) -> None:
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
                "header": {"title": {"tag": "plain_text", "content": "定时任务"}},
                "body": {"elements": [{"tag": "markdown", "content": text}]},
            }
        },
    )


async def handle_schedule(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    """本人确认或取消模型拟好的定时任务。只有卡片所在私聊或群里的本人点了才算数。"""
    verb, _, state_id = str(action.get("level") or "").partition(":")
    if verb not in ("confirm", "cancel"):
        return "ignored"
    try:
        original = await session.get(Task, int(str(action["task_id"]).split(":")[1]))
        if (
            original is None
            or original.bot_id != bot.id
            or original.kind not in policy.PRIVATE_TURN_KINDS
            or original.payload.get("collaboration_id")
            or original.payload.get("collaboration_phase")
            or ctx.task.kind != "card_action"
            or ctx.task.status not in tasks.ACTIVE
            or ctx.task.cancel_requested_at
            or inbound.platform != "feishu"
            or inbound.kind != "card_action"
            or inbound.bot_id != bot.id
        ):
            return "ignored"
        origin = await session.get(InboundEvent, original.inbound_event_id)
        scope: policy.Scope | schedules.GroupOrigin | None = (
            await group_card_scope(session, original, inbound)
            if origin is not None and origin.chat_type == "group"
            else await card_owner_scope(session, original, inbound)
        )
        if scope is None:
            return "ignored"
        state = await session.scalar(
            select(InteractionState)
            .where(
                InteractionState.id == uuid.UUID(state_id),
                InteractionState.kind == schedules.KIND,
                InteractionState.bot_id == bot.id,
            )
            .with_for_update()
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return "ignored"
    draft = state.state if state else {}
    if (
        state is None
        or draft.get("user_id") != str(scope.user_id)
        or draft.get("chat_id") != scope.chat_id
        or draft.get("origin_task_id") != original.id
        or draft.get("platform", "feishu") != "feishu"
    ):
        return "ignored"
    result, text = await settle(
        session, ctx, bot, state, user_id=scope.user_id, chat_id=scope.chat_id, verb=verb
    )
    if text:
        await _schedule_card(session, bot, inbound, text)
    return result


async def settle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    state: InteractionState,
    *,
    user_id: uuid.UUID,
    chat_id: str,
    verb: str,
) -> tuple[str, str]:
    """两个平台共用：按本人的点击确认或取消草稿，返回 (结果, 要换到卡片上的文字)。

    调用方已证明点击者就是草稿的本人、点在草稿来源的那个私聊或群里。
    """
    draft = state.state
    action = draft.get("action") or "create"
    title = schedules.ACTION_TITLES.get(action, "创建")
    name = str(draft.get("name") or "")
    now = utcnow()
    if state.status != "open" or (state.expires_at is not None and state.expires_at <= now):
        # 重复点击或回放：不覆盖已经给出的结果。
        if state.status in ("submitted", "cancelled"):
            return "expired", ""
        state.status = "expired"
        return "expired", f"这张确认卡片已过期，没有{title}定时任务。需要的话请重新告诉我。"
    if verb == "cancel":
        state.status = "cancelled"
        return "personal_schedule_cancelled", f"已取消，没有{title}「{name}」。"
    actor = await session.get(User, user_id, with_for_update=True, populate_existing=True)
    try:
        if actor is None:
            raise ApiError(403, 403, "reminder_actor_unavailable")
        job = await schedules.apply_confirmed(session, bot, actor, chat_id, draft, now)
    except schedules.ScheduleError as exc:
        state.status = "cancelled"
        return "personal_schedule_rejected", f"没有{title}「{name}」：{exc.message}"
    except ApiError:
        state.status = "cancelled"
        return (
            "personal_schedule_rejected",
            f"没有{title}「{name}」：你当前不能使用这个机器人的定时任务。",
        )
    state.status = "submitted"
    manage = ctx.public_base_url.rstrip("/") + "/self-reminders"
    targets = draft.get("recipient_labels") or [schedules.SELF_LABEL]
    delivered = (
        (schedules.SELF_IN_GROUP if draft.get("chat_type") == "group" else "结果只发到这个私聊。")
        if targets == [schedules.SELF_LABEL]
        else "结果发给：" + "、".join(targets) + "。"
    )
    return (
        "personal_schedule_" + {"create": "created", "update": "updated"}.get(action, "resumed"),
        f"**已{title}定时任务「{job.name}」**\n执行时间："
        + schedules.describe(job.schedule_kind, job.cron_expression, job.run_at, job.timezone)
        + f"\n下次运行：{schedules.shown(job.next_run_at, job.timezone)}"
        + f"\n{delivered}[查看或管理]({manage})",
    )
