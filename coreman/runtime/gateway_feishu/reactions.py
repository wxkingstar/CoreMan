"""Durable, best-effort typing lifecycle, independent of answer delivery retries.

「收到即打」：消息入队的同一事务里排一条出站条目（`received`），出站循环领到就在原消息上打
表情，不等 worker 开流。打上之后条目留在队列里，隔几秒看一次这条消息的任务（`follow_received`）：

- 开流了：`typing` 第一次要打表情时把这一个接过去、记到投递记录上，之后照旧由它在首段正文
  送达、结束、失败或取消时撤掉，不会打第二个；
- 没开流任务就结束了（并进别的轮次、被取消、排队过期、开流前失败）：这里撤掉。

条目和表情 id 都在库里，网关重启、交接之后由接手的进程接着管。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.bus import outbox
from coreman.core.chat.card_replies import REPLY_BUTTON
from coreman.core.db.models import FeishuDelivery, OutboxItem, Task, TaskStream
from coreman.core.logging import get_logger
from coreman.core.platforms.feishu import FeishuError
from coreman.core.wecom.messages import InboundMessage

if TYPE_CHECKING:
    from coreman.runtime.gateway_feishu.transport import FeishuTransport

log = get_logger(__name__)

# 「收到即打」出站条目的载荷键，值是 {"task": 任务号, "reaction_id": 表情 id, "failures": 次数}：
# 表情 id 打上之后才有，次数是撤失败了几回。
RECEIVED = "_received"
# 打上之后隔这么久看一次这条消息有没有下文。
RECEIVED_POLL_SECONDS = 5.0
# 撤不掉时一共试这么多次，间隔逐次加倍（消息已被撤回时永远撤不掉）。
RECEIVED_CLEAR_ATTEMPTS = 6


def received_key(bot_id: uuid.UUID, message_id: str) -> str:
    return f"received:{bot_id}:{message_id}"


async def received(
    session: AsyncSession, bot_id: uuid.UUID, message: InboundMessage, task: Task
) -> None:
    """消息入队的同一事务里调用：私聊消息、群里 @ 机器人的消息排一条「收到即打」。

    重置、停止走快车道、马上有回执，不打；回复按钮的点击已经有提示，表情照旧等开流；个人助理
    不打「打字中」。平台重推同一条消息时入队那一步就返回了，走不到这里。
    """
    if (
        task.kind != "chat"
        or message.sender.sender_type == "bot"
        or REPLY_BUTTON in message.reply_context
        or not (message.chat_type == "single" or message.mentions_bot)
        or await sealed.owner_of(session, bot_id) is not None
    ):
        return
    await outbox.add(
        session,
        bot_id=bot_id,
        platform="feishu",
        kind="send",
        dedupe_key=received_key(bot_id, message.message_id),
        target={"chat_id": message.chat_id, "message_id": message.message_id},
        payload={RECEIVED: {"task": task.id}},
    )


async def follow_received(
    transport: FeishuTransport, session: AsyncSession, item: OutboxItem
) -> float | None:
    """出站循环领到「收到即打」条目：还没打就打上；打过了，这条消息没有下文了就撤掉。

    返回多少秒后再看一次，None 表示这条了结了（被 `typing` 接走的条目不会再被领到）。
    打不上、撤不掉都只记一笔：这里出什么错都不影响消息的处理和回复。
    """
    from coreman.runtime.gateway_feishu.transport import api_id

    state = dict(item.payload[RECEIVED])
    row = (
        await session.execute(
            select(
                Task.finished_at,
                TaskStream.task_id,
                TaskStream.delivery_mode,
                TaskStream.finish_pushed_at,
            )
            .outerjoin(TaskStream, TaskStream.task_id == Task.id)
            .where(Task.id == state.get("task"))
        )
    ).first()
    opened = row is not None and row.task_id is not None
    # 还有下文：任务没结束，或者回复还没推完（推的时候 `typing` 会把表情接过去）。
    pending = row is not None and (
        row.finished_at is None
        or (opened and row.delivery_mode == "stream" and row.finish_pushed_at is None)
    )
    try:
        base = f"/open-apis/im/v1/messages/{api_id(item.target.get('message_id'))}/reactions"
        if not state.get("reaction_id"):
            if not pending or opened:
                # 轮到打的时候已经有结果，或者已经开流（开流后的表情归 `typing`）：不打了。
                return None
            result = await transport.call(
                "POST", base, json={"reaction_type": {"emoji_type": "Typing"}}
            )
            state["reaction_id"] = api_id((result.get("data") or {}).get("reaction_id"))
        elif not pending:
            await transport.call("DELETE", f"{base}/{api_id(state['reaction_id'])}")
            return None
        wait = RECEIVED_POLL_SECONDS
    except FeishuError as exc:
        # 没权限、消息已撤回、接口抖动。打不上就不打了（开流时 `typing` 照旧会试）；
        # 撤不掉的过一会儿再试，试够次数为止。
        state["failures"] = int(state.get("failures") or 0) + 1
        log.info("feishu_received_reaction_failed", code=exc.code, failures=state["failures"])
        if not state.get("reaction_id") or state["failures"] >= RECEIVED_CLEAR_ATTEMPTS:
            return None
        wait = min(300.0, RECEIVED_POLL_SECONDS * 2 ** state["failures"])
    item.payload = {**item.payload, RECEIVED: state}
    return wait


async def _adopt_received(session: AsyncSession, bot_id: uuid.UUID, message_id: str) -> str | None:
    """这条消息入队时打过的表情：有就接过来（条目了结），返回表情 id；没有返回 None。"""
    item = await session.scalar(
        select(OutboxItem).where(
            OutboxItem.dedupe_key == received_key(bot_id, message_id),
            OutboxItem.status == "pending",
        )
    )
    reaction_id = (item.payload.get(RECEIVED) or {}).get("reaction_id") if item else None
    if item is None or not reaction_id:
        return None
    await outbox.mark_sent(session, item.id)
    return str(reaction_id)


async def typing(transport: FeishuTransport, task_id: int, *, done: bool = False) -> None:
    from coreman.runtime.gateway_feishu.transport import api_id

    async with transport.factory() as session:
        delivery = await session.get(FeishuDelivery, task_id)
        row = await session.get(TaskStream, task_id)
        if delivery is None or row is None:
            return
        if done:
            delivery.reaction_done = True
            await session.commit()
        mid = row.reply_context.get("message_id")
        if (
            not mid
            or row.reply_context.get("_collaboration_helper")
            or (row.reply_context.get("_observe") and not row.reply_context.get("_dispatch"))
        ):
            return
        if delivery.reaction_done and not delivery.reaction_id:
            return
        if delivery.reaction_retry_at and delivery.reaction_retry_at > datetime.now(UTC):
            return
        try:
            base = f"/open-apis/im/v1/messages/{api_id(mid)}/reactions"
            if delivery.reaction_done:
                await transport.call("DELETE", f"{base}/{api_id(delivery.reaction_id)}")
                delivery.reaction_id = None
            elif not delivery.reaction_id and not transport._private:
                # 个人助理不打「打字中」：所有者的会话里它只在要启动调查时打「处理中」。
                # 这条消息入队时已经打过的（见 `received`）：接过来接着管，不打第二个。
                delivery.reaction_id = await _adopt_received(session, transport.bot_id, mid)
                if not delivery.reaction_id:
                    result = await transport.call(
                        "POST", base, json={"reaction_type": {"emoji_type": "Typing"}}
                    )
                    delivery.reaction_id = api_id((result.get("data") or {}).get("reaction_id"))
            delivery.reaction_failures = 0
            delivery.reaction_retry_at = None
        except FeishuError:
            # Missing permissions or a transient platform error must never block the answer.
            delivery.reaction_failures += 1
            delivery.reaction_retry_at = datetime.now(UTC) + timedelta(
                seconds=min(300, 2 ** min(delivery.reaction_failures, 9))
            )
        await session.commit()


async def clean_finished(transport: FeishuTransport) -> None:
    """Retry cleanup even after the stream has been marked fully delivered."""
    async with transport.factory() as session:
        ids = list(
            await session.scalars(
                select(FeishuDelivery.task_id)
                .join(TaskStream, TaskStream.task_id == FeishuDelivery.task_id)
                .where(
                    TaskStream.bot_id == transport.bot_id,
                    FeishuDelivery.reaction_done.is_(True),
                    FeishuDelivery.reaction_id.is_not(None),
                    or_(
                        FeishuDelivery.reaction_retry_at.is_(None),
                        FeishuDelivery.reaction_retry_at <= datetime.now(UTC),
                    ),
                )
                .limit(50)
            )
        )
    for task_id in ids:
        await typing(transport, task_id)
