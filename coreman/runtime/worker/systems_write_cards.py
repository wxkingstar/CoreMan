"""Clicks on the business-system write confirmation card.

Only the asker of the turn that staged the writes counts, in the chat the card was sent to; for a
work task's writes to test systems its deciders count too, and they still run as the asker
(`work_writes.stands_in`). On confirm every staged write is checked again against today's grants
and catalog; if any no longer passes, nothing runs. Then they run in order as the asker, stopping
at the first failure, and the conversation continues with the results.

A business system's group delivery (`api_tasks.groups`) staged the writes as its service account
in a group: any group member allowed to use the bot may answer the card there, the writes run as
whoever confirmed, and a later click by someone else is told the card was already answered.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import writes
from coreman.core.bus import outbox, tasks
from coreman.core.chat.identity import resolve_speaker
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, InboundEvent, InteractionState, Task, User
from coreman.core.systems_catalog import confirm, member, proxy, work_writes
from coreman.core.systems_catalog.context import Context
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.personal_cards import card_owner_scope, group_card_scope

RESULT_MAX = 1500


async def _clicker(
    session: AsyncSession,
    origin: Task,
    inbound: InboundEvent,
    staged: dict[str, Any],
    cipher: Cipher,
) -> tuple[uuid.UUID, str] | None:
    """(user_id, chat_id) of a click made by the asker of `origin` in its chat (for a business
    system's group delivery: by any group member allowed to use the bot)."""
    if origin.kind == "cron_run":
        return await _scheduled_clicker(session, origin, inbound)
    if (origin.payload or {}).get("work_task_id"):
        return await _work_clicker(session, origin, inbound, staged)
    if (origin.payload or {}).get("api_client"):
        # A business system started the turn: the card is in the member's private chat, or in
        # the group of a group delivery.
        return await writes.card_clicker(session, origin, inbound, cipher)
    try:
        if staged.get("chat_type") == "group":
            group = await group_card_scope(session, origin, inbound)
            return (group.user_id, group.chat_id) if group else None
        scope = await card_owner_scope(session, origin, inbound)
        return (scope.user_id, scope.chat_id) if scope else None
    except (ValueError, KeyError, TypeError):
        return None


async def _scheduled_clicker(
    session: AsyncSession, origin: Task, inbound: InboundEvent
) -> tuple[uuid.UUID, str] | None:
    """A scheduled run's card is in the private chat of the person the run ran as: only they count,
    clicking in that chat (`confirm.scheduled_origin`)."""
    speaker = await resolve_speaker(
        session, platform="feishu", platform_user_id=inbound.sender_platform_user_id or ""
    )
    if not speaker.known or speaker.user_id is None or speaker.user_id != origin.user_id:
        return None
    if await confirm.scheduled_origin(session, origin, speaker.user_id) != (
        inbound.chat_id,
        "single",
    ):
        return None
    return _verified_click(inbound, speaker.user_id)


async def _work_clicker(
    session: AsyncSession, origin: Task, inbound: InboundEvent, staged: dict[str, Any]
) -> tuple[uuid.UUID, str] | None:
    """A work task turn's card is in a group or a private chat: only the person the turn ran as
    counts, or for test systems the task's deciders too (`work_writes.may_confirm`), clicking
    where the card was sent (`_answerer`)."""
    speaker = await resolve_speaker(
        session, platform="feishu", platform_user_id=inbound.sender_platform_user_id or ""
    )
    if not speaker.known or speaker.user_id is None:
        return None
    if not await work_writes.may_confirm(session, origin, speaker.user_id, staged):
        return None
    return _verified_click(inbound, speaker.user_id)


def _verified_click(inbound: InboundEvent, user_id: uuid.UUID) -> tuple[uuid.UUID, str] | None:
    """The click came from Feishu's card callback, by the sender, on the card in this chat."""
    raw = inbound.payload.get("raw") or {}
    header, event = raw.get("header") or {}, raw.get("event") or {}
    operator, context = event.get("operator") or {}, event.get("context") or {}
    if (
        header.get("event_type") != "card.action.trigger"
        or context.get("open_chat_id") != inbound.chat_id
        or context.get("open_message_id") != inbound.reply_context.get("message_id")
        or operator.get("user_id") != inbound.sender_platform_user_id
        or operator.get("open_id") != inbound.sender_open_id
    ):
        return None
    return user_id, inbound.chat_id


def _answerer(
    staged: dict[str, Any],
    status: str,
    clicked: tuple[uuid.UUID, str] | None,
    group: bool,
    *,
    anyone_while: tuple[str, ...],
) -> tuple[uuid.UUID, str] | None:
    """Who answers this card: (user_id, chat_id), or None when the click does not count.

    Normally only the member who staged the writes, in the chat the card was sent to. A business
    system's group delivery (`group`) staged them as its service account: while the card's status
    is one of `anyone_while`, any group member allowed to use the bot may answer (`clicked` was
    checked for that), and the writes run as them.
    """
    if clicked is None:
        return None
    # A dispatcher's private card (`work_writes`) has no chat on record: it was sent to the member
    # directly, and the caller proved it reached whoever clicked.
    if clicked[1] != staged.get("chat_id") and staged.get("via") != work_writes.DM:
        return None
    if str(clicked[0]) == staged.get("user_id"):
        return clicked
    if group and status in anyone_while:
        return clicked
    if staged.get("test_systems"):
        # `_work_clicker` vouched for them; the writes still run as whoever staged them.
        return clicked
    return None


def runs_as(staged: dict[str, Any], clicker: uuid.UUID, group: bool) -> uuid.UUID:
    """Whom confirmed writes run as: whoever staged them. Only a business system's group delivery
    (`group`), staged by its service account, runs as the member who confirmed."""
    return clicker if group else uuid.UUID(str(staged["user_id"]))


async def _stood_in(
    session: AsyncSession,
    origin: Task,
    staged: dict[str, Any],
    clicker: uuid.UUID,
    group: bool,
    said: str,
) -> str:
    """Someone else answered a work task's card: noted in its history, and how to tell the AI."""
    if group or not staged.get("test_systems"):
        return ""
    return await work_writes.confirmed_for(session, origin, staged, clicker, said)


async def staged_by(
    session: AsyncSession, bot: Bot, origin: Task | None, state_id: uuid.UUID, kind: str
) -> tuple[InteractionState, Bot] | None:
    """The batch behind a card `bot` sent, locked, and the bot that staged it: another one when a
    dispatcher sent the card for it (`work_writes`). None when `bot` did not send this card."""
    if origin is None:
        return None
    state = await session.scalar(
        select(InteractionState)
        .where(
            InteractionState.id == state_id,
            InteractionState.kind == kind,
            InteractionState.bot_id == origin.bot_id,
        )
        .with_for_update()
    )
    owner = await session.get(Bot, origin.bot_id)
    if state is None or owner is None or confirm.card_bot(state) != bot.id:
        return None
    return state, owner


async def taken(
    session: AsyncSession,
    bot: Bot,
    inbound: InboundEvent,
    state: InteractionState,
    clicked: tuple[uuid.UUID, str] | None,
    group: bool,
) -> None:
    """A group delivery's card that was already answered: tell the late clicker in the group.

    Two people may press at once; the first wins (the batch row is locked) and the card shows its
    answer, the other gets this. The card itself is left as the first answer made it."""
    if (
        not group
        or clicked is None
        or clicked[1] != state.state.get("chat_id")
        or state.status not in ("submitted", "cancelled")
    ):
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"{inbound.id}:card_taken",
        target={"chat_id": inbound.chat_id},
        payload={
            "markdown": "这张确认卡已经有人处理过了，你的这次点击没有生效。",
            "_mention_user_id": inbound.sender_platform_user_id,
        },
    )


