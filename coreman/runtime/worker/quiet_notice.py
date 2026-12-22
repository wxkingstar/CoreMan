"""「已经很久没有新进展」提醒卡的点击：继续等，或停下这一轮、接着处理后面排着的消息。

只认这一轮的提问人；别人点了不回卡（回了就等于替他把卡改掉）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import busy_choice, liveness, quiet_notice, stream_stop, topics
from coreman.core.db.models import Bot, Task
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.context import TaskContext


async def handle(
    session: AsyncSession, ctx: TaskContext, bot: Bot, action: dict[str, Any], icon: str
) -> tuple[str, dict[str, Any] | None]:
    """返回 (结果, 要换上的卡片)；卡片为 None 表示不动原卡。"""
    card_id = str(action.get("task_id") or "")
    target_id = quiet_notice.parse_card_task_id(card_id)
    target = await session.get(Task, target_id, populate_existing=True) if target_id else None
    if (
        target is None
        or target.bot_id != bot.id
        or target.kind != "chat"
        or topics.chat_of(str(target.session_key)) != str(ctx.task.payload.get("chat_id") or "")
        or not stream_stop.asked_by(target, str(ctx.task.payload.get("platform_user_id") or ""))
    ):
        ctx.log.info("quiet_notice_ignored", target_task_id=target_id)
        return "ignored", None

    def card(key: str, **params: object) -> dict[str, Any]:
        return busy_choice.result_card(
            bot.platform,
            card_id,
            title=msg(f"quiet_{key}_title", ctx.locale),
            desc=msg(f"quiet_{key}_desc", ctx.locale, **params),
            icon_url=icon,
            locale=ctx.locale,
        )

    if target.status not in tasks.OPEN or target.cancel_requested_at is not None:
        return "late", card("late")
    choice = action.get("event_key")
    if choice == quiet_notice.WAIT:
        return "wait", card("wait", m=liveness.STUCK_STOP_SECONDS // 60)
    if choice != quiet_notice.STOP:
        return "ignored", None
    waiting = await quiet_notice.waiting_behind(session, target)
    if not await tasks.request_cancel(session, target.id, "user_stop"):
        return "late", card("late")
    following = await session.get(Task, waiting[0]) if waiting else None
    if following is None:
        return "stop", card("stopped")
    # 他刚选了接着做后面的：开工前不再问「等了很久还要不要做」，并告诉模型上一条被停了。
    following.payload = {**following.payload, "stopped_previous": True}
    return "stop", card("stopped_next")
