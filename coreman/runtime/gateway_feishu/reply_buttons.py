"""网关这一侧的回复按钮：应答回调前的判定，以及这一轮开始后把按钮行置灰。

应答回调（3 秒窗口）只做两件判定再落库：点击人不是提问人就拒绝；会话类型按真实私聊记录
改判（点击人与本机器人的私聊记录正是这个会话才算私聊，否则按群）。置灰由 worker 在这一轮
真正开始时排出站，这里的出站循环执行：

- 流式主卡按 message_id 查投递记录拿 card_id，推荐框整体替换，其余用 batch_update，序号走
  `transport.sequence()`，与这张卡之前的所有操作共用一个严格递增的序号空间。按钮只出现在终稿
  里，终稿之前已经关了流式，不会撞上「流式期间回调不能更新卡片」。投递记录跟着流在完成 1 小时
  后清理，之后的点击照常发出消息，只是不再置灰；
- 续卡是普通卡片消息：出站记录里存着卡片 JSON，改好后整卡 PATCH，并把改过的卡存回去，
  同一张卡的另一行再被点时不会把前一行改回来。
"""

from __future__ import annotations

import copy
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import (
    busy_choice,
    interactions,
    quiet_notice,
    stream_stop,
    switch_notice,
)
from coreman.core.chat.card_replies import REPLY_BUTTON, clicked
from coreman.core.chat.reachability import private_chat_of
from coreman.core.db.models import (
    FeishuDelivery,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    TaskStream,
    User,
    UserIdentity,
    WorkTask,
)
from coreman.core.feishu_cards.reply_buttons import (
    UsedRow,
    batch_actions,
    expire_actions,
    expire_card,
    mark_card,
    submitted_box,
)
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuError
from coreman.core.systems_catalog import member_writes, work_writes
from coreman.core.wecom.cards import parse_task_id
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import InboundBot, enqueue_inbound
from coreman.runtime.gateway_feishu.reactions import received

if TYPE_CHECKING:
    from coreman.runtime.gateway_feishu.transport import FeishuTransport

log = get_logger(__name__)
# 点击的结果，决定回调应答里的 toast。
Outcome = Literal[
    "queued",
    "duplicate",
    "not_requester",
    # 发在群里的任务提问卡：点的人不是被问的人。
    "not_asked",
    "busy_steer",
    "busy_wait",
    "busy_stop",
    "busy_adjust",
    "busy_progress",
    "busy_cancel",
    "busy_resume",
    "busy_drop",
    "busy_bg_wait",
    "busy_bg_stop",
    # 很久没有新进展的提醒卡。
    "quiet_wait",
    "quiet_stop",
    # 个人助理的开通卡片（没有助理记录时，由 AssistantInbound.on_unprovisioned 处理）。
    "provision_started",
    "provision_expired",
    # 其余卡片按钮：只按回调 value 认出点了什么，结果由 worker 处理后更新卡片告知。
    "write_confirm",
    "write_cancel",
    # 浏览器取到的密钥的确认卡。
    "credential_confirm",
    "credential_decline",
    "write_resend",
    "schedule_confirm",
    "schedule_cancel",
    "topic_new",
    "topic_fork",
    "cold_start_answer",
    "cold_start_skip",
    "assistant_stop",
    "gap_request_submit",
    "gap_request_drop",
    "credential_submit",
    "authorize_link",
    "choice_submit",
    "choice_other",
    "switch_runtime",
    "switch_wait",
    # 确认卡（写操作、定时任务）由发起人以外的人点了。
    "not_initiator",
    # 确认卡发出后，这一轮的身份变了（换了验收人、代表人等）：他点了也不算数。
    "write_lapsed",
    # 提问卡上往上翻出来的旧题目：这一题已经答过，不会再记一次。
    "choice_answered",
    # 流式卡片上的「停止」：已收下、不是提问人、这条已经结束。
    "stream_stop",
    "stream_stop_denied",
    "stream_stop_late",
    # 停下的这一轮写在后台阶段的进程里：先弹确认（会连带停掉后台任务）。
    "live_stop_confirm",
    # 后台任务区块上的「停止」「停掉全部后台任务」：已收下、没有权限、已经结束。
    "background_stop",
    "background_stop_denied",
    "background_stop_late",
    # 建议追问超过有效期。
    "reply_expired",
    # 任务提问卡：已收下；这张卡已经认不出来（换成了新卡、记录对不上），点了不会生效。
    "work_task_answer",
    "card_stale",
    # 交付结果卡上的「按选的办」：点的人管不了这件事。
    "follow_denied",
    # 员工正在换运行时：点击收下了，换好之后才处理。
    "switch_held",
    # 批量写操作结果卡上的「重试失败的 N 项」。
    "batch_retry",
]
_BUSY_KEYS = frozenset(
    {
        busy_choice.STEER,
        busy_choice.WAIT,
        busy_choice.STOP,
        busy_choice.PROGRESS,
        busy_choice.CANCEL,
        busy_choice.RESUME,
        busy_choice.DROP,
        busy_choice.ADJUST,
        busy_choice.BG_WAIT,
        busy_choice.BG_STOP,
    }
)


