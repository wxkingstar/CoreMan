"""私聊里建任务的确认卡点击：只有提议时私聊里的那个人点才算，点确认后按暂存的草稿建任务。

调度员私聊里的建任务群（`state.mode = "group"`）也走这里：确认后建任务、建群、开工。
调度员替人切换运行时（`state.mode = "runtime_switch"`）也是：确认后给勾着的员工排切换作业。

调用方（`card_actions`）已核对卡片确实是我们发到这个会话的。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox, tasks
from coreman.core.db.models import Bot, InboundEvent, InteractionState, Task, User
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    chat_create,
    execute,
    flow,
    group_create,
    runtime_switch,
)
from coreman.core.work_tasks.service import WorkTaskError
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.work_task_cards import clicker


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    verb, _, rest = str(action.get("level") or "").partition(":")
    raw_id, _, variant = rest.partition(":")
    if verb not in ("confirm", "cancel") or variant not in ("", "group"):
        return "ignored"
    try:
        origin = await session.get(Task, int(str(action["task_id"]).split(":")[1]))
        state_id = uuid.UUID(raw_id)
    except (KeyError, ValueError, IndexError):
        return "ignored"
    if (
        origin is None
        or origin.bot_id != bot.id
        or ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    user = await clicker(session, inbound)
    state = await session.scalar(
        select(InteractionState)
        .where(
            InteractionState.id == state_id,
            InteractionState.kind == chat_create.KIND,
            InteractionState.bot_id == bot.id,
        )
        .with_for_update()
    )
    draft = state.state if state else {}
    if (
        state is None
        or user is None
        or draft.get("user_id") != str(user.id)
        or draft.get("chat_id") != inbound.chat_id
        or draft.get("origin_task_id") != origin.id
    ):
        return "ignored"
    if draft.get("mode") == runtime_switch.MODE:
        return await _runtime_switch(session, bot, inbound, state, user, verb, action)
    if state.status != "open":
        return "expired"
    if state.expires_at is not None and state.expires_at <= utcnow():
        state.status = "expired"
        await _update(
            session,
            bot,
            inbound,
            _note_card("这张确认卡已过期，没有建任务。" + group_create.leftover(draft)),
        )
        return "expired"
    if verb == "cancel":
        state.status = "cancelled"
        await _update(
            session, bot, inbound, _note_card("已取消，没有建任务。" + group_create.leftover(draft))
        )
        return "work_task_create_cancelled"
    if draft.get("mode") == group_create.MODE:
        if "group" in draft:
            # 原来是选要不要建群的卡，已经点过「建群开工」：卡片换掉之前又点到的旧按钮，
            # 「不建群」的不算，「建群开工」的按备好的名单。
            if variant != "group":
                return "ignored"
            if "bots" not in (action.get("selected") or {}):
                action = {**action, "selected": {"bots": [b["id"] for b in draft["bots"]]}}
        return await _create_group(session, ctx, bot, inbound, state, user, action)
    if variant == "group":
        # 私聊建任务的卡上选了「建群开工」：只认调度员出卡时备好的名单，按建群流程走。
        if "group" not in draft or not group_create.is_dispatcher(bot):
            return "ignored"
        state.state = group_create.as_group_state(draft)
        picked = {"bots": [b["id"] for b in state.state["bots"]], "people": []}
        return await _create_group(
            session, ctx, bot, inbound, state, user, {**action, "selected": picked}
        )
    try:
        async with session.begin_nested():
            row = await chat_create.create(session, state, user, bot)
    except WorkTaskError as exc:
        state.status = "cancelled"
        await _update(session, bot, inbound, _note_card(f"没有建成：{exc.message}"))
        return "work_task_create_failed"
    state.status = "submitted"
    # 私聊里点确认就是要开工：派给 AI 员工的马上开工（与任务页「现在开工」相同），开不了照样留着。
    failed = await execute.start_now(session, row, user)
    await flow.settle(
        session,
        row,
        before_ask=None,
        before_status="",
        actor_id=user.id,
        base_url=ctx.public_base_url,
    )
    line = await chat_create.done_line(session, row, failed)
    await _update(session, bot, inbound, cards.result_card(row, line, ctx.public_base_url))
    return "work_task_created"


async def _create_group(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    state: InteractionState,
    user: User,
    action: dict[str, Any],
) -> str:
    picked = action.get("selected")
    selected = picked if isinstance(picked, dict) else {}
    data = state.state
    try:
        async with session.begin_nested():
            row, line = await group_create.create(
                session,
                state,
                user,
                bot,
                ctx.cipher,
                selected=selected,
                base_url=ctx.public_base_url,
            )
    except group_create.GroupUnsettled as exc:
        # 群可能已经建好：卡不作废，再点一次用同一个去重号（或已知的群）接着做，不另建一个。
        state.state = {**data, "tried": exc.tried}
        if not exc.tried.get("chat_id"):
            limit = utcnow() + group_create.RETRY_WITHIN
            state.expires_at = min(state.expires_at or limit, limit)
        notice = (
            f"还没做完：{exc.message}。请尽快再点一次「建群并开工」，会接着做，不会多建一个群。"
        )
        card = group_create.retry_card(state.id, data, selected, notice)
        await _update(session, bot, inbound, card)
        return "work_task_group_unsettled"
    except group_create.GroupLimited as exc:
        # 限流过一会儿就好：卡不作废。之前若有没等到答复的一次，记下的编号和有效期照旧。
        notice = f"{exc.message}。请过一会儿再点一次「建群并开工」。"
        card = group_create.retry_card(state.id, data, selected, notice)
        await _update(session, bot, inbound, card)
        return "work_task_group_limited"
    except WorkTaskError as exc:
        # 建群失败（多半是名单或权限问题）：任务一起回滚，这张卡作废，改好后让调度员重新出卡。
        state.status = "cancelled"
        note = f"没有建成：{exc.message}。改好后跟我说一声，我重新出一张卡。"
        note += group_create.leftover(data)
        await _update(session, bot, inbound, _note_card(note))
        return "work_task_group_failed"
    state.status = "submitted"
    await _update(session, bot, inbound, group_create.done_card(row, line, ctx.public_base_url))
    return "work_task_group_created"


async def _runtime_switch(
    session: AsyncSession,
    bot: Bot,
    inbound: InboundEvent,
    state: InteractionState,
    user: User,
    verb: str,
    action: dict[str, Any],
) -> str:
    title = "切换运行时"
    if state.status != "open":
        return "expired"
    if state.expires_at is not None and state.expires_at <= utcnow():
        state.status = "expired"
        await _update(session, bot, inbound, _note_card("这张确认卡已过期，没有切换。", title))
        return "expired"
    if verb == "cancel":
        state.status = "cancelled"
        await _update(session, bot, inbound, _note_card("已取消，没有切换。", title))
        return "runtime_switch_cancelled"
    selected = action.get("selected")
    rows = await runtime_switch.confirm(
        session, state, user, selected if isinstance(selected, dict) else {}
    )
    state.status = "submitted"
    # 记下卡片的消息：各个作业有了结论时按它原地更新。
    message_id = inbound.reply_context.get("message_id")
    state.state = {**state.state, "rows": rows, "message_id": message_id}
    card = runtime_switch.card(state.state["origin_task_id"], state.id, rows, phase="progress")
    await _update(session, bot, inbound, card)
    return "runtime_switch_queued"


def _note_card(text: str, title: str = "建任务") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"template": "grey", "title": {"tag": "plain_text", "content": title}},
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]},
    }


async def _update(
    session: AsyncSession, bot: Bot, inbound: InboundEvent, card: dict[str, Any]
) -> None:
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={"card": card},
    )
