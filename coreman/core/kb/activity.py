"""知识库里两类按平台记录整理出来的来源：定时任务、业务系统调用统计。

定时任务只读发到群里的：每个目标群都在知识库的群名单里判定为可读（不在黑名单、不是外部群、
群名不敏感、不是单人群）。发给个人的、一次性的、个人助理的都不读，和私聊不进知识库是同一条线。

调用统计只有次数，不带任何调用内容和调用人：按系统、操作、AI 员工汇总近 30 天实际执行过的
调用，换成「很常用 / 常用」这样的档位，档位不变材料就不变，不会天天重抽。测试环境的系统不算。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import Date, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import rules_backup
from coreman.core.db.models import (
    Bot,
    BusinessSystem,
    CronJob,
    KnowledgeChat,
    SystemCall,
    SystemCatalog,
    User,
)
from coreman.core.kb.sources import RISKS, Collected, clip, doc_unit

CRON_PROMPT_CHARS = 600
USAGE_DAYS = 30
USAGE_OPERATIONS = 12
# 一个操作近 30 天少于这么多次就不算「常用」，不写进材料。
USAGE_MIN_CALLS = 5
# 只是发起、等人确认，或被拒绝、参数不对的，都不算真的用过。
NOT_RUN = ("proposed", "batch_proposed", "staged", "denied", "invalid")
USAGE_BOTS = 3
USAGE_BOT_SHARE = 0.2
LEVELS = ((100.0, "很常用"), (10.0, "常用"), (1.0, "时常用到"), (0.0, "偶尔用到"))


async def readable_chats(session: AsyncSession) -> set[tuple[str, str]]:
    """群名单里判定为可读的群；从没查过的不算。"""
    rows = (
        await session.execute(
            select(KnowledgeChat.platform, KnowledgeChat.chat_id).where(
                KnowledgeChat.manual.is_(False),
                KnowledgeChat.skip_reason.is_(None),
                KnowledgeChat.checked_at.is_not(None),
            )
        )
    ).all()
    return {(platform, chat_id) for platform, chat_id in rows}


def render_job(job: CronJob, creator: str) -> str:
    lines = [
        f"## 「{clip(job.name, 80)}」",
        f"- 时间表：`{job.cron_expression}`（时区 {job.timezone}）",
    ]
    lines.append(f"- 发到：{len(job.target_chats)} 个群")
    if job.execution_mode == "personal_ai":
        lines.append("- 以创建人的身份执行")
    if creator:
        lines.append(f"- 创建人：{creator}")
    if job.prompt:
        prompt, _ = rules_backup.redact(clip(job.prompt, CRON_PROMPT_CHARS))
        lines.append(f"- 要做的事：{prompt}")
    return "\n".join(lines)


async def reports(
    session: AsyncSession, target: Bot, cursor: Mapping[str, Any], today: date
) -> Collected:
    """各 AI 员工按时自动执行、结果发到群里的任务，一个员工一份材料。"""
    rows = (
        await session.execute(
            select(CronJob, Bot)
            .join(Bot, Bot.id == CronJob.bot_id)
            .where(
                CronJob.enabled,
                CronJob.schedule_kind == "recurring",
                Bot.kind == "standard",
                Bot.enabled,
                Bot.id != target.id,
            )
            .order_by(Bot.bot_key, CronJob.name, CronJob.id)
        )
    ).all()
    readable = await readable_chats(session)
    creators = {
        user_id: name
        for user_id, name in (
            await session.execute(
                select(User.id, User.display_name).where(
                    User.id.in_({job.created_by for job, _ in rows})
                )
            )
        ).all()
    }
    out = Collected()
    by_bot: dict[str, tuple[Bot, list[str]]] = {}
    for job, bot in rows:
        if not job.target_chats:
            # 发给个人的：和私聊一样不读。
            out.note("cron_skipped_personal")
            continue
        if any((bot.platform, chat_id) not in readable for chat_id in job.target_chats):
            out.note("cron_skipped_chat")
            continue
        by_bot.setdefault(bot.bot_key, (bot, []))[1].append(
            render_job(job, creators.get(job.created_by, ""))
        )
    for key, (bot, jobs) in by_bot.items():
        text = "\n\n".join([f"# AI 员工「{bot.name}」按时自动执行、发到群里的任务", *jobs])
        unit = doc_unit(
            "cron",
            key,
            f"cron:{key}",
            f"AI 员工「{bot.name}」的定时任务",
            text,
            cursor.get(key),
            today,
        )
        if unit is not None:
            out.units.append(unit)
    return out


def level(per_day: float) -> tuple[int, str]:
    for rank, (floor, name) in enumerate(LEVELS):
        if per_day >= floor:
            return rank, name
    return len(LEVELS) - 1, LEVELS[-1][1]


async def usage(
    session: AsyncSession, cursor: Mapping[str, Any], today: date, now: datetime
) -> Collected:
    """近 30 天各业务系统最常被用来做什么、主要由哪些 AI 员工发起。一个系统一份材料。"""
    since = now - timedelta(days=USAGE_DAYS)
    standard = select(Bot.id).where(Bot.kind == "standard")
    executed = (
        SystemCall.called_at >= since,
        SystemCall.outcome.not_in(NOT_RUN),
        SystemCall.bot_id.in_(standard),
    )
    days = (
        await session.execute(
            select(func.count(func.distinct(cast(SystemCall.called_at, Date)))).where(*executed)
        )
    ).scalar_one()
    out = Collected()
    if not days:
        return out
    counts: dict[str, dict[str, dict[Any, int]]] = {}
    for system_key, op_id, bot_id, count in (
        await session.execute(
            select(SystemCall.system_key, SystemCall.operation_id, SystemCall.bot_id, func.count())
            .where(*executed)
            .group_by(SystemCall.system_key, SystemCall.operation_id, SystemCall.bot_id)
        )
    ).all():
        counts.setdefault(system_key, {}).setdefault(op_id, {})[bot_id] = count
    systems = (
        (
            await session.execute(
                select(BusinessSystem)
                .where(
                    BusinessSystem.enabled,
                    BusinessSystem.environment != "test",
                    BusinessSystem.key.in_(list(counts)),
                )
                .order_by(BusinessSystem.sort_order, BusinessSystem.key)
            )
        )
        .scalars()
        .all()
    )
    compiled = {
        row.system_key: row.compiled or {}
        for row in (
            await session.execute(
                select(SystemCatalog).where(SystemCatalog.system_key.in_(list(counts)))
            )
        ).scalars()
    }
    names = dict((await session.execute(select(Bot.id, Bot.name))).tuples().all())
    for system in systems:
        operations = compiled.get(system.key, {}).get("operations")
        operations = operations if isinstance(operations, dict) else {}
        ranked: list[tuple[int, str, str]] = []
        for op_id, by_bot in counts[system.key].items():
            op = operations.get(op_id)
            total = sum(by_bot.values())
            if not isinstance(op, dict) or op.get("deprecated") or total < USAGE_MIN_CALLS:
                continue
            summary = clip(op.get("summary"), 120)
            if not summary:
                continue
            rank, name = level(total / days)
            callers = [
                f"「{names[bot_id]}」"
                for bot_id, count in sorted(by_bot.items(), key=lambda kv: (-kv[1], str(kv[0])))
                if bot_id in names and count / total >= USAGE_BOT_SHARE
            ][:USAGE_BOTS]
            who = f"，主要由 AI 员工{'、'.join(callers)}发起" if callers else ""
            risk = RISKS.get(str(op.get("risk")), "写")
            ranked.append((rank, summary, f"- {summary}（{risk}）：{name}{who}"))
        if not ranked:
            continue
        # 先按档位、再按名字排：同一档里次数此消彼长，材料不跟着变。
        ranked.sort(key=lambda item: (item[0], item[1]))
        text = "\n".join(
            [
                f"# 业务系统「{system.name}」近 {USAGE_DAYS} 天经平台实际执行的调用",
                "统计的是 AI 员工经平台代理真正执行过的操作，"
                "用来看大家最常让 AI 员工在这个系统里做什么。",
                "",
                "## 最常用的操作（从常用到少用）",
                *[line for *_, line in ranked[:USAGE_OPERATIONS]],
            ]
        )
        unit = doc_unit(
            "usage",
            system.key,
            f"usage:{system.key}",
            f"业务系统「{system.name}」的调用统计",
            text,
            cursor.get(system.key),
            today,
        )
        if unit is not None:
            out.units.append(unit)
    return out