async def _context(
    session: AsyncSession, ctx: TaskContext, bot: Bot, origin: Task, user: User
) -> Context | None:
    """The proxy context of the asker, rebuilt from today's grants."""
    issued = await member.issuance(
        ctx.cipher,
        ctx.settings_store,
        external_key=ctx.external_jwt_key,
        providers=ctx.business_token_providers,
    )
    return await member.member_context(session, issued, bot=bot, user=user, task_id=origin.id)


async def _recheck(
    pctx: Context, items: list[dict[str, Any]]
) -> list[proxy.Prepared] | tuple[int, str]:
    """Every staged item, prepared again; (index, reason) of the first that no longer passes."""
    prepared: list[proxy.Prepared] = []
    for index, item in enumerate(items, 1):
        args = proxy.Call(
            system=item["system"],
            operation_id=item["operation_id"],
            path_params=item.get("path_params"),
            query=item.get("query"),
            headers=item.get("headers"),
            body=item.get("body"),
        )
        p = await proxy.prepare(pctx, args)
        if isinstance(p, dict):
            return index, str(p.get("message") or p.get("error") or "检查未通过")
        changed = confirm.op_digest(p.op, p.defs) != item["op_digest"]
        if p.op["risk"] not in proxy.CONFIRMED_RISKS or changed:
            return index, "业务系统的操作定义已经变化"
        prepared.append(p)
    return prepared


