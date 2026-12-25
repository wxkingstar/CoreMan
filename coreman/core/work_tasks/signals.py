"""任务平台自己记的账（`work_task_signals`）：每叫起一轮记一条，看得见从事情发生到有人接手隔了多久。

只记录，不据此决定任何事。写在保存点里，写不进去只记日志：记账不能让该叫的没叫成。判断模型的每一次
见 judging，没人管的见 nobody，怎么看见 signal_report。

记的是经 `execute.start` 排出的一轮。有人在群里 @ 它、撤回后重做、点卡续接、断了按原样重来、
直接派给员工的事暂停后继续的那几种不经过那里，没有记录。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.liveness import parse_time
from coreman.core.db.models import (
    GithubWebhookEvent,
    Task,
    WorkTask,
    WorkTaskEvent,
    WorkTaskSignal,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.work_tasks import results, waits
from coreman.core.work_tasks.service import APPROVAL, clip, now

log = get_logger(__name__)

SNAPSHOT_MAX = 4096
NOTE_MAX = 200
# 叫起来的原因 → 记成哪种来源。没列的都是人：他在对话里、任务页上、卡片上动了手。
_SOURCES = {
    "github": "github",
    "ci": "ci",
    "resume": "child",
    # 问的合并在等复测，要它派人（见 retest）。
    "retest": "child",
    "quota": "quota",
    "retry": "node",
    "runtime": "node",
    APPROVAL: "approval",
    "expired": "deadline",
    "patrol": "patrol",
    "cron": "cron",
    # 别的 AI 员工派的、转交的、接着上一批的，和交付时安排给别人的（见 aftercare）。
    "subtask": "lead",
    "handoff": "lead",
    "batch": "lead",
    "lead_note": "lead",
    "aftercare": "lead",
}
# 平台自己接着做，不是有新的事要它处理。
_PLATFORM = ("quota", "retry", "runtime", APPROVAL)


def source_of(trigger: str, triggered_by: dict[str, Any], note: str = "") -> str:
    from coreman.core.work_tasks import patrol  # 它经 execute 引用本模块

    if trigger in ("resume", "patrol") and triggered_by.get("github"):
        return "event"  # 用 wait_for 等的别的事（见 awaits）
    if trigger == "patrol":
        if triggered_by.get("resumed_by"):
            return "person"
        if triggered_by.get("bot_id"):
            return "lead"  # 牵头的调度员叫停了的子任务接着做
        if note.startswith((patrol.OVERDUE_HEAD, patrol.WAKE_HEAD)):
            return "deadline"
    if trigger == "child_comment" and triggered_by.get("child"):
        return "child"  # 不是谁说了话，是子任务的卡没送到（见 reach）
    return _SOURCES.get(trigger, "person")


@asynccontextmanager
async def _aside(session: AsyncSession, kind: str) -> AsyncIterator[None]:
    """里面出什么错都只记日志，外面的事务照常往下走。"""
    # 调用方还没写进库的改动先写：它自己的错照原样抛给它，不当成记账出错。
    await session.flush()
    try:
        async with session.begin_nested():
            yield
    except Exception as exc:  # noqa: BLE001 记账不能影响正事
        log.warning("work_task_signal_failed", kind=kind, **failure_fields(exc))


async def save(session: AsyncSession, **values: Any) -> None:
    """写一条；写不进去只记日志。"""
    async with _aside(session, str(values.get("kind"))):
        await session.execute(insert(WorkTaskSignal).values(**values))


async def woke(
    session: AsyncSession,
    row: WorkTask,
    turn: Task | None,
    *,
    trigger: str,
    triggered_by: dict[str, Any],
    note: str,
    happened_at: datetime | None = None,
) -> None:
    """叫起了一轮（新排的，或并进了排着的那一轮）。`happened_at`：事情发生的时刻，不知道就是现在。"""
    if turn is None:
        return
    async with _aside(session, "wake"):
        at = now()
        await session.execute(
            insert(WorkTaskSignal).values(
                work_task_id=row.id,
                kind="wake",
                source=source_of(trigger, triggered_by, note),
                occurred_at=min(happened_at or at, at),
                handled_at=at,
                chat_task_id=turn.id,
                route="platform" if trigger in _PLATFORM else "direct",
                note=trigger,
            )
        )


# ---- 事情是什么时候发生的 ----------------------------------------------------------------------


async def _ended(session: AsyncSession, codes: list[str]) -> dict[str, datetime]:
    """这几件子任务各是什么时候有结果的。"""
    rows = await session.execute(
        select(WorkTask.code, func.max(WorkTaskEvent.created_at))
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(WorkTask.code.in_(codes), WorkTaskEvent.kind.not_in(results._CHATTER))
        .group_by(WorkTask.code)
    )
    return {code: at for code, at in rows}


async def due_back(
    session: AsyncSession, parent: WorkTask, children: list[WorkTask]
) -> datetime | None:
    """这几件一起交回上级，是什么时候就该交的：有一件有结果就该交，取最早的一件；要等齐的（没写明
    `wake_on=any`）几件都做完才该交，取最晚的一件，里面有没做成的从那一件算（见 flow._ready）。

    要在改动上级在等的之前调用。算不出来返回空，不影响交回。
    """
    async with _aside(session, "wake"):
        waiting = waits.current(parent)
        together = (waiting.get("codes") or []) if waiting.get("wake_on") != "any" else []
        ended = await _ended(session, [str(child.code) for child in children])
        at_once = [
            ended[child.code]
            for child in children
            if child.code in ended and (child.code not in together or child.status != "done")
        ]
        return min(at_once) if at_once else max(ended.values(), default=None)
    return None


async def ci_done(session: AsyncSession, waits_: Iterable[dict[str, Any]]) -> datetime | None:
    """这几个 PR 的检查里，最后收到的那条「跑完了」是什么时候。靠查接口知道的返回空。"""
    found: list[datetime] = []
    for ci in waits_:
        at = await session.scalar(
            select(func.max(GithubWebhookEvent.received_at)).where(
                GithubWebhookEvent.repo == str(ci.get("repo") or ""),
                GithubWebhookEvent.head_sha == str(ci.get("head_sha") or ""),
                GithubWebhookEvent.event.in_(("check_suite", "workflow_run")),
            )
        )
        if at is not None:
            found.append(at)
    return max(found, default=None)


def told_since(items: Iterable[dict[str, Any]]) -> datetime | None:
    """攒着要告诉它的几句（GitHub 的动静，带 `at`）里，值得为它叫醒的最早一句是什么时候的。"""
    found = [parse_time(item.get("at")) for item in items if not item.get("quiet")]
    return min((at for at in found if at is not None), default=None)


def promised(waiting: dict[str, Any]) -> datetime | None:
    """平台说好到点接着做的（额度恢复、重试、复查审批）：说好的那个时刻。"""
    if waiting.get("kind") == APPROVAL:
        return parse_time((waiting.get(APPROVAL) or {}).get("next_at"))
    return parse_time(waiting.get("resume_at"))


def on_clock(row: WorkTask, note: str) -> datetime | None:
    """巡检因为到了时间才叫的：截止时间，或它自己定的叫醒时间。"""
    from coreman.core.work_tasks import patrol  # 它经 execute 引用本模块

    if note.startswith(patrol.OVERDUE_HEAD):
        return row.due_at
    if note.startswith(patrol.WAKE_HEAD):
        return parse_time(waits.current(row).get("wake_at"))
    return None


# ---- 输入快照 --------------------------------------------------------------------------------


def _cut(value: Any, width: int, items: int) -> Any:
    if isinstance(value, str):
        return clip(value, width)
    if isinstance(value, dict):
        return {k: _cut(v, width, items) for k, v in value.items()}
    if isinstance(value, list):
        return [_cut(v, width, items) for v in value[:items]]
    return value


def snapshot(state: dict[str, Any]) -> dict[str, Any]:
    """判断时看到的那份输入，留着复核：长的字句截短，放不下就一起再短些，最多 4KB。"""
    for width, items in ((160, 30), (80, 20), (40, 12), (20, 6)):
        out: dict[str, Any] = _cut(state, width, items)
        if len(json.dumps(out, ensure_ascii=False, default=str).encode()) <= SNAPSHOT_MAX:
            return out
    return {"too_long": True}
