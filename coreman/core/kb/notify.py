"""知识库运行后给管理员（AI 委员会、平台管理员）的通知。

四种情况会发：这次运行有需要人看的问题（立刻发，不受审阅频率影响）；Wiki 没读全而停下（每天
最多一条，同样不受影响）；连续几天没跑成（每天最多
一条）；平常的审阅摘要（每次运行后发，或每周汇总一次，可以关掉）。

走平台的通知应用，默认私聊全部在职的管理员，可限定到一位管理员。承接员工所在平台没有、或有不止一个带通知能力的
平台应用时发不出去，返回 0。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bus import outbox
from coreman.core.db.models import (
    Bot,
    KnowledgeFeedback,
    KnowledgePage,
    KnowledgeRun,
    KnowledgeStatement,
    PlatformApp,
    User,
    UserIdentity,
)
from coreman.core.kb import pages
from coreman.core.logging import get_logger
from coreman.core.settings_store import SettingsStore

log = get_logger(__name__)

REVIEW_MODES = ("daily", "weekly", "off")
RECIPIENT_KEY = "knowledge.review_recipient_id"
STATE_KEY = "knowledge.review_state"
WEEK = timedelta(days=7)
# 这么久没有一次成功的运行就提醒；提醒之后隔这么久才再提醒。
STALLED_AFTER = timedelta(days=3)
STALLED_EVERY = timedelta(days=1)
SUMMARY_CHARS = 800
LISTED = 5
TODO_LISTED = 10
STATUS = {
    "ok": "正常完成",
    "needs_review": "完成，但有内容需要你看",
    "failed": "失败",
    "skipped": "没有跑",
}
LINT = {
    "routes_too_long": "路由摘要超长",
    "page_too_long": "页面超长",
    "broken_link": "断链",
    "orphan": "孤立页",
    "stale": "长期没更新的页",
}
FOOTER = "详情在管理台的「知识库」页。"


def _ids(values: object) -> str:
    found = [f"K-{value}" for value in values] if isinstance(values, list) else []
    more = f" 等 {len(found)} 个" if len(found) > LISTED else ""
    return "、".join(found[:LISTED]) + more


def problems(report: Mapping[str, Any]) -> list[str]:
    """这次运行里需要人处理的事，一行一件；没有返回空。"""
    out: list[str] = []
    hits = report.get("hits")
    if isinstance(hits, list) and hits:
        shown = "、".join(
            f"{h.get('path')} 第 {h.get('line')} 行（{h.get('rule')}）" for h in hits[:3]
        )
        out.append(f"编译后检查仍有 {len(hits)} 处命中规则过滤：{shown}")
    if report.get("purge_left"):
        out.append(f"清除之后 Wiki 里仍然有这些条目的内容：{_ids(report['purge_left'])}")
    if report.get("lost"):
        out.append(f"整理之后有条目编号从 Wiki 里消失了：{_ids(report['lost'])}")
    return out


def lint_line(report: Mapping[str, Any]) -> str:
    found = report.get("lint")
    if not isinstance(found, list) or not found:
        return ""
    counts = Counter(str(item.get("kind")) for item in found if isinstance(item, dict))
    return "体检：" + "、".join(f"{LINT.get(kind, kind)} {count}" for kind, count in counts.items())


def run_text(report: Mapping[str, Any], day: str) -> str:
    """一次运行的摘要。"""
    lines = [f"【知识库】{day} 的运行：{STATUS.get(str(report.get('status')), '结束')}"]
    extracted, dropped = int(report.get("extracted") or 0), int(report.get("dropped") or 0)
    lines.append(f"并入 Wiki {int(report.get('compiled') or 0)} 条，新抽取 {extracted} 条。")
    reasons = report.get("dropped_reasons")
    if dropped:
        detail = (
            "（" + "、".join(f"{name} {count}" for name, count in reasons.items()) + "）"
            if isinstance(reasons, dict) and reasons
            else ""
        )
        lines.append(f"规则过滤丢弃 {dropped} 条{detail}。")
    if failed := int(report.get("failed_batches") or 0):
        lines.append(f"有 {failed} 批材料没能解析出条目。")
    if report.get("purged"):
        lines.append(f"从 Wiki 里清除了 {report['purged']} 条。")
    if report.get("error"):
        lines.append(f"说明：{report['error']}")
    for item in problems(report):
        lines.append(f"需要处理：{item}")
    if line := lint_line(report):
        lines.append(line)
    summary = str(report.get("summary") or "").strip()
    if summary:
        lines.append("改动：\n" + summary[:SUMMARY_CHARS])
    lines.append(FOOTER)
    return "\n".join(lines)


async def _week_text(
    session: AsyncSession, bot: Bot, since: datetime, after_run: int | None, day: str
) -> str | None:
    """上一条汇总之后各次运行的汇总；没有运行返回 None。

    `after_run` 是触发上一条汇总的那次运行，它已经报过。运行行的 started_at 比记下的汇总时间晚，
    按时间会把它又算一遍；没记过（第一条汇总、旧记录）才按时间取。
    """
    scope = KnowledgeRun.started_at >= since if after_run is None else KnowledgeRun.id > after_run
    rows = (
        (
            await session.execute(
                select(KnowledgeRun)
                .where(KnowledgeRun.bot_id == bot.id, scope)
                .order_by(KnowledgeRun.id)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return None
    done = [row for row in rows if row.status in ("ok", "needs_review")]
    lines = [
        f"【知识库】截至 {day} 的一周：运行 {len(rows)} 次，成功 {len(done)} 次。",
        f"并入 Wiki {sum(row.compiled for row in rows)} 条，"
        f"新抽取 {sum(row.extracted for row in rows)} 条，"
        f"规则过滤丢弃 {sum(row.dropped for row in rows)} 条。",
    ]
    if failed := sum(row.failed_batches for row in rows):
        lines.append(f"有 {failed} 批材料没能解析出条目。")
    if any(row.status == "needs_review" for row in rows):
        lines.append("其中有运行留下了需要处理的问题。")
    lines.append(FOOTER)
    return "\n".join(lines)


async def send(
    session: AsyncSession, bot: Bot, key: str, content: str, recipient_id: str | None
) -> int:
    """发给符合条件的管理员，返回发给了几个人。同一个 `key` 对同一个人只发一次。"""
    apps = list(
        await session.scalars(
            select(PlatformApp).where(
                PlatformApp.platform == bot.platform,
                PlatformApp.enabled,
                PlatformApp.capabilities.contains(["notify"]),
            )
        )
    )
    if len(apps) != 1:
        return 0
    query = (
        select(User.id, UserIdentity.platform_user_id)
        .join(UserIdentity, UserIdentity.user_id == User.id)
        .where(
            User.status == "active",
            User.role.in_(("ai_committee", "platform_admin")),
            UserIdentity.platform == bot.platform,
        )
    )
    if recipient_id is not None:
        query = query.where(User.id == UUID(recipient_id))
    recipients = (await session.execute(query)).all()
    for user_id, platform_user_id in recipients:
        await outbox.add(
            session,
            bot_id=None,
            platform=bot.platform,
            kind="notify",
            dedupe_key=f"knowledge:{key}:{user_id}",
            target={
                "platform_app_id": str(apps[0].id),
                "user_id": str(user_id),
                "platform_user_id": platform_user_id,
            },
            payload={"msgtype": "text", "content": content},
        )
    return len(recipients)


async def todo_text(session: AsyncSession) -> str | None:
    """等管理员定的事，每周汇总一次；正本还在工作目录里、或没有要定的，返回 None。"""
    if await pages.source_of(session) != pages.PLATFORM:
        return None
    waiting = (
        select(KnowledgeStatement)
        .join(KnowledgePage, KnowledgePage.id == KnowledgeStatement.page_id)
        .where(
            KnowledgePage.edition == "live",
            KnowledgeStatement.status == "unconfirmed",
            KnowledgeStatement.lost_on.is_(None),
            pages.readable(),
        )
    )

    async def count(stmt: Any) -> int:
        return int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)

    counts = {
        "句待确认": await count(waiting),
        "条反馈没处理": await count(
            select(KnowledgeFeedback.id).where(KnowledgeFeedback.status == "open")
        ),
        "页带敏感词、等你看": await count(
            select(KnowledgePage.id).where(
                KnowledgePage.edition == "live",
                KnowledgePage.visibility == "held",
                KnowledgePage.merged_into.is_(None),
            )
        ),
    }
    if not any(counts.values()):
        return None
    lines = ["【知识库】等你处理的：" + "、".join(f"{n} {what}" for what, n in counts.items() if n)]
    rows = await session.execute(
        waiting.where(KnowledgeStatement.disputes.is_not(None))
        .order_by(KnowledgeStatement.id.desc())
        .limit(TODO_LISTED)
    )
    lines += [f"- 和现有说法不同：{pages.plain(row.text)[:60]}" for row in rows.scalars()]
    lines.append("在管理台「知识库」的「待处理」里点确认或撤下，不处理也不影响使用。")
    return "\n".join(lines)


async def _stalled(session: AsyncSession, bot: Bot, now: datetime) -> bool:
    """有过运行，但已经好几天没有一次成功。"""
    first, last_good = (
        await session.execute(
            select(
                func.min(KnowledgeRun.started_at),
                func.max(KnowledgeRun.started_at).filter(
                    KnowledgeRun.status.in_(("ok", "needs_review"))
                ),
            ).where(KnowledgeRun.bot_id == bot.id, KnowledgeRun.mode != "purge")
        )
    ).one()
    since = last_good or first
    return since is not None and now - since >= STALLED_AFTER


async def review(
    factory: async_sessionmaker[AsyncSession],
    store: SettingsStore,
    bot: Bot,
    report: Mapping[str, Any],
    *,
    run_id: int,
    mode: str,
    day: str,
    now: datetime,
) -> int:
    """按这次运行的结果和审阅频率决定发不发，返回发给了几个人。"""
    raw = await store.get(STATE_KEY)
    state: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}

    def since(name: str) -> datetime | None:
        try:
            return datetime.fromisoformat(state[name]) if state.get(name) else None
        except (TypeError, ValueError):
            return None

    status = report.get("status")
    key = text = None
    async with factory() as session:
        if status == "needs_review":
            key, text = f"run:{run_id}", run_text(report, day)
        elif report.get("incomplete"):
            # 失败的运行一小时重试一次：同一天只发一条，由去重键保证。
            key, text = f"incomplete:{day}", run_text(report, day)
        elif status in ("failed", "skipped"):
            last = since("stalled")
            if (last is None or now - last >= STALLED_EVERY) and await _stalled(session, bot, now):
                state["stalled"] = now.isoformat()
                key = f"stalled:{day}"
                text = (
                    f"【知识库】已经连续 {STALLED_AFTER.days} 天以上没有跑成。"
                    f"最近一次：{report.get('error') or STATUS.get(str(status), '')}\n{FOOTER}"
                )
        elif report.get("mode") == "cold_start" and report.get("more"):
            # 冷启动分几晚跑，全部跑完再发一次总的。
            pass
        elif mode == "daily":
            counted = ("compiled", "dropped", "purged", "failed_batches")
            changed = sum(int(report.get(name) or 0) for name in counted)
            if changed:
                key, text = f"run:{run_id}", run_text(report, day)
        elif mode == "weekly":
            last = since("weekly")
            if last is None or now - last >= WEEK:
                text = await _week_text(
                    session, bot, last or now - WEEK, state.get("weekly_run"), day
                )
                if text is not None:
                    state["weekly_run"] = run_id
                    state["weekly"] = now.isoformat()
                    key = f"week:{day}"
        sent = 0
        last = since("todo")
        if (
            mode != "off"
            and status in ("ok", "needs_review")
            and (last is None or now - last >= WEEK)
            and (waiting := await todo_text(session)) is not None
        ):
            state["todo"] = now.isoformat()
            await send(session, bot, f"todo:{day}", waiting, await store.get(RECIPIENT_KEY))
            await session.commit()
        if key is not None and text is not None:
            sent = await send(session, bot, key, text, await store.get(RECIPIENT_KEY))
            await session.commit()
    if state != raw:
        await store.set(STATE_KEY, state)
    return sent