_QUIET_KEYS = frozenset({quiet_notice.WAIT, quiet_notice.STOP})


async def settle(
    session: AsyncSession,
    bot_id: uuid.UUID,
    message: InboundMessage,
    *,
    single: bool | None = None,
) -> bool:
    """应答前的判定：不是回复按钮点击或允许入队返回 True；提问人以外的人点击返回 False。

    会话类型在这里定下来：按钮 value 里没有它，也不信任回调里的任何说法。

    Args:
        single: 调用方已经确认过这是不是私聊（个人助理只有私聊）；不给就按私聊记录判断
    """
    meta = clicked(message.reply_context)
    if meta is None or message.kind != "message":
        return True
    if meta.get("requester") != message.sender.platform_user_id:
        return False
    if single is None:
        single = await private_chat_of(
            session, bot_id, "feishu", message.sender.platform_user_id, message.chat_id
        )
    chat_type: Literal["single", "group"] = "single" if single else "group"
    message.chat_type = chat_type
    message.reply_context = {**message.reply_context, "chat_type": chat_type}
    return True


def is_reply_click(message: InboundMessage) -> bool:
    return message.kind == "message" and REPLY_BUTTON in message.reply_context


def _busy_click(message: InboundMessage) -> Outcome | None:
    action = message.card_action or {}
    if message.kind != "card_action":
        return None
    task_id = str(action.get("task_id") or "")
    if busy_choice.parse_card_task_id(task_id) is not None:
        keys = _BUSY_KEYS
    elif quiet_notice.parse_card_task_id(task_id) is not None:
        keys = _QUIET_KEYS
    else:
        return None
    key = action.get("event_key")
    return cast("Outcome", key) if key in keys else None


# 卡片回调 value 里的 event_key。网关不引入这些卡片所在的模块（有的在 worker 里），
# 写成字面值；测试核对它们与各模块的常量一致。
WRITE_CARD_EVENTS = frozenset(
    {
        "feishu_group_write",
        "assistant_write",
        "cloud_write",
        "systems_write",
        "systems_batch",
        "member_write",
        "work_task_create",
    }
)
BATCH_RETRY = "retry"
SCHEDULE_EVENT = "personal_schedule"
# 任务平台的提问：私聊的提问卡，和画在群里进展卡上的问题（core/work_tasks/cards）。
WORK_TASK_ASK_EVENTS = frozenset({"work_task_ask", "work_task_progress_ask"})
TOPIC_EVENTS: dict[str, Outcome] = {"topic_new": "topic_new", "topic_fork": "topic_fork"}
COLD_START_EVENT = "assistant_cold_start_card"
STOP_EVENT = "assistant_stop"
GAP_REQUEST_EVENT = "assistant_gap_request"
GAP_REQUEST_VERBS: dict[str, Outcome] = {
    "submit": "gap_request_submit",
    "drop": "gap_request_drop",
}
AUTHORIZE_EVENTS = frozenset({"personal_authorize", "personal_upgrade"})
CHOICE_SUBMIT = "submit_choice"
CHOICE_OTHER = "opt_other"
SWITCH_SUBMIT = "ratelimit_switch_submit"
SWITCH_OPTIONS: dict[str, Outcome] = {"opt_switch": "switch_runtime", "opt_wait": "switch_wait"}
_WRITE_VERBS: dict[str, Outcome] = {"confirm": "write_confirm", "cancel": "write_cancel"}
_SCHEDULE_VERBS: dict[str, Outcome] = {"confirm": "schedule_confirm", "cancel": "schedule_cancel"}