def _brief(result: dict[str, Any]) -> str:
    """One item's outcome for the model: status and a bounded response."""
    data = {k: v for k, v in result.items() if k not in ("system", "operation_id", "content_trust")}
    text = json.dumps(data, ensure_ascii=False, default=str)
    return text[:RESULT_MAX] + ("…" if len(text) > RESULT_MAX else "")


async def _run(
    session: AsyncSession,
    pctx: Context,
    state_id: uuid.UUID,
    staged: dict[str, Any],
    items: list[dict[str, Any]],
    prepared: list[proxy.Prepared],
    *,
    cancelled: Callable[[], bool],
    reload: Callable[[], Awaitable[None]],
) -> tuple[list[str], dict[int, str]] | None:
    """Run in order, stop at the first failure. (each item's outcome, bounded responses), or None
    when this task was taken for lost and the batch has been settled without it.

    Every item's state is saved before and after it is sent (`confirm.RUN`), written from the
    plain `staged` copy: if this worker dies, `confirm.interrupted` reports what was done."""
    progress = ["pending"] * len(items)
    briefs: dict[int, str] = {}

    async def save() -> InteractionState | None:
        # 加锁读：巡检正在按「被打断」收尾时等它落定，不拿旧状态盖掉它、接着往下发。
        state = await session.get(
            InteractionState, state_id, with_for_update=True, populate_existing=True
        )
        if state is None or (state.state.get(confirm.RUN) or {}).get("finished"):
            return None
        state.state = {**staged, confirm.RUN: {"progress": list(progress)}}
        await session.commit()
        return state

    for index, (item, p) in enumerate(zip(items, prepared, strict=True), 1):
        progress[index - 1] = "sending"
        # 被判失联后这一批已经按「被打断」收尾并告诉了用户：不能再接着发。
        if cancelled() or await save() is None:
            return None
        try:
            result = await proxy.send(pctx, p, key=item["key"], prefix="confirmed_")
        except Exception as exc:  # noqa: BLE001 平台自己出错：请求可能已经发出
            await session.rollback()
            await reload()
            result = {
                "error": "platform_error",
                "maybe_sent": True,
                "message": f"平台处理这一项时出错（{type(exc).__name__}），不确定请求有没有发出。",
            }
        ok = bool(result.get("ok"))
        progress[index - 1] = "ok" if ok else "unknown" if result.get("maybe_sent") else "failed"
        briefs[index] = _brief(result)
        if await save() is None:
            return None
        if not ok:
            break
    return progress, briefs


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    """The caller proved the card was sent by us to this chat. Staged values stay out of logs."""
    verb, _, raw_id = str(action.get("level") or "").partition(":")
    if verb not in ("confirm", "cancel", confirm.RESEND):
        return "ignored"
    try:
        origin = await session.get(Task, int(str(action["task_id"]).split(":")[1]))
        state_id = uuid.UUID(raw_id)
    except (KeyError, ValueError, IndexError):
        return "ignored"
    if (
        origin is None
        or ctx.task.kind != "card_action"
        or ctx.task.status not in tasks.ACTIVE
        or ctx.task.cancel_requested_at
        or inbound.platform != "feishu"
        or inbound.kind != "card_action"
        or inbound.bot_id != bot.id
    ):
        return "ignored"
    found = await staged_by(session, bot, origin, state_id, confirm.KIND)
    if found is None:
        return "ignored"
    state, owner = found
    staged = state.state
    if staged.get("origin_task_id") != origin.id or not staged.get("sent"):
        return "ignored"
    clicked = await _clicker(session, origin, inbound, staged, ctx.cipher)
    group = await writes.group_origin(session, origin)
    who = _answerer(staged, state.status, clicked, group, anyone_while=("open", "expired"))
    if who is None:
        # 群承接模式：先到先得，后到的人在群里收到一句「已经有人处理过」。
        await taken(session, bot, inbound, state, clicked, group)
        return "ignored"
    now = utcnow()
    where: dict[str, Any] = {
        "dedupe_key": f"{inbound.id}:card_update",
        "chat_id": inbound.chat_id,
        "message_id": inbound.reply_context.get("message_id"),
    }
    if verb == confirm.RESEND:
        # 过期卡片上的「重新发起」：同一份暂存内容发一张新卡，确认时照样整批复查。
        if not confirm.lapsed(state, now):
            return "ignored"
        body = await work_writes.body(session, ctx.cipher, state)
        if body is not None and await confirm.resend(session, state, body, now, **where):
            return "systems_write_resent"
        await confirm.expire(session, state, now, **where)
        return "expired"
    if state.status != "open":
        return "expired"
    if state.expires_at is not None and state.expires_at <= now:
        await confirm.expire(session, state, now, **where)
        return "expired"
    items = confirm.unseal(ctx.cipher, origin.id, staged)
    if verb == "cancel":
        state.status = "cancelled"
        by = await _stood_in(session, origin, staged, who[0], group, "取消")
        await _update(session, bot, inbound, "已取消，没有执行。")
        await _resume(session, origin, state, f"用户取消了这批写操作{by}，都没有执行。不要重试。")
        return "systems_write_cancelled"
    # 先落库再调业务系统：中途崩溃、任务重试都不会再执行一遍。
    state.status = "submitted"
    state.state = staged = {**staged, confirm.RUN_TASK: ctx.task.id}
    by = await _stood_in(session, origin, staged, who[0], group, "确认")
    await session.commit()
    user = await session.get(User, runs_as(staged, who[0], group))
    # 权限和执行都用暂存这一批的员工的授权；卡是调度员代发的也一样。
    pctx = (
        await _context(session, ctx, owner, origin, user)
        if user is not None and owner.enabled
        else None
    )
    if pctx is None:
        await _update(session, bot, inbound, "无法以你的身份调用业务系统，没有执行。")
        await _resume(session, origin, state, "确认后无法以提问人身份调用业务系统，都没有执行。")
        state.state = confirm.not_run(staged, len(items))
        return "systems_write_unavailable"
    checked = await _recheck(pctx, items)
    if isinstance(checked, tuple):
        index, reason = checked
        # 群里的卡不写原因：里面可能带着请求的内容，由 AI 员工对他说。
        shown = "" if staged.get("brief") else f"（{reason}）"
        await _update(session, bot, inbound, f"第 {index} 项已不能执行{shown}，整批都没有执行。")
        await _resume(
            session,
            origin,
            state,
            f"确认时第 {index} 项已不能执行：{reason}。整批都没有执行，不要自行重试。",
        )
        state.state = confirm.not_run(staged, len(items))
        return "systems_write_refused"
    ids = (state.id, bot.id, inbound.id, origin.id)

    async def reload() -> None:
        # 回滚让已加载的行都过期：重新取，后面发卡片和续接还要用。
        for model, identity in zip((InteractionState, Bot, InboundEvent, Task), ids, strict=True):
            await session.get(model, identity, populate_existing=True)

    ran = await _run(
        session,
        pctx,
        state.id,
        dict(staged),
        items,
        checked,
        cancelled=ctx.cancel_event.is_set,
        reload=reload,
    )
    if ran is None:
        return "systems_write_interrupted"
    progress, briefs = ran
    all_ok = all(status == "ok" for status in progress)
    lines = (
        work_writes.brief_outcome(progress)
        if staged.get("brief")
        else confirm.outcome_lines(items, progress)
    )
    notes = confirm.outcome_notes(items, progress, briefs)
    unknown = "unknown" in progress
    follow = "" if origin.kind == "cron_run" else "AI 员工会接着说明。"
    tail = (
        ""
        if all_ok
        else "\n有一项的结果未知，可能已经生效，请先到业务系统核对；" + follow
        if unknown
        else "\n遇到失败已停下，后面的没有执行。" + follow
    )
    await _update(
        session,
        bot,
        inbound,
        "\n".join(lines) + tail,
        title="已完成" if all_ok else "没有全部完成",
        template="green" if all_ok else "red",
    )
    await _resume(
        session,
        origin,
        state,
        f"用户已确认{by}，平台按确认内容执行的结果：\n"
        + "\n".join(notes)
        + (
            "\n读回关键字段核对后如实汇报。"
            if all_ok
            else "\n结果未知的项可能已经生效：先用读操作核对实际状态，不要直接重做；"
            "未执行的项不要自行重试，先告诉用户。"
            if unknown
            else "\n遇到失败已停止，失败和未执行的项不要自行重试，先告诉用户。"
        ),
    )
    # 与卡片更新、续接同一个事务：记下这一批已经交代完，之后不再按「被打断」处理。
    state.state = {**staged, confirm.RUN: {"progress": progress, "finished": True}}
    return "systems_write_done" if all_ok else "systems_write_failed"


async def _resume(session: AsyncSession, origin: Task, state: InteractionState, note: str) -> None:
    if origin.kind == "cron_run":
        # 定时执行早已结束，没有会话可续：结果就写在卡片上。
        return
    await confirm.resume(session, origin, state, note)


async def _update(
    session: AsyncSession,
    bot: Bot,
    inbound: InboundEvent,
    text: str,
    *,
    title: str = "没有执行",
    template: str = "grey",
) -> None:
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={"card": confirm.result_card(title, template, text)},
    )
