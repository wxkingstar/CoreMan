"""「上一条还在处理」卡片的点击：现在就告诉它、等它做完再做这条、停下上一条先做这条、看看上一条的进度（看完这条就放弃），或者放弃这条。

只认发这条消息的本人点；别人点了不回卡（回了就等于替他把卡改掉）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import busy_choice, steering, topics
from coreman.core.db.models import Bot, Task
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.chat.queued_batch import MERGED
from coreman.runtime.worker.context import TaskContext


async def handle(
    session: AsyncSession, ctx: TaskContext, bot: Bot, action: dict[str, Any], icon: str
) -> tuple[str, dict[str, Any] | None]:
    """返回 (结果, 要换上的卡片)；卡片为 None 表示不动原卡。"""
    card_task_id = str(action.get("task_id") or "")
    target_id = busy_choice.parse_card_task_id(card_task_id)
    target = await session.get(Task, target_id, populate_existing=True) if target_id else None
    clicker = str(ctx.task.payload.get("platform_user_id") or "")
    if (
        target is None
        or target.bot_id != bot.id
        or target.kind != "chat"
        or topics.chat_of(str(target.session_key)) != str(ctx.task.payload.get("chat_id") or "")
        or not clicker
        or str(target.payload.get("platform_user_id") or "") != clicker
    ):
        ctx.log.info("busy_choice_ignored", target_task_id=target_id)
        return "ignored", None

    def card(key: str, summary: str = "") -> dict[str, Any]:
        return busy_choice.result_card(
            bot.platform,
            card_task_id,
            title=msg(f"busy_{key}_title", ctx.locale),
            desc=msg(f"busy_{key}_desc", ctx.locale),
            summary=summary,
            icon_url=icon,
            locale=ctx.locale,
        )

    if target.error_code == MERGED:
        return "late", card("late")
    if target.cancel_requested_at is not None or target.status in ("cancelled", "failed"):
        return "gone", card("gone")
    if target.status != "queued":
        return "late", card("late")
    choice = str(action.get("event_key") or "")
    if choice in (busy_choice.BG_WAIT, busy_choice.BG_STOP):
        return await _background_choice(session, target, choice, card)
    if target.payload.get("stale_hold"):
        if choice == busy_choice.DROP:
            if not await _drop(session, target):
                return "late", card("late")
            return "drop", card("dropped")
        if choice in (busy_choice.RESUME, busy_choice.WAIT, busy_choice.STOP):
            await tasks.release_hold(session, target)
            return "resume", card("resumed")
        return "ignored", None
    if choice in (busy_choice.RESUME, busy_choice.DROP):
        return "late", card("late")
    if choice == busy_choice.ADJUST:
        return await _adjust(session, target, clicker, card)
    if choice == busy_choice.STEER:
        return await _steer(session, target, clicker, card)
    if choice == busy_choice.CANCEL:
        if not await _drop(session, target):
            return "late", card("late")
        return "drop", card("dropped")
    if choice == busy_choice.WAIT:
        # 明确说了要等：轮到时不再问一次。卡片管着的几条都算，已经要插话的不动。
        for row in await steering.queued_from(session, target, clicker):
            if not steering.joinable(row):
                row.payload = {**row.payload, steering.WAIT_KEY: True}
        return "wait", card("wait", msg("busy_wait_summary", ctx.locale))
    if choice == busy_choice.PROGRESS:
        view = await busy_choice.progress_snapshot(
            session, bot.id, str(target.session_key), clicker, before_task_id=target.id
        )
        if view is None:
            # 上一条刚好做完：没有进度可看，这条照常处理。
            return "progress", card("prevdone")
        # 问进度的消息看完就没用了：放弃这条，卡上不再留按钮。
        if not await _drop(session, target):
            return "late", card("late")
        return "progress", busy_choice.progress_card(
            bot.platform, target.id, view, icon_url=icon, locale=ctx.locale
        )
    if choice != busy_choice.STOP:
        ctx.log.warning("busy_choice_unknown", choice=choice)
        return "ignored", None
    # 只停这个人自己排在前面的消息；群里别人交代的事照样做完。
    ahead = await session.execute(
        select(Task.id, Task.status).where(
            Task.bot_id == bot.id,
            Task.session_key == target.session_key,
            Task.kind == "chat",
            Task.status.in_(tasks.OPEN),
            Task.id < target.id,
            Task.payload["platform_user_id"].astext == clicker,
        )
    )
    started = False
    for tid, status in list(ahead):
        if await tasks.request_cancel(session, tid, "user_stop"):
            started = started or status in tasks.ACTIVE
    if started:
        # 停下的是已经开跑的：新一轮的本轮块据此告诉模型上一条做到一半被停了，别接着做它。
        target.payload = {**target.payload, "stopped_previous": True}
    return "stop", card("stopped")


async def _drop(session: AsyncSession, target: Task) -> bool:
    """放弃还在排队的这条；点的同时正好开始处理了就不动它，返回 False。"""
    await session.refresh(target, with_for_update=True)
    if target.status != "queued":
        return False
    await tasks.finish(session, target.id, status="cancelled", error_code="user_dropped")
    return True


async def _steer(
    session: AsyncSession, target: Task, clicker: str, card: Callable[[str], dict[str, Any]]
) -> tuple[str, dict[str, Any] | None]:
    """现在就告诉它：标上插话，由正在跑的那一轮送进去；没赶上就照常单独处理。

    卡片管着的几条一起送。之前选过等的留在后面，只送后来补的；没有后来补的，就是改主意要送它。
    """
    if not await steering.working_for(session, target.bot_id, str(target.session_key), clicker):
        return "late", card("prevdone")
    rows = [
        row for row in await steering.queued_from(session, target, clicker) if steering.offered(row)
    ]
    fresh = [row for row in rows if not steering.set_aside(row)]
    if not rows:
        return "late", card("late")
    for row in fresh or rows:
        # 选过了：之后再发的另发一张卡。
        payload = {k: v for k, v in row.payload.items() if k != "busy_offer"}
        row.payload = {**payload, steering.STEER_KEY: True}
    return "steer", card("steer_rest" if fresh and len(fresh) < len(rows) else "steer")


async def _adjust(
    session: AsyncSession, target: Task, clicker: str, card: Callable[[str], dict[str, Any]]
) -> tuple[str, dict[str, Any] | None]:
    """补的话还没读到就不想等了：停下正在跑的那一轮，下一轮照补充接着做。"""
    running = await session.scalars(
        select(Task.id).where(
            Task.bot_id == target.bot_id,
            Task.session_key == target.session_key,
            Task.kind == "chat",
            Task.status.in_(tasks.ACTIVE),
            Task.id < target.id,
            Task.payload["platform_user_id"].astext == clicker,
        )
    )
    stopped = [
        tid for tid in list(running) if await tasks.request_cancel(session, tid, "user_stop")
    ]
    if not stopped:
        return "late", card("prevdone")
    target.payload = {**target.payload, "stopped_to_adjust": True}
    return "stop", card("adjust")


async def _background_choice(
    session: AsyncSession,
    target: Task,
    choice: str,
    card: Callable[[str], dict[str, Any]],
) -> tuple[str, dict[str, Any] | None]:
    """会话在后台阶段时排队的消息：等后台做完，或停掉后台任务先处理这条。

    停掉的权限：能在这个会话里发消息的人都能停（点卡片的就是发这条消息的人）；群里发「停止」命令
    比这严，只有开工那一轮的提问人与员工管理员能停。
    关掉之后驱动收尾，后台阶段结束时放行这条消息。
    """
    from coreman.core.chat import background_runs
    from coreman.core.db.models import BackgroundRun

    held = target.payload.get("background_hold")
    run = await session.get(BackgroundRun, int(held), with_for_update=True) if held else None
    if run is None or run.state != "running":
        return "late", card("bg_done")
    if choice == busy_choice.BG_WAIT:
        target.payload = {**target.payload, "busy_wait": True}
        return "wait", card("bg_wait")
    await background_runs.request_close(session, run, "user")
    return "stop", card("bg_stopped")
