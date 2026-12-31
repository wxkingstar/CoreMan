"""定时执行什么时候不推送：没有要说的，或同一个任务接连失败。

- 约束提示词约定：任务只要求「有变化才告诉我」而这次没有变化时，整条回复只写 `CRON_NO_PUSH`。
  平台把这次记为完成、保留运行记录，不投递。标记混在正文里的照常投递；人点「立即运行」的、
  答应过会推送结果的续跑，仍发一条说明。
- 接连失败的只报第一次，之后每天最多提醒一次；恢复、被停用时各交代一次。任务改过之后再失败，
  重新从头报。「报过」以投递记录里的 `told_version` 为准：没有成功入队的不算报过。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Integer, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.cron.access import job_config
from coreman.core.cron.delivery import enqueue_result
from coreman.core.db.models import Bot, CronJob, CronRun
from coreman.core.i18n.messages import msg

MARKER = "CRON_NO_PUSH"
# 只认结尾处独占一行的标记：正文里引用到这个词不算。
_TAIL = re.compile(rf"(?:(?:\A|\n)\s*`{{0,3}}{MARKER}`{{0,3}}[ \t]*)+\s*\Z")

NOTHING = "nothing_to_report"
REPEATED = "repeated_failure"
FAILED = ("failed", "failed_precheck")
# 比一天短一点：每天跑一次的任务，前后两次结束时间差几分钟也不会隔天才报。
REMIND_AFTER = timedelta(hours=20)


def body(reply: str) -> str:
    """要推送的正文：去掉结尾的标记行；整条只有标记的是空串。"""
    return _TAIL.sub("", reply)


@dataclass(frozen=True)
class Streak:
    """到这一次之前，接连失败了几次。"""

    failures: int
    # 任务没改过，而且一天内已经报过。
    told: bool
    last_status: str | None


async def streak(session: AsyncSession, job: CronJob, now: datetime, run_id: int | None) -> Streak:
    """`run_id` 之前（不给就是到现在）的连续失败。跳过、取消、没跑完的不算，也不打断。"""
    mine = [CronRun.cron_job_id == job.id]
    if run_id is not None:
        mine.append(CronRun.id < run_id)
    ended = await session.scalar(
        select(func.max(CronRun.id)).where(
            *mine,
            or_(
                CronRun.status.in_(("success", "incomplete")), CronRun.delivery.has_key("recovered")
            ),
        )
    )
    failed = [
        *mine,
        CronRun.id > (ended or 0),
        CronRun.status.in_(FAILED),
        # 取消的执行也记成 failed，但从不推送，投递记录是空的。
        CronRun.delivery != literal_column("'{}'::jsonb"),
    ]
    count = await session.scalar(select(func.count()).select_from(CronRun).where(*failed)) or 0
    if not count:
        return Streak(0, False, None)
    told = await session.scalar(
        select(CronRun.id)
        .where(
            *failed,
            CronRun.delivery["told_version"].astext.cast(Integer) == job.version,
            CronRun.finished_at > now - REMIND_AFTER,
        )
        .limit(1)
    )
    last = await session.scalar(
        select(CronRun.status).where(*failed).order_by(CronRun.id.desc()).limit(1)
    )
    return Streak(count, told is not None, last)


def failure_text(
    job: CronJob | None, before: Streak, *, name: str, bot: str, reason: str, locale: str = "zh"
) -> str:
    text = msg("cron_failed", locale, name=name, bot=bot, reason=reason)
    if job is None or job.schedule_kind == "once":
        return text
    if before.failures:
        return text + msg("cron_failed_again", locale, count=before.failures + 1)
    return text + msg("cron_failed_first", locale)


def mark_told(delivery: dict[str, Any], job: CronJob | None) -> dict[str, Any]:
    """失败提醒真的入了队，才记下「报过」。"""
    if job is None or not delivery["outbox_ids"]:
        return delivery
    return {**delivery, "told_version": job.version}


async def tell_stopped(
    session: AsyncSession,
    job: CronJob,
    bot: Bot | None,
    now: datetime,
    *,
    by: uuid.UUID | None = None,
) -> None:
    """任务在接连失败时停用：告诉收到过失败提醒的人，不会再有下文了。`by` 是停用它的人，他自己
    知道，不再发给他；系统停用的发给所有接收人。成员本人的任务只告诉本人：停用的原因可能正是他
    不在那个群里了。"""
    if bot is None or not bot.enabled or job.schedule_kind == "once":
        return
    before = await streak(session, job, now, None)
    if not before.failures:
        return
    config: dict[str, Any] = job_config(job)
    fallback: uuid.UUID | None = job.created_by
    if job.execution_mode == "personal_ai":
        config |= {"target_users": [str(job.created_by)], "target_chats": []}
    if by is not None:
        config["target_users"] = [uid for uid in config["target_users"] if uid != str(by)]
        fallback = None if by == job.created_by else fallback
    await enqueue_result(
        session,
        bot=bot,
        config=config,
        run_id=f"{job.id}:stopped:{job.version}",
        content=msg("cron_stopped", name=job.name, bot=bot.name, count=before.failures),
        fallback_user_id=fallback,
    )