def _not_asked(message: InboundMessage) -> bool:
    """任务提问卡带着能回答的人的名单（群里的卡才有），点的人不在里面。"""
    action = message.card_action or {}
    allowed = action.get("allowed")
    return (
        message.kind == "card_action"
        and action.get("event_key") in WORK_TASK_ASK_EVENTS
        and isinstance(allowed, list)
        and bool(allowed)
        and message.sender.platform_user_id not in allowed
    )


def _card_click(message: InboundMessage) -> Outcome | None:
    """其余卡片按钮点的是什么，只看回调 value，不查库（3 秒应答窗口）。认不出返回 None。"""
    action = message.card_action or {}
    if message.kind != "card_action":
        return None
    if action.get("card_type") == "credential":
        decision = action.get("decision")
        if decision == "confirm":
            return "credential_confirm"
        if decision == "decline":
            return "credential_decline"
        return "credential_submit"
    key = str(action.get("event_key") or "")
    verb = str(action.get("level") or "").partition(":")[0]
    picked = {v for values in (action.get("selected") or {}).values() for v in values}
    if verb == "resend":
        return "write_resend"
    if key == "systems_batch" and verb == BATCH_RETRY:
        return "batch_retry"
    if key in WRITE_CARD_EVENTS:
        return _WRITE_VERBS.get(verb)
    if key == SCHEDULE_EVENT:
        return _SCHEDULE_VERBS.get(verb)
    if key in TOPIC_EVENTS:
        return TOPIC_EVENTS[key]
    if key == COLD_START_EVENT:
        # 令牌是「题.answer|skip.签名」。
        parts = str(action.get("level") or "").split(".")
        return "cold_start_skip" if parts[1:2] == ["skip"] else "cold_start_answer"
    if key == STOP_EVENT:
        return "assistant_stop"
    if key == GAP_REQUEST_EVENT:
        # 令牌是「submit|drop.到期.签名」。
        return GAP_REQUEST_VERBS.get(str(action.get("level") or "").partition(".")[0])
    if key in AUTHORIZE_EVENTS:
        return "authorize_link"
    if key == CHOICE_SUBMIT:
        return "choice_other" if CHOICE_OTHER in picked else "choice_submit"
    if key == SWITCH_SUBMIT:
        return next((SWITCH_OPTIONS[p] for p in picked if p in SWITCH_OPTIONS), None)
    if key in WORK_TASK_ASK_EVENTS:
        return "work_task_answer"
    return None


async def _card_known(session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage) -> bool:
    """点的这张卡在出站记录里认得出来（worker 按同样的条件核对，认不出就不处理）。"""
    task_id = str((message.card_action or {}).get("task_id") or "")
    mid = str(message.reply_context.get("message_id") or "")
    found = await session.scalar(
        select(OutboxItem.id)
        .where(
            OutboxItem.bot_id == bot_id,
            OutboxItem.status == "sent",
            OutboxItem.payload["_feishu_message_id"].astext == mid,
            OutboxItem.payload["card"]["task_id"].astext == task_id,
        )
        .limit(1)
    )
    return bool(mid) and found is not None


