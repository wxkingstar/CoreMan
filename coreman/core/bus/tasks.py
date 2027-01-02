"""tasks 表读写。"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    RowMapping,
    and_,
    any_,
    func,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.assistants.kinds import ORIGIN_KINDS
from coreman.core.bus.notify import notify
from coreman.core.db.models import Bot, Task
from coreman.core.logging import get_logger
from coreman.core.observability.metrics import TASK_DURATION, after_commit

log = get_logger(__name__)
# 等运行时额度（或等换实例的作业）而放回队列的任务，载荷里带这个键，值是开始等的时间。
QUOTA_WAIT_KEY = "quota_wait_since"
# 任务会话里插进来的一轮断了、过一会儿照原样重来（见 `work_tasks.wakeups.redo`）：没到时间之前
# 不占着会话，后面的照常先做。等额度的可能要等几天，不能让整件事跟着停。
REDO_KEY = "work_redo"
# reaper 把处理进程没了的任务收走时记的错误码。
LOST_ERROR_CODE = "worker_lost"
# 换运行时期间照常认领的任务（「停止」命令和卡片上的停止），入队时标上。
DURING_SWITCH = "during_switch"

# 能不能认领的两个条件：认领语句与积压告警（`long_waiting`）共用，改一处两边一起变。
# 工作目录未就绪的员工不认领任务；切换作业例外，它本身就是让员工离开未就绪状态的途径（初始化失败、
# 未分配运行时），被别的迁移占着时它自己会拒绝。
# 「停止」也例外：只改库里的状态，员工换运行时期间照常处理（不然等着他停的那一轮停不下来）。
_WORKSPACE_READY = f"""(workspace_bot.workspace_state='ready' OR candidate.kind='relay_switch'
                 OR (workspace_bot.workspace_state='migrating'
                     AND candidate.payload->>'{DURING_SWITCH}'='true'))"""
# 要按顺序处理的消息：同一对话里有任务在跑，或有更早的在排队，就还轮不到它。
_SESSION_FREE = """(candidate.kind='command'
                 OR candidate.payload->>'serialize_session' IS DISTINCT FROM 'true'
                 OR NOT EXISTS (
                     SELECT 1 FROM tasks prior WHERE prior.bot_id=candidate.bot_id
                     AND prior.session_key=candidate.session_key AND prior.id<>candidate.id
                     AND (prior.status IN ('claimed','running') OR
                          (prior.status='queued' AND prior.id<candidate.id
                           AND prior.cancel_requested_at IS NULL
                           AND prior.payload->>'stale_hold' IS DISTINCT FROM 'true'
                           AND NOT (prior.run_after>now()
                                    AND prior.payload->>'work_redo' IS NOT DISTINCT FROM 'true')))
                 ))"""
# 认领语句只 RETURNING id，随后按主键取回 ORM 行。
_CLAIM_SQL = text(
    f"""
UPDATE tasks SET status='claimed', claimed_by=:instance, claimed_at=now(), heartbeat_at=now(),
                 attempts=attempts+1
WHERE id = (SELECT candidate.id FROM tasks candidate
            JOIN bots workspace_bot ON workspace_bot.id=candidate.bot_id
            WHERE {_WORKSPACE_READY}
            AND candidate.status='queued'
            AND candidate.lane=:lane AND candidate.run_after<=now()
            AND {_SESSION_FREE}
            ORDER BY candidate.priority DESC, candidate.id LIMIT 1
            FOR UPDATE OF candidate SKIP LOCKED FOR SHARE OF workspace_bot SKIP LOCKED)
RETURNING id
"""
)
# 等得最久的若干条各在等什么。同一对话里在跑的任务可能不止一条，每条各占一行。
# 任务放回队列再跑时流里还留着上一次的动作时间，所以开跑时间一并取回，由调用方取较晚的。
_LONG_WAITING_SQL = text(
    f"""
SELECT candidate.id, candidate.bot_id, workspace_bot.name AS bot_name, candidate.session_key,
       {_WORKSPACE_READY} AS workspace_ready, {_SESSION_FREE} AS session_free,
       holder.id AS holder_id, coalesce(holder.started_at, holder.claimed_at) AS holder_started,
       stream.activity->>'at' AS holder_activity
