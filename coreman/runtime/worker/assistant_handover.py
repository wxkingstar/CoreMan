"""交回事项的一轮：平台把盯消息攒下的条目写成整理稿，在助理的主会话里跑一轮。"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import delivery, handover
from coreman.core.assistants.kinds import HANDOVER_KIND
from coreman.core.chat import sessions
from coreman.core.db.models import AssistantSettings, Bot
from coreman.runtime.worker.chat.models import Intake, Prepared, Verdict
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.platform_turn import SilentTurnHandler


class AssistantHandoverHandler(SilentTurnHandler):
    """文本取自绑在这一轮上的收件箱条目；收尾时按这一轮的结局给条目记账。

    不出声：所有者不在场，这一轮的回复不发给任何人；要他知道的事由助理记成待汇报
    （`assistant_report`），平台合并进摘要（`digest.py`）。

    `_text` 只读：基类在占会话之前调它，让路放回队列后每次重新认领都会再调一次。条目的
    绑定在入队时就定了（`delivery.dispatch`），这里不绑新的、不改状态；真的开了流才给条目记一次
    「交回过」（`delivery.opened`）。没跑到收尾的结局
    （开流前被取消、暂停、让路放弃）由 scheduler 的 `delivery.reconcile` 记账。
    """

    kind = HANDOVER_KIND
    INACTIVE = "handover_inactive"
    OWNER_CHANGED = "handover_owner_changed"
    ANNOUNCED = "handover_announced"

    async def _text(self, session: AsyncSession, ctx: TaskContext, bot: Bot) -> str | None:
        prefs = await session.get(AssistantSettings, bot.id)
        if prefs is None or not prefs.watch_enabled:
            return None
        rows = await delivery.bound(session, ctx.task)
        if not rows:
            return None
        zone = delivery.zone_named(prefs.timezone)
        ctx.log.info("assistant_handover_opened", items=len(rows))
        return handover.render(rows, zone)

    async def _session_info(
        self, session: AsyncSession, ctx: TaskContext, intake: Intake, backend: str
    ) -> sessions.SessionInfo:
        info = await super()._session_info(session, ctx, intake, backend)
        # 与开流同一事务：这一轮真的开了，它带的条目才算交回过一次。
        await delivery.opened(session, ctx.task)
        return info

    async def _after_finalize(self, ctx: TaskContext, pre: Prepared, verdict: Verdict) -> None:
        await super()._after_finalize(ctx, pre, verdict)
        ok = verdict.task_status == "succeeded"
        async with ctx.session_factory() as session:
            settled = await delivery.settle(session, ctx.task, ok)
            await session.commit()
        ctx.log.info("assistant_handover_settled", ok=ok, items=settled)