async def _follow_denied(session: AsyncSession, message: InboundMessage) -> bool:
    """「按选的办」（见 aftercare.choose_form）点的人管不了这件事；认不出的交给 worker。"""
    from coreman.core.work_tasks import aftercare, service

    action = message.card_action or {}
    _, _, raw = str(action.get("task_id") or "").partition(":")
    if message.kind != "card_action" or action.get("event_key") != aftercare.START_EVENT:
        return False
    row = await session.get(WorkTask, int(raw)) if raw.isdigit() else None
    user = await session.scalar(
        select(User)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(
            UserIdentity.platform == "feishu",
            UserIdentity.platform_user_id == str(message.sender.platform_user_id or ""),
        )
    )
    return row is not None and user is not None and not service.can_manage(row, user)


# 只有发起人能点的确认卡：按钮 value 的 task_id 是 `personal:<发起那条消息的任务>`；
# 成员本机发起的写操作是 `personal:member-write:<待确认记录>`，发起人记在那条记录里。
_INITIATOR_ONLY = frozenset(
    {"write_confirm", "write_cancel", "write_resend", "schedule_confirm", "schedule_cancel"}
)


async def _initiator_clicked(
    session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage
) -> bool | None:
    """点的人是不是发起那条消息的人。只为选 toast：真正的校验在 worker，这里认不出返回 None。"""
    task_id = str((message.card_action or {}).get("task_id") or "")
    state_id = member_writes.parse_card_ref(task_id)
    if state_id is not None:
        state = await session.get(InteractionState, state_id)
        if state is None or state.bot_id != bot_id or state.kind != member_writes.KIND:
            return None
        owner = state.state.get("platform_user_id")
        if not owner:
            return None
        return bool(owner == message.sender.platform_user_id)
    kind, _, raw_id = task_id.partition(":")
    if kind != "personal" or not raw_id.isdigit():
        return None
    origin = await session.get(Task, int(raw_id))
    level = str((message.card_action or {}).get("level") or "")
    try:
        staged = await session.get(InteractionState, uuid.UUID(level.partition(":")[2]))
    except ValueError:
        staged = None
    if staged is not None and await work_writes.clicker_counts(
        session, staged, message.sender.platform_user_id
    ):
        # 测试系统的写操作：需求负责人、技术负责人也能点。
        return True
    if origin is not None and origin.bot_id != bot_id:
        # 任务里的写操作由调度员代发的确认卡：等谁确认记在那一批上。
        if staged is None or staged.state.get("card_bot_id") != str(bot_id):
            return None
        return bool(staged.state.get("platform_user_id") == message.sender.platform_user_id)
    if origin is None or origin.inbound_event_id is None:
        return None
    event = await session.get(InboundEvent, origin.inbound_event_id)
    if event is None or not event.sender_platform_user_id:
        return None
    return event.sender_platform_user_id == message.sender.platform_user_id


async def _write_lapsed(session: AsyncSession, message: InboundMessage) -> bool:
    """任务里的写操作确认卡：等的是他，但发卡之后身份变了，worker 不会执行也不改卡。"""
    action = message.card_action or {}
    if action.get("event_key") not in ("systems_write", "systems_batch"):
        return False
    raw_id = str(action.get("task_id") or "").partition(":")[2]
    origin = await session.get(Task, int(raw_id)) if raw_id.isdigit() else None
    if origin is None or origin.user_id is None or not (origin.payload or {}).get("work_task_id"):
        return False
    return not await work_writes.may_confirm(session, origin, origin.user_id, {})


# 只认本人点的卡：「上一条还在处理」卡认发那条排队消息的人，其余认那一轮的提问人。
_REQUESTER_ONLY = (
    _BUSY_KEYS | _QUIET_KEYS | {"choice_submit", "choice_other", "switch_runtime", "switch_wait"}
)


