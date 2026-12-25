"""任务会话里的一轮断了怎么收：不管断在哪一步，任务都不能停在「进行中」「排队」没人管。

断的地方：工作进程没了（看护收走）、处理器出错或数据库出错、会话一直占着、开轮前被停掉、附件
没取到。这几处都不走一轮正常的收尾（`work.settle_turn`），由它们调 `lost`；正常收尾里失败的
一轮调 `spare`。能重来的过一分钟带着原来的说明重来（见 `wakeups.park_failed`），重来的次数
用完了停下等人。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.chat.background_runs import OWNER_KINDS
from coreman.core.chat.rate_limit import RATE_LIMITED_CODE
from coreman.core.db.models import Task, WorkTask, WorkTaskEvent, WorkTaskRun
from coreman.core.systems_catalog import work_writes
from coreman.core.work_tasks import (
    execute,
    flow,
    progress,
    results,
    service,
    turns,
    waits,
    wakeups,
)
from coreman.core.work_tasks.feishu_access import WAITING_KIND
from coreman.core.work_tasks.service import add_event

PREFIX = "work:"
OUTCOME_MAX = 120


async def lost(
    session: AsyncSession,
    turn: Task,
    *,
    error_code: str | None,
    reason: str,
    now: datetime,
    base_url: str,
) -> None:
    """这一轮没走收尾就结束了：收掉运行记录，能重来的安排重来，不能的停下等人。

    调用方已经把总线上那一行写成终态、还锁着它，在同一个事务里调；不是任务会话的一轮什么都
    不做，重复调也只认第一次。`reason`：停下等人时写给人看的一句。
    """
    if turn.kind not in OWNER_KINDS:
        return
    key = turn.session_key or ""
    if not key.startswith(PREFIX):
        # 答完选择卡续接的一轮挂在群的会话上，开轮时才认出是哪件任务。
        key = (
            await session.scalar(
                select(WorkTaskRun.session_key).where(WorkTaskRun.chat_task_id == turn.id)
            )
            or ""
        )
    if not key.startswith(PREFIX):
        return
    row = await session.scalar(
        select(WorkTask)
        .where(WorkTask.code == key.removeprefix(PREFIX))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    run = await session.scalar(
        select(WorkTaskRun).where(WorkTaskRun.chat_task_id == turn.id).with_for_update()
    )
    if row is None or (run is not None and run.ended_at is not None):
        return
    if run is None and not turns.from_platform(turn):
        # 有人在群里直接 @ 它、还没开始就断了：任务没动过，照旧由平台请他重发。
        return
    closed = row.status in ("shadow", "done", "cancelled") or row.assignee_bot_id != turn.bot_id
    paused = progress.is_paused(row)
    stopped = turn.cancel_requested_at is not None
    dropped = closed or paused or stopped
    fresh = run is None
    if run is None and not dropped:
        # 没开始就断了：也记一笔，重来时要看上一轮是以谁的身份、出不出声。
        payload = turn.payload or {}
        run = WorkTaskRun(
            work_task_id=row.id,
            bot_id=turn.bot_id,
            principal_user_id=row.principal_user_id or row.requester_user_id,
            chat_task_id=turn.id,
            session_key=key,
            trigger=str(
                payload.get("work_trigger")
                or ("dispatch" if "work_task_id" in payload else "followup")
            ),
            triggered_by=dict(payload.get("work_triggered_by") or {}),
        )
        session.add(run)
    if run is not None:
        run.status = "cancelled" if dropped else "failed"
        run.outcome, run.ended_at = reason[:OUTCOME_MAX], now
    await work_writes.never_started(session, row, turn, now)
    await session.flush()
    if closed:
        return
    if paused:
        await turns.keep(session, row, turn)
        return
    if stopped:
        results.put_back(row, turn)
    if not stopped and await spare(
        session, row, turn, error_code=error_code, body="", now=now, ran=run, base_url=base_url
    ):
        if not turns.taken(turn) or await flow.all_in(session, row):
            # 刚放回任务上的（见 `spare`）留给下一轮，不当场又开一轮。
            await flow.hand_over(session, row, base_url=base_url)
        return
    kind = (row.waiting_on or {}).get("kind") if row.status == "waiting" else None
    # 续接的一轮还没开就断了：任务停在等他点卡、存凭证，可他已经办完了，要接着重来。
    resumed = fresh and turns.continues(turn)
    answered = (
        resumed
        and kind in ("human", wakeups.RETRY)
        and error_code in (*wakeups.RETRYABLE, RATE_LIMITED_CODE)
    )
    # 测试系统里的一批写操作执行完，交回它的那一轮断了：再没有别的来叫它，不能还停在「正在执行」。
    written = resumed and kind == service.WRITING
    if row.status != "in_progress" and kind != "queue" and not answered and not written:
        # 在等别的：照旧等。
        return
    if stopped and await turns.has_open(session, row, turn):
        return
    before_ask, before_status = row.ask, row.status
    if stopped or not await wakeups.park_failed(
        session,
        row,
        bot_id=turn.bot_id,
        error_code=error_code,
        body="",
        failure=reason,
        chat_task_id=turn.id,
        now=now,
    ):
        lost, left = turns.parked(row), waits.current(row)
        if waits.card(row):
            # 卡还在人手上：接着等他，不换成一张「卡住了」。
            row.status, row.waiting_on = "waiting", left
        else:
            service.stuck(row, reason, handler=None, candidates=[])
            row.waiting_on = waits.beside(left, row.waiting_on or {})
        turns.remember(row, *lost, *([] if stopped else [turn.id]))
        add_event(
            session,
            row,
            kind="failed",
            actor_type="system",
            actor_id=None,
            human_text=reason,
            detail={"error_code": error_code},
            chat_task_id=turn.id,
        )
    await session.flush()
    await flow.settle(
        session,
        row,
        before_ask=before_ask,
        before_status=before_status,
        before_settled=False,
        actor_id=None,
        base_url=base_url,
    )
    if not stopped:
        # 它断着时存下的子任务结果，停下等人的也接得了。
        await flow.hand_over(session, row, base_url=base_url)


async def spare(
    session: AsyncSession,
    row: WorkTask,
    turn: Task,
    *,
    error_code: str | None,
    body: str,
    now: datetime,
    ran: WorkTaskRun | None,
    base_url: str,
) -> bool:
    """断掉的是插进来的一轮（任务在等子任务、等 CI、等人），或后面已经排着别的一轮：任务不动，
    只管把这一轮的说明交出去。返回 False 表示不是这种情况，由调用方决定这件任务怎么办。

    后面排着的能合就并进去，合不了的照原样再排一次；这一轮自己登记的等待（它已经安排完了）
    不重来。不是能重来的原因（被停掉、员工自己报错）也不重来，次数用完了的也是：它带着的动静、
    结果、别人的话放回任务上，下一轮再带。
    """
    kind = (row.waiting_on or {}).get("kind") if row.status == "waiting" else None
    held = service.holds(row) or kind in ("task", "ci", service.APPROVAL, WAITING_KIND)
    if not held and not (
        (row.status == "in_progress" or kind == "queue")
        and await turns.has_open(session, row, turn)
    ):
        return False
    if held and await _arranged(session, row, ran):
        return True
    if error_code not in (*wakeups.RETRYABLE, RATE_LIMITED_CODE):
        if held and results.carries(turn):
            results.put_back(row, turn, own=True)
        return held
    if await turns.merge(session, row, turn, postponed=error_code == RATE_LIMITED_CODE):
        add_event(
            session,
            row,
            kind="turn_merged",
            actor_type="system",
            actor_id=None,
            human_text="上一轮中断了，它要办的事并进后面排着的一轮",
            detail={"error_code": error_code},
            chat_task_id=turn.id,
        )
    elif not await wakeups.redo(session, row, turn, error_code=error_code, body=body, now=now):
        if results.carries(turn):
            results.put_back(row, turn, own=True)
        add_event(
            session,
            row,
            kind=wakeups.GAVE_UP,
            actor_type="system",
            actor_id=None,
            human_text="插进来的一轮连着中断，没再重来，要它做的事请再说一次",
            detail={"error_code": error_code},
            chat_task_id=turn.id,
        )
        await execute.say(
            session,
            row,
            bot_id=turn.bot_id,
            user_id=turn.user_id,
            head="有一轮没做成",
            line="连着中断了几次，没再自动重来；这件事别的安排照旧，要做的请再说一次。",
            dedupe=f"{turn.id}:gave_up",
            base_url=base_url,
        )
    if row.status == "in_progress":
        row.status = "waiting"
        row.waiting_on = waits.keep(row, {"kind": "queue", "human_text": "排队等下一轮开始"})
    return True


async def _arranged(session: AsyncSession, row: WorkTask, ran: WorkTaskRun | None) -> bool:
    """现在这个等待是这一轮自己登记的：它已经做完安排才断的。"""
    if ran is None or ran.started_at is None:
        return False
    last = await session.scalar(
        select(func.max(WorkTaskEvent.created_at)).where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.actor_type == "bot",
            WorkTaskEvent.kind == "waiting",
        )
    )
    return last is not None and last >= ran.started_at
