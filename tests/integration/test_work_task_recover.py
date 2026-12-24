"""任务会话里的一轮断在半路（工作进程没了、处理器出错、会话占着……）：任务不能停着没人管。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from coreman.core.bus import instances, tasks
from coreman.core.chat import dispatch
from coreman.core.chat.content import BuiltContent, ContentBuilder
from coreman.core.chat.dispatch import DISCUSSION
from coreman.core.db import outage
from coreman.core.db.models import (
    Bot,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import execute, flow, service, wakeups
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker import work_task_control_cards
from coreman.runtime.worker.chat import opening, work
from coreman.runtime.worker.chat.handler import ChatTaskHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_work_task_control import _click
from tests.integration.test_work_task_execution import _run
from tests.integration.test_work_task_github_hooks import _latest_turn
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _finish_runs, _use
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _node, _settle, _turn
from tests.integration.worker_helpers import build_ctx

BASE = "https://example.com"
SAID = "接口地址改成 api.example.com"
HEAD = "上一轮中断了，先核对上次做到哪，再接着做"


async def _begin(db_session, row: WorkTask, *, keep: bool = False) -> Task:
    """工作进程认领了最早排着的一轮、开了轮。`keep`：任务本来在等的不变。"""
    turn = (await _queued(db_session, row))[0]
    turn.status, turn.claimed_at, turn.heartbeat_at = "running", utcnow(), utcnow()
    if not keep:
        row.status, row.waiting_on = "in_progress", None
    db_session.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=turn.bot_id,
            chat_task_id=turn.id,
            session_key=turn.session_key,
            trigger=str(turn.payload.get("work_trigger") or "chat"),
        )
    )
    await db_session.commit()
    return turn


async def _reap(db_session, *turns: Task) -> datetime:
    """工作进程没了，看护收走手里的这几轮。"""
    now = datetime.now(UTC)
    for turn in turns:
        if turn.status == "queued":
            turn.status = "claimed"
        turn.claimed_at = turn.heartbeat_at = now - timedelta(minutes=5)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now, base_url=BASE) == len(turns)
    await db_session.commit()
    return now


async def _run_of(db_session, turn: Task) -> WorkTaskRun:
    return await db_session.scalar(
        select(WorkTaskRun)
        .where(WorkTaskRun.chat_task_id == turn.id)
        .execution_options(populate_existing=True)
    )


async def _events(db_session, row: WorkTask, kind: str) -> list[WorkTaskEvent]:
    return list(
        await db_session.scalars(
            select(WorkTaskEvent)
            .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == kind)
            .order_by(WorkTaskEvent.id)
        )
    )


async def _asked(db_session, row: WorkTask, user: User, text: str) -> Task:
    """他补了一句，任务会话里排了一轮。"""
    assert await execute.resume(db_session, row, user, text)
    await db_session.commit()
    return await _latest_turn(db_session, row)


async def _lead_waits(db_session, monkeypatch):
    """牵头的调度员派出一件子任务，正等着它的结果。"""
    lead, cipher, alice, bob, staff, turn, _, row = await _group(db_session, monkeypatch)
    node = await _node(db_session, lead)
    node.heartbeat_at = utcnow() + timedelta(days=30)
    args = {"title": "改页面", "brief": "b", "assignee": {"type": "bot", "id": str(staff[0].id)}}
    made = await _use(db_session, row, lead, turn, "create_task", args)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    await db_session.commit()
    return lead, cipher, alice, bob, row, child


# ---- 断了自动重来 ---------------------


@pytest.mark.parametrize("opened", [True, False])
async def test_a_reaped_turn_comes_back_in_a_minute_with_what_it_was_told(db_session, opened):
    bot, row, first, alice, _, _ = await _started(db_session)
    first.status = "succeeded"
    service.stuck(row, "缺地址", handler=None, candidates=[])
    turn = await _asked(db_session, row, alice, SAID)
    if opened:
        turn = await _begin(db_session, row)
    now = await _reap(db_session, turn)

    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "retry"
    assert (await _run_of(db_session, turn)).status == "failed"
    assert (await _run_of(db_session, turn)).ended_at is not None
    assert await wakeups.tick(db_session, now + timedelta(seconds=30)) == 0
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    await db_session.commit()
    (again,) = await _queued(db_session, row)
    note = again.payload["work_note"]
    assert note.startswith(HEAD) and SAID in note

    # 重来的这一轮又断了：原来的说明还在，开头不会一层套一层。
    now = await _reap(db_session, await _begin(db_session, row))
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (third,) = await _queued(db_session, row)
    assert third.payload["work_note"].count(HEAD) == 1
    assert third.payload["work_note"].count(SAID) == 1


async def test_reaping_the_same_turn_twice_schedules_one_retry(db_session):
    _, row, _, _, _, _ = await _started(db_session)
    turn = await _begin(db_session, row)
    await _reap(db_session, turn)
    # 收尸重复执行：总线上的行已是终态，直接再叫一次收尾也不会多记、多排。
    from coreman.core.work_tasks import recover

    for _ in range(2):
        await recover.lost(
            db_session, turn, error_code="worker_lost", reason="断了", now=utcnow(), base_url=""
        )
    await db_session.commit()
    assert len(await _events(db_session, row, wakeups.PARKED)) == 1
    assert await _queued(db_session, row) == []


@pytest.mark.parametrize(
    ("raised", "code"),
    [(RuntimeError("boom"), "handler_crashed"), ("deadlock", "database_deadlock")],
)
async def test_a_crashed_handler_leaves_the_task_retrying(
    db_engine, db_session, runtime_settings, raised, code
):
    import asyncpg
    from sqlalchemy.exc import DBAPIError

    _, row, _, _, _, _ = await _started(db_session)
    error = (
        DBAPIError("update", {}, asyncpg.DeadlockDetectedError("deadlock detected"))
        if raised == "deadlock"
        else raised
    )
    turn = await _begin(db_session, row)

    class Broken:
        kind = "chat"

        async def run(self, ctx) -> None:
            raise error

    worker = WorkerService(port=0, handlers={"chat": Broken()})
    await worker._run(build_ctx(db_engine, turn))
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "retry" and row.waiting_on["error_code"] == code
    assert (await _run_of(db_session, turn)).status == "failed"


async def test_a_turn_that_never_gets_the_session_leaves_the_task_retrying(db_engine, db_session):
    _, row, turn, _, _, _ = await _started(db_session)
    turn.status, turn.attempts = "running", ChatTaskHandler.SUPERSEDE_MAX_ATTEMPTS
    await db_session.commit()
    ctx = build_ctx(db_engine, turn)
    intake = SimpleNamespace(inbound=SimpleNamespace(reply_context={}))
    await ChatTaskHandler()._session_busy(ctx, intake)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "retry" and row.waiting_on["error_code"] == "session_busy"


@pytest.mark.parametrize(("code", "kind"), [("media_failed", "retry"), ("unsupported", "human")])
async def test_a_turn_whose_content_is_unusable_does_not_leave_the_task_running(
    db_engine, db_session, monkeypatch, code, kind
):
    _, row, _, _, _, _ = await _started(db_session)

    async def build(*_args, **_kwargs) -> BuiltContent:
        return BuiltContent([], "", "file", None, None, failed="附件没取到", failed_code=code)

    monkeypatch.setattr(ContentBuilder, "build", build)
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await db_session.commit()
    turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    ctx = build_ctx(db_engine, turn, relay_client_factory=lambda _r: FakeRelay("text").client())
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == kind


async def test_a_turn_stopped_before_it_opens_hands_the_task_to_a_person(db_engine, db_session):
    _, row, turn, alice, _, _ = await _started(db_session)
    turn.status = "running"
    await db_session.commit()
    await tasks.request_cancel(db_session, turn.id, "user")
    await db_session.commit()
    await ChatTaskHandler()._cancelled_before_open(build_ctx(db_engine, turn))
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)
    assert row.ask is not None


async def test_a_discussion_round_is_repeated_as_it_was(db_session):
    """讨论汇总不以谁的身份做事：断了照原样再来，不能变成以代表人身份做的一轮。"""
    _, row, turn, _, _, _ = await _started(db_session)
    turn.payload = {**turn.payload, "work_mode": DISCUSSION, "work_note": SAID}
    await db_session.commit()
    now = await _reap(db_session, await _begin(db_session, row))
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    await db_session.commit()
    (again,) = await _queued(db_session, row)
    assert again.payload["work_mode"] == DISCUSSION and SAID in again.payload["work_note"]
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "queue"


async def test_someone_speaks_before_the_retry_and_both_messages_are_delivered(db_session):
    _, row, first, alice, bob, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    await db_session.commit()
    await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    await _asked(db_session, row, alice, "顺便改标题")
    (queued,) = await _queued(db_session, row)
    assert "顺便改标题" in queued.payload["work_note"] and SAID in queued.payload["work_note"]


async def test_words_said_as_someone_else_are_not_mixed_into_his_turn(db_session):
    _, row, first, alice, bob, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    await db_session.commit()
    await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    row.principal_pinned = False
    await _asked(db_session, row, bob, "顺便改标题")
    old, new = await _queued(db_session, row)
    assert old.payload["platform_user_id"] == "ou_a" and SAID in old.payload["work_note"]
    assert new.payload["platform_user_id"] == "ou_b" and SAID not in new.payload["work_note"]


# ---- 次数用完，转给人 ---------------------


async def test_the_third_loss_in_an_hour_goes_to_a_person_once(db_session):
    _, row, first, alice, _, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    for _ in range(wakeups.MAX_RETRIES):
        now = await _reap(db_session, await _begin(db_session, row))
        assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)
    cards = select(func.count()).select_from(OutboxItem)
    cards = cards.where(OutboxItem.dedupe_key == f"work-task:{row.id}:ask:{row.ask['id']}")
    assert await db_session.scalar(cards) == 1
    assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(hours=2)) == 0
    # 他叫它接着做：断掉的那一轮要办的事还在。
    await _asked(db_session, row, alice, "再试一次")
    (queued,) = await _queued(db_session, row)
    assert SAID in queued.payload["work_note"]


async def test_a_full_node_has_its_own_attempts_within_an_hour(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "断了", code="RelayError")
    total = timedelta()
    for number, delay in enumerate(wakeups.BUSY_DELAYS):
        await wakeups.tick(db_session, datetime.now(UTC) + timedelta(hours=1))
        if number == len(wakeups.BUSY_DELAYS) - 1:
            break
        turn, before = await _turn(db_session, row), datetime.now(UTC)
        await _settle(db_session, row, bot, turn, "满了", code="runtime_busy")
        row = await _fresh(db_session, row)
        assert row.waiting_on["reason"] == "busy" and "满载" in row.waiting_on["human_text"]
        at = datetime.fromisoformat(row.waiting_on["resume_at"])
        assert delay <= at - before < delay + timedelta(seconds=30)
        total += delay
    assert sum(wakeups.BUSY_DELAYS, timedelta()) < timedelta(hours=1)
    # 连接出错一次、满载三次，中间没有一轮有结果：第五次断了就找人。
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "满了", code="runtime_busy")
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "human" and row.waiting_on["user_id"] == str(alice.id)


@pytest.mark.parametrize("progress_between", [False, True])
async def test_slow_repeated_failures_stop_after_five_in_a_row(db_session, progress_between):
    bot, row, _, alice, _, _ = await _started(db_session)
    for number in range(wakeups.MAX_STREAK - 1):
        turn = await _turn(db_session, row)
        if progress_between and number == 2:
            await _settle(db_session, row, bot, turn, "请确认用哪个地址", status="success")
            await _asked(db_session, row, alice, SAID)
            continue
        await _settle(db_session, row, bot, turn, "断了", code="hard_ttl")
        row = await _fresh(db_session, row)
        assert row.waiting_on["kind"] == "retry", number
        # 每次隔得很久：一小时两次的上限管不住。
        for event in await _events(db_session, row, wakeups.PARKED):
            event.created_at = utcnow() - timedelta(hours=2)
        await db_session.commit()
        assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(minutes=2)) == 1
        await db_session.commit()
    turn = await _turn(db_session, row)
    await _settle(db_session, row, bot, turn, "断了", code="hard_ttl")
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == ("retry" if progress_between else "human")


async def test_giving_up_on_a_subtask_hands_it_back_once(db_session, monkeypatch):
    lead, _, _, _, row, child = await _lead_waits(db_session, monkeypatch)
    worker = await db_session.get(Bot, child.assignee_bot_id)
    turn = await _turn(db_session, child)
    await _settle(db_session, child, worker, turn, "断了", code="RelayError")
    assert await _queued(db_session, row) == []  # 等着重来，不算有了结果
    worker.enabled = False
    await db_session.commit()
    child = await _fresh(db_session, child)
    assert await wakeups.tick(db_session, datetime.now(UTC) + timedelta(minutes=2)) == 0
    await db_session.commit()
    (back,) = await _queued(db_session, row)
    assert back.payload["work_trigger"] == "resume" and child.code in back.payload["work_note"]
    # 同一个结果再写一遍：不再叫一次。
    child = await _fresh(db_session, child)
    await flow.settle(
        db_session,
        child,
        before_ask=child.ask,
        before_status="waiting",
        before_settled=flow.settled(child),
        actor_id=None,
        base_url="",
    )
    assert len(await _queued(db_session, row)) == 1


async def test_a_subtask_that_cannot_be_handed_over_goes_back_to_the_lead(db_session, monkeypatch):
    lead, _, _, _, row, child = await _lead_waits(db_session, monkeypatch)
    child.status, child.waiting_on = "waiting", {"kind": "queue", "human_text": "排队"}
    for _ in range(2):
        await work._close(db_session, child, "执行员工的运行时不可用", 1)
        await db_session.commit()
    (back,) = await _queued(db_session, row)
    assert child.code in back.payload["work_note"] and "没交出去" in back.payload["work_note"]


async def test_a_top_level_task_that_cannot_be_handed_over_sends_a_card(db_session):
    _, row, turn, alice, _, _ = await _started(db_session)
    await work._close(db_session, row, "执行员工的运行时不可用", turn.id, BASE)
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.ask["kind"] == "handle" and row.ask["to_user_id"] == str(alice.id)
    key = f"work-task:{row.id}:ask:{row.ask['id']}"
    assert await db_session.scalar(select(OutboxItem.id).where(OutboxItem.dedupe_key == key))


# ---- 任务在等别的，断掉的是插进来的一轮 ---------------------


@pytest.mark.parametrize("how", ["reaped", "settled"])
async def test_words_said_while_waiting_for_subtasks_are_queued_again(db_session, monkeypatch, how):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    asked = await _asked(db_session, row, bob, SAID)
    before = dict((await _fresh(db_session, row)).waiting_on)
    assert before["kind"] == "task"
    turn = await _begin(db_session, row, keep=True)
    assert turn.id == asked.id
    if how == "reaped":
        now = await _reap(db_session, turn)
    else:
        now = datetime.now(UTC)
        turn.status = "failed"
        await _settle(db_session, row, lead, turn, "", code="RelayError")
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on == before
    assert (await _run_of(db_session, turn)).status == "failed"
    (again,) = await _queued(db_session, row)
    assert again.payload["work_note"].startswith(HEAD) and SAID in again.payload["work_note"]
    assert again.payload["platform_user_id"] == turn.payload["platform_user_id"]
    assert timedelta(seconds=30) < again.run_after - now < timedelta(seconds=90)

    # 一直断：一小时两次之后不再重来，跟说话的人说一声，只说一次；任务照旧等子任务。
    for _ in range(wakeups.MAX_RETRIES - 1):
        await _reap(db_session, await _begin(db_session, row, keep=True))
    last = await _begin(db_session, row, keep=True)
    await _reap(db_session, last)
    assert await _queued(db_session, row) == []
    assert (await _fresh(db_session, row)).waiting_on == before
    assert len(await _events(db_session, row, wakeups.GAVE_UP)) == 1


async def test_a_turn_that_already_arranged_to_wait_is_not_repeated(db_session, monkeypatch):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row)
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await db_session.commit()
    await _reap(db_session, turn)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "task" and await _queued(db_session, row) == []


async def test_the_next_queued_turn_takes_over_the_lost_note(db_session, monkeypatch):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    await _asked(db_session, row, bob, "标题也改")
    await _reap(db_session, turn)
    (queued,) = await _queued(db_session, row)
    note = queued.payload["work_note"]
    assert note.startswith(HEAD) and note.index(SAID) < note.index("标题也改")


async def test_a_failed_turn_with_another_queued_behind_it_does_not_park_the_task(db_session):
    bot, row, first, alice, _, _ = await _started(db_session)
    turn = await _turn(db_session, row)
    turn.payload = {**turn.payload, "work_note": SAID}
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "x"}
    await _asked(db_session, row, alice, "标题也改")
    row.status, row.waiting_on = "in_progress", None
    await _settle(db_session, row, bot, turn, "", code="RelayError")
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "queue"
    (queued,) = await _queued(db_session, row)
    assert SAID in queued.payload["work_note"] and "标题也改" in queued.payload["work_note"]
    assert await _events(db_session, row, wakeups.PARKED) == []


async def test_a_question_is_not_folded_into_a_turn_nobody_hears(db_session, monkeypatch):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    turn.payload = {**turn.payload, "work_silent": False}
    later = await _asked(db_session, row, bob, "标题也改")
    later.payload = {**later.payload, "work_silent": True}
    await _reap(db_session, turn)
    quiet, again = await _queued(db_session, row)
    assert quiet.id == later.id and SAID not in quiet.payload["work_note"]
    assert SAID in again.payload["work_note"] and not again.payload["work_silent"]


async def test_quota_loss_while_waiting_is_brought_forward_by_an_account_switch(
    db_session, monkeypatch
):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    turn.status = "failed"
    await _settle(db_session, row, lead, turn, "try again in 3 hours", code="rate_limited")
    (again,) = await _queued(db_session, row)
    assert again.run_after > datetime.now(UTC) + timedelta(hours=2)
    assert await tasks.wake_quota_waiters(db_session, bot_id=lead.id) == 1


# ---- 暂停、结束、改派 ---------------------


async def test_a_turn_lost_after_a_pause_waits_for_the_resume(db_session, monkeypatch):
    lead, cipher, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    assert await _click(db_session, lead, cipher, row, "alice", "pause") == "work_task_paused"
    now = await _reap(db_session, turn)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "paused"
    assert (await _run_of(db_session, turn)).ended_at is not None
    assert await wakeups.tick(db_session, now + timedelta(minutes=2)) == 0
    assert await _queued(db_session, row) == []

    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_note"].count(SAID) == 1
    assert "GitHub" not in queued.payload["work_note"]


async def test_pausing_while_waiting_for_a_retry_keeps_the_note(db_session, monkeypatch):
    lead, _, alice, bob, row, child = await _lead_waits(db_session, monkeypatch)
    row.waiting_on = {"kind": "human", "human_text": "x"}
    await _asked(db_session, row, bob, SAID)
    await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "retry"
    await dispatch.stop(db_session, row, requester_id=alice.id, mode="pause", reason="x")
    await db_session.commit()
    assert SAID in str((await _fresh(db_session, row)).delivery["github_wake"])


@pytest.mark.parametrize("change", ["done", "cancelled", "reassigned"])
async def test_a_lost_turn_of_a_closed_or_reassigned_task_is_not_repeated(db_session, change):
    _, row, _, _, _, _ = await _started(db_session)
    turn = await _begin(db_session, row)
    if change == "reassigned":
        row.assignee_bot_id = None
    else:
        row.status = change
    await db_session.commit()
    now = await _reap(db_session, turn)
    assert (await _run_of(db_session, turn)).status == "cancelled"
    assert await wakeups.tick(db_session, now + timedelta(minutes=2)) == 0
    assert await _queued(db_session, row) == []


# ---- 换了账号 ---------------------


async def test_an_account_switch_releases_every_parked_task_one_after_another(db_session):
    bot, row, _, alice, _, _ = await _started(db_session)
    now, rows = datetime.now(UTC), [row]
    rows += [
        await service.create(
            db_session, alice, title=f"第{n}件", assignee=service.Assignee("bot", bot.id)
        )
        for n in range(2)
    ]
    for each in rows:
        each.status = "waiting"
        each.waiting_on = {
            "kind": "retry",
            "reason": "quota",
            "resume_at": (now + timedelta(hours=3)).isoformat(),
        }
    soon = (now + timedelta(seconds=1)).isoformat()
    rows[1].waiting_on = {**rows[1].waiting_on, "reason": "relay", "resume_at": soon}
    await db_session.commit()
    assert await wakeups.quota_restored(db_session, now, relay_id=bot.relay_server_id) == 2
    await db_session.commit()
    at = [
        datetime.fromisoformat((await _fresh(db_session, r)).waiting_on["resume_at"]) for r in rows
    ]
    assert at == [now, now + timedelta(seconds=1), now + wakeups.QUOTA_STAGGER]
    assert await wakeups.quota_restored(db_session, now, bot_id=bot.id) == 0


# ---- 两边同时改 ---------------------


async def _both(*sides) -> list[object]:
    return await asyncio.wait_for(asyncio.gather(*sides, return_exceptions=True), 30)


async def test_opening_a_turn_and_handing_back_a_subtask_do_not_deadlock(
    db_session, monkeypatch, migrated_database
):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    turn = await _asked(db_session, row, bob, SAID)
    child.status, child.waiting_on, child.summary = "done", None, "改好了"
    await db_session.commit()
    ids = row.id, child.id, lead.id, turn.id
    key = f"work:{row.code}"
    engine = make_engine(migrated_database)
    factory = make_session_factory(engine)
    locked = asyncio.Event()

    async def open_turn() -> str:
        async with factory() as session:
            bot = await opening.lock_bot(session, ids[2])
            locked.set()
            await asyncio.sleep(0.5)
            ctx = SimpleNamespace(task=await session.get(Task, ids[3]), public_base_url="")
            intake = SimpleNamespace(
                bot=bot, session_key=key, speaker=SimpleNamespace(user_id=None)
            )
            await work.mark_started(session, ctx, intake)
            await session.commit()
            return "opened"

    async def hand_back() -> str:
        await locked.wait()
        async with factory() as session:
            done = await session.get(WorkTask, ids[1])
            await flow.resume_parent(session, ids[0], base_url="", child=done)
            await session.commit()
            return "handed back"

    assert await _both(open_turn(), hand_back()) == ["opened", "handed back"]
    await engine.dispose()


async def test_pausing_and_settling_a_turn_do_not_deadlock(
    db_session, monkeypatch, migrated_database
):
    lead, _, _, bob, row, _ = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row)
    ids, code = (row.id, turn.id, bob.id, lead.id), row.code
    engine = make_engine(migrated_database)
    factory = make_session_factory(engine)
    locked = asyncio.Event()

    async def settle() -> str:
        async with factory() as session:
            await session.get(Task, ids[1], with_for_update=True)
            locked.set()
            await asyncio.sleep(0.5)
            await work.settle_turn(
                session,
                code=code,
                bot_id=ids[3],
                chat_task_id=ids[1],
                body="看过了",
                log_status="success",
                error_message=None,
                base_url="",
            )
            await tasks.finish(session, ids[1], status="succeeded")
            await session.commit()
            return "settled"

    async def pause() -> str:
        await locked.wait()
        async with factory() as session:
            await work_task_control_cards._lock_turns(session, ids[0])
            paused = await session.get(
                WorkTask, ids[0], with_for_update=True, populate_existing=True
            )
            user = await session.get(User, ids[2])
            await work_task_control_cards.pause(session, paused, user, reason="x")
            await session.commit()
            return "paused"

    assert await _both(settle(), pause()) == ["settled", "paused"]
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "paused"
    await engine.dispose()


async def test_a_turn_is_settled_again_after_losing_a_deadlock(db_engine, db_session, monkeypatch):
    import asyncpg

    _, row, _, _, _, _ = await _started(db_session)
    settle, calls = work.final_transition, 0

    async def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise asyncpg.DeadlockDetectedError("deadlock detected")
        return await settle(*args, **kwargs)

    monkeypatch.setattr(work, "final_transition", flaky)
    done, _ = await _run(db_engine, db_session, monkeypatch, f"{row.code} 完成：改好了")
    assert calls == 2 and done.status == "succeeded"
    assert (await _fresh(db_session, row)).status in ("done", "review")
    assert len(await _events(db_session, row, "started")) == 1


async def test_a_deadlocked_transaction_is_rerun_up_to_three_times():
    import asyncpg

    calls = 0

    async def op() -> str:
        nonlocal calls
        calls += 1
        if calls < outage.DEADLOCK_TRIES:
            raise asyncpg.DeadlockDetectedError("deadlock detected")
        return "ok"

    assert await outage.retry_deadlock(op, what="test") == "ok"
    calls = -10
    with pytest.raises(asyncpg.DeadlockDetectedError):
        await outage.retry_deadlock(op, what="test")
    assert calls == -10 + outage.DEADLOCK_TRIES

    async def other() -> None:
        nonlocal calls
        calls += 1
        raise ValueError("x")

    calls = 0
    with pytest.raises(ValueError):
        await outage.retry_deadlock(other, what="test")
    assert calls == 1