async def _requester_click(
    session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage
) -> Outcome | None:
    """只认本人点的卡被别人点了，或点的是答过的旧题目：返回要改报的结果，否则返回 None。

    只为选 toast：条件照 worker 忽略这次点击的写法（`worker/busy_choice.py`、
    `worker/card_actions.py`），真正的校验在 worker。认不出这张卡是谁的也返回 None。
    """
    task_id = str((message.card_action or {}).get("task_id") or "")
    clicker = message.sender.platform_user_id
    target_id = busy_choice.parse_card_task_id(task_id) or quiet_notice.parse_card_task_id(task_id)
    if target_id is not None:
        target = await session.get(Task, target_id)
        if target is None or target.bot_id != bot_id:
            return None
        owner = str(target.payload.get("platform_user_id") or "")
    else:
        parsed = parse_task_id(task_id)
        if parsed is None:
            return None
        kind, prefix, index = parsed
        st = await interactions.find_by_prefix(session, bot_id=bot_id, task_id_prefix=prefix)
        if st is None:
            return None
        if kind == "choice":
            if st.status != "open" or (
                st.expires_at is not None and st.expires_at <= datetime.now(UTC)
            ):
                # 已经不等回答的提问：worker 不论谁点都把卡换成过期卡。
                return None
            owner = str((st.state.get("context") or {}).get("platform_user_id") or "")
            if owner == clicker and index < int(st.state.get("current_index") or 0):
                # 往上翻出来的旧题目：那一题早答过了，worker 不会再记一次。
                return "choice_answered"
        else:
            owner = str(st.state.get("platform_user_id") or "")
    return "not_requester" if owner and owner != clicker else None


async def _stop_click(
    session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage
) -> Outcome | None:
    """流式卡片上的「停止」：只为选 toast，真正的核对和停止在 worker。"""
    action = message.card_action or {}
    target_id = stream_stop.parse_card_task_id(str(action.get("task_id") or ""))
    if message.kind != "card_action" or target_id is None:
        return None
    target = await session.get(Task, target_id)
    if target is None or target.bot_id != bot_id:
        return None
    if str(target.payload.get("platform_user_id") or "") != message.sender.platform_user_id:
        return "stream_stop_denied"
    if target.status not in tasks.OPEN or target.cancel_requested_at is not None:
        return "stream_stop_late"
    if target.payload.get("live_join") and action.get("level") != stream_stop.CONFIRMED:
        from coreman.core.chat import background_runs
        from coreman.core.db.models import BackgroundRun

        run = await session.get(BackgroundRun, int(target.payload["live_join"]))
        if run is not None and run.state == "running" and background_runs.running(run.tasks or []):
            return "live_stop_confirm"
    return "stream_stop"


async def _background_click(
    session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage
) -> Outcome | None:
    """后台任务区块上的按钮：只为选 toast，真正的核对和停止在 worker。"""
    from coreman.core.chat import background_runs
    from coreman.core.db.models import BackgroundRun

    action = message.card_action or {}
    run_id = background_runs.parse_card_task_id(str(action.get("task_id") or ""))
    if message.kind != "card_action" or run_id is None:
        return None
    run = await session.get(BackgroundRun, run_id)
    if run is None or run.bot_id != bot_id:
        return None
    if run.state != "running":
        return "background_stop_late"
    if not await background_runs.can_stop(session, run, message.sender.platform_user_id or ""):
        return "background_stop_denied"
    return "background_stop"


# 点了不算数的：换运行时期间也照原样说明原因。
_REFUSED = frozenset({"not_requester", "not_initiator", "write_lapsed", "choice_answered"})


async def _click_outcome(
    session: AsyncSession, bot: InboundBot, message: InboundMessage
) -> Outcome | None:
    outcome = (
        _busy_click(message)
        or _card_click(message)
        or await _stop_click(session, bot.id, message)
        or await _background_click(session, bot.id, message)
    )
    if outcome in _INITIATOR_ONLY:
        initiator = await _initiator_clicked(session, bot.id, message)
        if initiator is None:
            return None  # 认不出发起人：不说「已确认」，只回兜底的「已收到」
        if not initiator:
            return "not_initiator"
        if await _write_lapsed(session, message):
            return "write_lapsed"
    if outcome in _REQUESTER_ONLY:
        return await _requester_click(session, bot.id, message) or outcome
    return outcome