FROM (SELECT * FROM tasks WHERE status='queued' AND run_after < :before
      ORDER BY run_after, id LIMIT :limit) candidate
JOIN bots workspace_bot ON workspace_bot.id=candidate.bot_id
LEFT JOIN tasks holder ON holder.bot_id=candidate.bot_id
     AND holder.session_key=candidate.session_key AND holder.status IN ('claimed','running')
LEFT JOIN task_streams stream ON stream.task_id=holder.id
ORDER BY candidate.id, holder.id
"""
)
ACTIVE = ("claimed", "running")
OPEN = ("queued", "claimed", "running")


class Heartbeat(StrEnum):
    """`heartbeat` 的四态（全库统一用它判「我还该不该继续跑」）。

    Attributes:
        OK: 行仍在 ACTIVE，没人要求取消
        CANCELLED: 行仍在 ACTIVE，但被请求取消（用户 stop / 被替代 / 管理台）
        LOST: 行被 reaper 按失联收走（`failed` / `worker_lost`）或根本不存在；
            持有者必须就地停手，不能再改这一行
        ENDED: 行已不在 ACTIVE，但不是按失联收走的——持有者自己写了终态或把任务放回了
            队列，协程还在收尾；没有人替它收尾，不用停手
    """

    OK = "ok"
    CANCELLED = "cancelled"
    LOST = "lost"
    ENDED = "ended"


@dataclass
class NewTask:
    bot_id: uuid.UUID
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    lane: str = "normal"
    priority: int = 0
    session_key: str | None = None
    user_id: uuid.UUID | None = None
    inbound_event_id: int | None = None
    run_after: datetime | None = None
    dedupe_key: str | None = None


# 个人助理里平台自己发起的轮次不带入站事件也能拿到所有者的个人工具，凭的是「只有
# `platform_turns.enqueue` 能创建」。那个入口把它建的任务放在这里，`enqueue` 只认这一个对象；
# 模块私有，别处不得使用（tests/unit/test_assistant_platform_turn_ledger.py 守着）。
_ADMITTED: ContextVar[NewTask | None] = ContextVar("admitted_platform_turn", default=None)


async def enqueue(session: AsyncSession, new: NewTask) -> Task | None:
    """入队；带 dedupe_key 且已存在同键任务时返回 None（幂等），不发通知。

    Raises:
        RuntimeError: 没有入站事件的平台来源类型（`kinds.ORIGIN_KINDS`）不是经
            `platform_turns.enqueue` 进来的
    """
    if new.kind in ORIGIN_KINDS and new.inbound_event_id is None and _ADMITTED.get() is not new:
        raise RuntimeError(f"{new.kind} without an inbound event: use platform_turns.enqueue")
    values: dict[str, Any] = {
        "bot_id": new.bot_id,
        "kind": new.kind,
        "lane": new.lane,
        "priority": new.priority,
        "session_key": new.session_key,
        "user_id": new.user_id,
        "inbound_event_id": new.inbound_event_id,
        "payload": new.payload,
        "dedupe_key": new.dedupe_key,
    }
    if new.run_after is not None:
        values["run_after"] = new.run_after
    values = await sealed.seal_values(session, Task, new.bot_id, values)
    stmt = insert(Task).values(**values)
    if new.dedupe_key is not None:
        stmt = stmt.on_conflict_do_nothing(index_elements=[Task.dedupe_key])
    row = (await session.execute(stmt.returning(Task.id))).first()
    if row is None:
        return None
    await notify(session, "tasks_queued", {"lane": new.lane, "bot_id": str(new.bot_id)})
    return await get(session, int(row[0]))


async def claim(session: AsyncSession, *, lane: str, instance_id: str) -> Task | None:
    # 所有机器人共用这条队列：一条解不开的任务抛错会回滚认领，下一轮又领到它，整条车道就停了。
    sealed.tolerate_undecryptable(session)
    row = (await session.execute(_CLAIM_SQL, {"instance": instance_id, "lane": lane})).first()
    if row is None:
        return None
    task = await get(session, int(row[0]))
    if task is not None and sealed.is_undecryptable(task):
        # 解不开（主密钥配错、密文被改）：落终态不再被认领。不写报错文字——写它要用同一把
        # 密钥封存，主密钥配错时同样写不进去。
        await finish(
            session,
            task.id,
            status="failed",
            error_code=sealed.UNDECRYPTABLE_CODE,
            bot_id=task.bot_id,
        )
        return None
    if task is not None and sealed.is_locked(task):
        # 个人助理的数据密钥已销毁：内容读不出来，不交给处理器。
        await finish(
            session,
            task.id,
            status="failed",
            error_code=sealed.LOCKED_CODE,
            error_message="所有者的数据密钥已销毁，任务内容不可读",
            bot_id=task.bot_id,
        )
        return None
    return task


async def long_waiting(
    session: AsyncSession, *, before: datetime, limit: int = 200
) -> Sequence[RowMapping]:
    """`before` 之前就该跑、现在还在排队的任务，各在等什么（见 `_LONG_WAITING_SQL`）。"""
    rows = await session.execute(_LONG_WAITING_SQL, {"before": before, "limit": limit})
    return rows.mappings().all()


async def get(session: AsyncSession, task_id: int) -> Task | None:
    return await session.get(Task, task_id, populate_existing=True)


async def start(session: AsyncSession, task_id: int) -> None:
    await session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(status="running", started_at=func.now(), heartbeat_at=func.now())
    )


async def heartbeat(session: AsyncSession, task_id: int) -> tuple[Heartbeat, str | None]:
    """写 heartbeat_at；返回 (四态, 取消原因)。

    「行已不在 ACTIVE」必须与「没人要求取消」分开：被 reaper 按失联收走的（LOST）继续跑下去
    就会出现两条终态、两条 chat_log；持有者自己结掉的（ENDED）只是协程还没退出。
    """
    row = (
        await session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status.in_(ACTIVE))
            .values(heartbeat_at=func.now())
            .returning(Task.cancel_requested_at, Task.cancel_reason)
        )
    ).first()
    if row is None:
        return (await _inactive(session, [task_id])).get(task_id, Heartbeat.ENDED), None
    return (Heartbeat.CANCELLED if row[0] is not None else Heartbeat.OK), row[1]


async def _inactive(session: AsyncSession, task_ids: Sequence[int]) -> dict[int, Heartbeat]:
    """没写上心跳的行各是哪一种；此刻仍在 ACTIVE 的（被别的事务锁着）不在返回里。"""
    rows = await session.execute(
        select(Task.id, Task.status, Task.error_code).where(
            Task.id == any_(literal(list(task_ids), ARRAY(BigInteger)))
        )
    )
    found = {row[0]: (row[1], row[2]) for row in rows}
    out: dict[int, Heartbeat] = {}
    for task_id in task_ids:
        if task_id not in found:
            out[task_id] = Heartbeat.LOST
            continue
        status, error_code = found[task_id]
        if status in ACTIVE:
            continue
        reaped = status == "failed" and error_code == LOST_ERROR_CODE
        out[task_id] = Heartbeat.LOST if reaped else Heartbeat.ENDED
    return out


async def heartbeat_many(
    session: AsyncSession, task_ids: Sequence[int]
) -> dict[int, tuple[Heartbeat, str | None]]:
    """一条语句给一批任务写 heartbeat_at；返回 {任务号: (四态, 取消原因)}，含义同 `heartbeat`。

    不等行锁：此刻被别的事务锁着的行跳过，不在返回里（这一轮没写它，也不下结论，下一轮再来）。
    一条语句更新多行时，等其中一行的锁会攥着前面已经写过的行不放，把别的任务对自己任务行的
    写入堵住，还可能和先后锁两行任务的事务死锁。FOR NO KEY UPDATE 与心跳本身要的锁同级，
    开轮事务的 FOR KEY SHARE、子表插入的外键检查都不算锁着。

    没写上的行另查一次分开：仍在 ACTIVE 的是被锁着，其余按 LOST 或 ENDED。
    """
    wanted = literal(list(task_ids), ARRAY(BigInteger))
    free = (
        select(Task.id)
        .where(Task.id == any_(wanted), Task.status.in_(ACTIVE))
        .with_for_update(key_share=True, skip_locked=True)
    )
    rows = await session.execute(
        update(Task)
        .where(Task.id.in_(free))
        .values(heartbeat_at=func.now())
        .returning(Task.id, Task.cancel_requested_at, Task.cancel_reason),
        execution_options={"synchronize_session": False},
    )
    out: dict[int, tuple[Heartbeat, str | None]] = {
        row[0]: ((Heartbeat.CANCELLED if row[1] is not None else Heartbeat.OK), row[2])
        for row in rows
    }
    missed = [task_id for task_id in task_ids if task_id not in out]
    if missed:
        states = await _inactive(session, missed)
        out.update({task_id: (state, None) for task_id, state in states.items()})
    return out


async def finish(
    session: AsyncSession,
    task_id: int,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    only_active: bool = False,
    only_lost: bool = False,
    bot_id: uuid.UUID | None = None,
) -> bool:
    """写终态；返回是否真的写进去了。

    `only_active=True` 时加 `status IN ACTIVE` 守卫：被 reaper 收割过的行不得再被原持有者
    改回 succeeded（守卫与 UPDATE 同一条语句，不存在读后写的窗口）。
    `only_lost=True` 时只改被 reaper 当成进程没了收走的行（`failed` / `worker_lost`）：给事后发现
    其实做完了的作业把终态改成实际结果用，别的终态（取消、失败）一律不动。

    Args:
        bot_id: 任务所属的机器人，封存 `result` 与 `error_message` 时用；没传且有这两样要写时
            按主键查一次
    """
    # 截断按明文长度做，在加密之前。
    message = error_message[:5000] if error_message else None
    content: dict[str, Any] = {}
    if result is not None:
        content["result"] = result
    if message is not None:
        content["error_message"] = message
    if content:
        if bot_id is None:
            bot_id = await session.scalar(select(Task.bot_id).where(Task.id == task_id))
        stored = await sealed.seal_values(session, Task, bot_id, content)
        result, message = stored.get("result"), stored.get("error_message")
    else:
        stored = content
    stmt = update(Task).where(Task.id == task_id)
    if only_active:
        stmt = stmt.where(Task.status.in_(ACTIVE))
    if only_lost:
        stmt = stmt.where(Task.status == "failed", Task.error_code == LOST_ERROR_CODE)
    row = (
        await session.execute(
            stmt.values(
                status=status,
                finished_at=func.now(),
                result=result,
                error_code=error_code,
                error_message=message,
            ).returning(Task.id, Task.kind, Task.started_at, Task.finished_at)
        )
    ).first()
    # 这条语句会把写入的值同步到会话里已加载的任务对象上：助理的换回明文，调用方不用重取。
    sealed.keep_plain(session, Task, content, stored)
    if row is not None and row[2] is not None:
        kind, elapsed = row[1], max(0, (row[3] - row[2]).total_seconds())
        after_commit(session, lambda: TASK_DURATION.labels(kind, status).observe(elapsed))
    return row is not None


def cancel_outcome(reason: str | None) -> tuple[str, str | None]:
    """取消原因拆成收尾用的 (错误码, 说明)。

    原因有两种写法：代码（`user_stop`、`superseded` 等）和写给人看的一句话（谁在哪里叫停的）。
    一句话不能当错误码用，归到 `cancelled`，句子放进说明。
    """
    if not reason:
        return "cancelled", None
    if re.fullmatch(r"[a-z0-9_]+", reason):
        return reason, None
    return "cancelled", reason


async def request_cancel(session: AsyncSession, task_id: int, reason: str) -> bool:
    """仅对未结束且尚未被请求取消的任务生效；成功时同事务 notify task_cancel。"""
    row = (
        await session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status.in_(OPEN), Task.cancel_requested_at.is_(None))
            .values(
                cancel_requested_at=func.now(),
                # 取消原因不加密（心跳、运维接口、收尾都直接读）：个人助理的行只留代码。
                cancel_reason=sealed.code_for_assistants(Task.bot_id, reason, "cancelled"),
            )
            .returning(Task.id)
        )
    ).first()
    if row is None:
        return False
    await notify(session, "task_cancel", {"task_id": task_id})
    return True


async def active_for_session(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str
) -> list[Task]:
    stmt = (
        select(Task)
        .where(Task.bot_id == bot_id, Task.session_key == session_key, Task.status.in_(ACTIVE))
        .order_by(Task.id)
    )
    rows = list(
        (await session.execute(stmt, execution_options={"populate_existing": True})).scalars()
    )
    await sealed.open_rows(session, rows)
    return rows


async def active_session_keys(session: AsyncSession, bot_id: uuid.UUID) -> set[str]:
    """这位员工此刻有任务在手上（已认领或执行中）的会话键。只取会话键，不碰任务内容。"""
    rows = await session.scalars(
        select(Task.session_key)
        .where(Task.bot_id == bot_id, Task.status.in_(ACTIVE), Task.session_key.is_not(None))
        .distinct()
    )
    return {key for key in rows if key is not None}


async def open_for_session(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, kind: str
) -> list[Task]:
    """会话里某类尚未结束（排队、已认领或运行中）的任务。"""
    stmt = (
        select(Task)
        .where(
            Task.bot_id == bot_id,
            Task.session_key == session_key,
            Task.kind == kind,
            Task.status.in_(OPEN),
        )
        .order_by(Task.id)
    )
    rows = list(
        (await session.execute(stmt, execution_options={"populate_existing": True})).scalars()
    )
    await sealed.open_rows(session, rows)
    return rows


async def release_hold(session: AsyncSession, task: Task) -> None:
    """等确认的排队消息放行：立刻可认领，不再问第二次。调用方持有行锁。"""
    payload = {k: v for k, v in task.payload.items() if k != "stale_hold"}
    task.payload = {**payload, "stale_confirmed": True}
    task.run_after = func.now()
    await session.flush()
    await notify(session, "tasks_queued", {"lane": task.lane, "bot_id": str(task.bot_id)})


async def defer(session: AsyncSession, task_id: int, *, seconds: float) -> bool:
    """把已认领、未被请求取消的任务放回队列，`seconds` 秒后才能再被认领；返回是否命中。

    不算失败、不写终态：下一次认领照常 attempts+1，调用方据此给重排次数封顶。
    已被请求取消的不放回——那是用户 stop 或被更新的消息替代，应当按取消收尾。
    """
    row = (
        await session.execute(
            update(Task)
            .where(
                Task.id == task_id,
                Task.status.in_(ACTIVE),
                Task.cancel_requested_at.is_(None),
            )
            .values(
                status="queued",
                claimed_by=None,
                claimed_at=None,
                started_at=None,
                heartbeat_at=None,
                run_after=func.now() + timedelta(seconds=max(seconds, 0.0)),
            )
            .returning(Task.lane, Task.bot_id)
        )
    ).first()
    if row is None:
        return False
    await notify(session, "tasks_queued", {"lane": row[0], "bot_id": str(row[1])})
    return True


async def lock(session: AsyncSession, task_id: int) -> None:
    """锁住这一行直到事务结束。先锁任务会话的一轮、再锁它的工作任务，见 `work_tasks.recover`。"""
    await session.execute(select(Task.id).where(Task.id == task_id).with_for_update(key_share=True))


def not_postponed() -> ColumnElement[bool]:
    """不是排在以后才重来的一轮（见 `REDO_KEY`）；和 `_SESSION_FREE` 里那一条同一个意思。"""
    return or_(Task.payload[REDO_KEY].astext.is_distinct_from("true"), Task.run_after <= func.now())


def postponed(task: Task) -> bool:
    return bool((task.payload or {}).get(REDO_KEY)) and task.run_after > datetime.now(UTC)


async def release_redo(session: AsyncSession, bot_id: uuid.UUID, session_key: str) -> None:
    """同一会话里别的一轮做成了，说明断掉的原因已经过去：排在以后重来的提前到现在。

    正被别的事务锁着的（有人在点暂停）跳过，到时间照样重来。
    """
    due = (
        select(Task.id)
        .where(
            Task.bot_id == bot_id,
            Task.session_key == session_key,
            Task.status == "queued",
            ~not_postponed(),
        )
        .with_for_update(skip_locked=True, key_share=True)
    )
    await session.execute(
        update(Task)
        .where(Task.id.in_(due))
        .values(run_after=func.now())
        .execution_options(synchronize_session=False)
    )


async def wake_quota_waiters(
    session: AsyncSession, *, bot_id: uuid.UUID | None = None, relay_id: uuid.UUID | None = None
) -> int:
    """员工换了账号（整机换席位、换运行时）之后，把它等额度而放回队列的任务提前到现在；返回
    提前了几条。`bot_id` 是这一位员工的，`relay_id` 是绑在这个实例上的所有员工的，二选一。

    只动还没到时间的排队任务。再认领时照常先看额度：还是没有就接着等，不会再告诉使用者一次。
    个人助理的任务载荷是封存的，这个键不在明文里，筛不到——它们照旧等到原定时间。
    在保存点里做，出错只记日志、返回 0：没提前只是多等一会儿，不能让调用方已经做完的切换回滚。
    提交由调用方做。
    """
    owner = (
        Task.bot_id == bot_id
        if bot_id is not None
        else Task.bot_id.in_(select(Bot.id).where(Bot.relay_server_id == relay_id))
    )
    try:
        async with session.begin_nested():
            rows = (
                await session.execute(
                    update(Task)
                    .where(
                        owner,
                        Task.status == "queued",
                        Task.run_after > func.now(),
                        Task.payload.has_key(QUOTA_WAIT_KEY),
                    )
                    .values(run_after=func.now())
                    .returning(Task.lane, Task.bot_id)
                    .execution_options(synchronize_session=False)
                )
            ).all()
            for lane, owner_id in {(row[0], row[1]) for row in rows}:
                await notify(session, "tasks_queued", {"lane": lane, "bot_id": str(owner_id)})
    except Exception:  # noqa: BLE001 见上：没提前也只是多等一会儿
        log.warning("quota_waiters_not_woken", exc_info=True)
        return 0
    return len(rows)


async def has_newer(
    session: AsyncSession,
    bot_id: uuid.UUID,
    session_key: str,
    *,
    task_id: int,
    kind: str,
) -> bool:
    """同会话里是否已有比 `task_id` 更晚入队、会替代它的同类任务（不论状态）。

    排队等前面做完的任务（载荷 `serialize_session`：群里别人交代的事、API 发起的轮次）
    不算：它们本来就排在后面，不能因为前一条被放回队列就把它挤掉。
    """
    stmt = (
        select(Task.id)
        .where(
            Task.bot_id == bot_id,
            Task.session_key == session_key,
            Task.kind == kind,
            Task.id > task_id,
        )
        .limit(1)
    )
    stmt = stmt.where(Task.payload["serialize_session"].astext.is_distinct_from("true"))
    return (await session.scalar(stmt)) is not None


async def in_the_way(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, *, task_id: int
) -> bool:
    """同会话里有没有该让的任务：别的任务在跑，或有不等 `task_id` 就会开跑的 chat 消息在排队。

    排在 `task_id` 后面等它做完的消息（载荷 `serialize_session`、编号更大）不算：认领语句
    不会放它先跑，让给它就成了两边互等。等确认的消息（`stale_hold`）同样不算。
    """
    waiting = and_(
        Task.status == "queued",
        Task.kind == "chat",
        Task.cancel_requested_at.is_(None),
        Task.payload["stale_hold"].astext.is_distinct_from("true"),
        or_(
            Task.payload["serialize_session"].astext.is_distinct_from("true"),
            Task.id < task_id,
        ),
    )
    stmt = (
        select(Task.id)
        .where(
            Task.bot_id == bot_id,
            Task.session_key == session_key,
            Task.id != task_id,
            or_(Task.status.in_(ACTIVE), waiting),
        )
        .limit(1)
    )
    return (await session.scalar(stmt)) is not None


async def supersede(
    session: AsyncSession, bot_id: uuid.UUID, session_key: str, *, except_task_id: int
) -> list[int]:
    """同 (bot, session_key) 串行：把其它活动任务标记为 superseded，返回被标记的 task_id。"""
    ids = [t.id for t in await active_for_session(session, bot_id, session_key)]
    out: list[int] = []
    for tid in ids:
        if tid == except_task_id:
            continue
        if await request_cancel(session, tid, "superseded"):
            out.append(tid)
    return out


async def queue_depth(session: AsyncSession) -> dict[str, int]:
    stmt = select(Task.lane, func.count()).where(Task.status == "queued").group_by(Task.lane)
    rows = (await session.execute(stmt)).all()
    depth = {"normal": 0, "fast": 0}
    depth.update({str(lane): int(n) for lane, n in rows})
    return depth


async def list_active(session: AsyncSession, *, limit: int = 200) -> list[Task]:
    stmt = select(Task).where(Task.status.in_(ACTIVE)).order_by(Task.id).limit(limit)
    return list(
        (await session.execute(stmt, execution_options={"populate_existing": True})).scalars()
    )