async def admit(
    session: AsyncSession,
    bot: InboundBot,
    message: InboundMessage,
    *,
    lease_generation: int,
    single: bool | None = None,
) -> Outcome | None:
    """应答窗口里的入站落库：回复按钮先判定提问人与会话类型。返回回复按钮点击的结果，
    其他卡片按钮的点击返回点的是哪类按钮（认不出为 None），其余事件返回 None。调用方负责提交。"""
    if not await settle(session, bot.id, message, single=single):
        return "not_requester"
    meta = clicked(message.reply_context) if message.kind == "message" else None
    expires = meta.get("expires") if meta else None
    if isinstance(expires, int) and time.time() > expires:
        # 建议追问过期了：不入队，告诉他直接发消息。
        return "reply_expired"
    if _not_asked(message):
        # 群里的任务提问卡只有被问的人（和代表人）能回答：别人点了不入队，卡片也不动。
        return "not_asked"
    if (
        message.kind == "card_action"
        and (message.card_action or {}).get("event_key") in WORK_TASK_ASK_EVENTS
        and not await _card_known(session, bot.id, message)
    ):
        # 认不出的任务提问卡：worker 也会丢掉，不入队，提示他去任务页或最新的卡片上点。
        return "card_stale"
    if await _follow_denied(session, message):
        # 群里的结果卡谁都看得到：worker 不会做也不改卡，当场说清楚谁能点。
        return "follow_denied"
    task = await enqueue_inbound(session, bot, message, lease_generation=lease_generation)
    if task is not None:
        # 入队成功：私聊、群里 @ 它的消息马上在原消息上打「处理中」表情，不等开流。
        await received(session, bot.id, message, task)
    if not is_reply_click(message):
        outcome = await _click_outcome(session, bot, message)
        if (
            task is not None
            and task.kind == "card_action"
            and outcome not in _REFUSED
            and await switch_notice.holds(session, task)
        ):
            # 换好运行时才会处理：不能说「已确认，正在执行」。
            return "switch_held"
        return outcome
    return "queued" if task is not None else "duplicate"


async def mark_used(transport: FeishuTransport, item: OutboxItem) -> None:
    """出站循环里执行置灰。卡片不认改动（字段、ID 冲突）只记一笔，这是锦上添花，不重试。"""
    from coreman.runtime.gateway_feishu.transport import CARD_CONTENT_ERRORS, api_id, card_json

    used = UsedRow.parse(item.payload.get("_reply_used"))
    user = str(item.payload.get("_operator") or "")
    mid = api_id(item.target.get("message_id"))
    if used is None:
        return
    async with transport.factory() as session:
        delivery = await session.scalar(
            select(FeishuDelivery)
            .join(TaskStream, TaskStream.task_id == FeishuDelivery.task_id)
            .where(TaskStream.bot_id == transport.bot_id, FeishuDelivery.message_id == mid)
        )
    try:
        if delivery is not None:
            if delivery.card_id and delivery.is_static:
                card_id = api_id(delivery.card_id)
                box = delivery.layout.get("recommendations", {}).get(used.row)
                if box:
                    try:
                        await transport.call(
                            "PUT",
                            f"/open-apis/cardkit/v1/cards/{card_id}/elements/{used.row}",
                            json={
                                "sequence": await transport.sequence(delivery.task_id),
                                "element": card_json(submitted_box(box, used, user)),
                            },
                        )
                        return
                    except FeishuError as exc:
                        if exc.code not in CARD_CONTENT_ERRORS:
                            raise
                        # 飞书不接受整框替换时，仍按普通回复按钮尝试禁用。
                        log.warning("feishu_recommend_box_rejected", code=exc.code, item_id=item.id)
                await transport.call(
                    "POST",
                    f"/open-apis/cardkit/v1/cards/{card_id}/batch_update",
                    json={
                        "sequence": await transport.sequence(delivery.task_id),
                        "actions": card_json(batch_actions(used, user)),
                    },
                )
            return
        async with transport.factory() as session:
            sent = await session.scalar(
                select(OutboxItem)
                .where(
                    OutboxItem.bot_id == transport.bot_id,
                    OutboxItem.status == "sent",
                    OutboxItem.payload["_feishu_message_id"].astext == mid,
                )
                .order_by(OutboxItem.id.desc())
                .limit(1)
            )
            card = sent.payload.get("card") if sent is not None else None
            if sent is None or not isinstance(card, dict) or card.get("schema") != "2.0":
                return
            updated = copy.deepcopy(card)
            if not mark_card(updated, used, user):
                return
            await transport.call(
                "PATCH",
                f"/open-apis/im/v1/messages/{mid}",
                json={"content": card_json({k: v for k, v in updated.items() if k != "task_id"})},
            )
            sent.payload = {**sent.payload, "card": updated}
            await session.commit()
    except FeishuError as exc:
        if exc.code not in CARD_CONTENT_ERRORS:
            raise
        log.warning("feishu_reply_used_rejected", code=exc.code, item_id=item.id)


async def expire_followups(transport: FeishuTransport, item: OutboxItem) -> None:
    """建议追问到期：把那组按钮置灰。主卡按投递记录局部更新，续卡整卡 PATCH。

    续卡的消息 ID 到点才查（排这条时续卡还没发出）；续卡被拒改发了普通消息、投递记录已经
    清理时什么也不做。只是外观：过期由应答回调时按按钮里的时刻判定。
    """
    from coreman.runtime.gateway_feishu.transport import CARD_CONTENT_ERRORS, api_id, card_json

    raw = item.payload.get("_followups_expire")
    buttons = [b for b in raw if isinstance(b, str)] if isinstance(raw, list) else []
    if not buttons:
        return
    async with transport.factory() as session:
        mid = item.target.get("message_id")
        dedupe = item.target.get("outbox_dedupe")
        if not mid and isinstance(dedupe, str):
            sent = await session.scalar(
                select(OutboxItem).where(
                    OutboxItem.bot_id == transport.bot_id,
                    OutboxItem.dedupe_key == dedupe,
                    OutboxItem.status == "sent",
                )
            )
            mid = sent.payload.get("_feishu_message_id") if sent is not None else None
        if not isinstance(mid, str) or not mid:
            return
        mid = api_id(mid)
        delivery = await session.scalar(
            select(FeishuDelivery)
            .join(TaskStream, TaskStream.task_id == FeishuDelivery.task_id)
            .where(TaskStream.bot_id == transport.bot_id, FeishuDelivery.message_id == mid)
        )
    try:
        if delivery is not None:
            if delivery.card_id and delivery.is_static:
                await transport.call(
                    "POST",
                    f"/open-apis/cardkit/v1/cards/{api_id(delivery.card_id)}/batch_update",
                    json={
                        "sequence": await transport.sequence(delivery.task_id),
                        "actions": card_json(expire_actions(buttons)),
                    },
                )
            return
        async with transport.factory() as session:
            sent = await session.scalar(
                select(OutboxItem)
                .where(
                    OutboxItem.bot_id == transport.bot_id,
                    OutboxItem.status == "sent",
                    OutboxItem.payload["_feishu_message_id"].astext == mid,
                )
                .order_by(OutboxItem.id.desc())
                .limit(1)
            )
            card = sent.payload.get("card") if sent is not None else None
            if sent is None or not isinstance(card, dict) or card.get("schema") != "2.0":
                return
            updated = copy.deepcopy(card)
            if not expire_card(updated, buttons):
                return
            await transport.call(
                "PATCH",
                f"/open-apis/im/v1/messages/{mid}",
                json={"content": card_json({k: v for k, v in updated.items() if k != "task_id"})},
            )
            sent.payload = {**sent.payload, "card": updated}
            await session.commit()
    except FeishuError as exc:
        if exc.code not in CARD_CONTENT_ERRORS:
            raise
        log.warning("feishu_followups_expire_rejected", code=exc.code, item_id=item.id)
