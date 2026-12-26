"""任务会话里的一轮断在半路（工作进程没了、处理器出错、会话占着……）：任务不能停着没人管。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from coreman.core.bus import instances, tasks
from coreman.core.chat import dispatch, steering
from coreman.core.chat.content import BuiltContent, ContentBuilder
from coreman.core.chat.dispatch import DISCUSSION
from coreman.core.db import outage
from coreman.core.db.models import (
    Bot,
    CloudPendingApproval,
    CredentialRequest,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.feishu_docs import resume as feishu_resume
from coreman.core.feishu_personal import browser_files
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    flow,
    github_hooks,
    patrol,
    recover,
    service,
    stop,
    turns,
    wakeups,
)
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker import work_task_control_cards
from coreman.runtime.worker.chat import opening, work
from coreman.runtime.worker.chat.handler import ChatTaskHandler
from coreman.runtime.worker.service import WorkerService
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_group_dispatch import _dispatch_turn, plan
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


async def _stop_in_group(db_session, row: WorkTask, user: User) -> str | None:
    """他在群里叫调度员暂停。"""
    _, line = await dispatch.record(
        db_session,
        plan=dispatch.Plan(action="stop", task_code=row.code, mode="pause", reason="x"),
        dispatcher=await db_session.get(Bot, row.dispatcher_bot_id),
        chat_id=row.chat_id,
        event_id=None,
        requester_id=user.id,
        requester_name="",
        staff=[],
        decision_id=None,
        chat_task_id=1,
        live=True,
    )
    await db_session.commit()
    return line


async def _continue(db_session, origin: Task, kind: str, user: User, **payload) -> Task:
    """他办完了，平台在原会话里续接一轮。"""
    origin.status = "succeeded"
    made = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=origin.bot_id,
            kind=kind,
            user_id=user.id,
            session_key=origin.session_key,
            inbound_event_id=origin.inbound_event_id,
            payload={"serialize_session": True, **payload},
        ),
    )
    await db_session.commit()
    return made


async def _claimed(db_session) -> Task | None:
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    return turn


async def _waits_for_quota(db_session, monkeypatch):
    """牵头的在等子任务，有人补了一句，那一轮断在额度上，三天后才重来。"""
    lead, cipher, alice, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    turn.status = "failed"
    await _settle(db_session, row, lead, turn, "try again in 3 days", code="rate_limited")
    (later,) = await _queued(db_session, row)
    assert later.run_after > utcnow() + timedelta(days=2)
    # 只看这件任务的队列。
    others = select(Task).where(Task.session_key != f"work:{row.code}")
    for other in await db_session.scalars(others):
        other.status = "succeeded"
    await db_session.commit()
    return lead, cipher, alice, bob, row, child, later


async def _group_message(db_session, row: WorkTask, bot: Bot, *parts: dict) -> InboundEvent:
    """群里有人说了一句，调度员转给执行员工。"""
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="om_said",
        kind="message",
        chat_type="group",
        chat_id="oc_g",
        sender_platform_user_id="ou_a",
        payload={"parts": [{"type": "text", "text": SAID}, *parts]},
        reply_context={"chat_id": "oc_g"},
    )
    db_session.add(event)
    await db_session.flush()
    note = "调度员：看一下这条"
    await dispatch.hand_off(db_session, row, event_id=event.id, requester_pid="ou_a", note=note)
    await db_session.commit()
    return event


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


async def test_words_added_before_a_retry_survive_the_next_loss(db_session):
    """重来之前又补了一句：那一轮再断，前后两句都还在，各说一遍。"""
    _, row, first, alice, _, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    await db_session.commit()
    await _reap(db_session, await _begin(db_session, row))
    await _asked(db_session, await _fresh(db_session, row), alice, "顺便改标题")
    for _ in range(2):
        now = await _reap(db_session, await _begin(db_session, row))
        for event in await _events(db_session, row, wakeups.PARKED):
            event.created_at = utcnow() - timedelta(hours=2)
        await db_session.commit()
        assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
        await db_session.commit()
        (queued,) = await _queued(db_session, row)
        note = queued.payload["work_note"]
        assert note.count(SAID) == note.count("顺便改标题") == note.count(HEAD) == 1
        assert note.index(SAID) < note.index("顺便改标题")


async def test_a_merged_note_survives_the_loss_of_the_turn_it_went_into(db_session, monkeypatch):
    lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    turn = await _begin(db_session, row, keep=True)
    await _asked(db_session, row, bob, "标题也改")
    await _reap(db_session, turn)
    await _reap(db_session, await _begin(db_session, row, keep=True))
    (again,) = await _queued(db_session, row)
    assert again.payload["work_note"].count(SAID) == 1 and "标题也改" in again.payload["work_note"]


async def test_the_resumed_turn_keeps_what_was_paused_when_it_is_lost(db_session, monkeypatch):
    lead, cipher, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
    await _asked(db_session, row, bob, SAID)
    await _begin(db_session, row, keep=True)
    assert await _click(db_session, lead, cipher, row, "alice", "pause") == "work_task_paused"
    await _finish_runs(db_session, row)
    assert await _click(db_session, lead, cipher, row, "alice", "resume") == "work_task_resumed"
    now = await _reap(db_session, await _begin(db_session, row))
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (queued,) = await _queued(db_session, row)
    assert SAID in queued.payload["work_note"]


async def test_github_news_before_the_retry_carries_the_lost_note(db_session):
    """断了、等着重来时 GitHub 有了动静：叫起来的那一轮带上断掉的说明。"""
    _, row, first, _, _, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID, "work_silent": True}
    await db_session.commit()
    await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    row.requester_bot_id = row.assignee_bot_id
    assert await github_hooks._wake(db_session, row, "PR 已经合并", "github") is None
    (queued,) = await _queued(db_session, row)
    assert SAID in queued.payload["work_note"] and "已经合并" in queued.payload["work_note"]


# ---- 群里的一条消息 ---------------------


@pytest.mark.parametrize("held", [False, True])
async def test_a_group_message_comes_back_with_its_words_and_files(db_session, monkeypatch, held):
    """原话和附件都在那条消息上：重来的一轮还挂着它，重新取附件；说明里不重复原话。"""
    if held:
        bot, _, _, _, row, _ = await _lead_waits(db_session, monkeypatch)
    else:
        bot, row, first, _, _, _ = await _started(db_session)
        first.status = "succeeded"
    file = {"type": "file", "ref": {"file_key": "file_1"}, "filename": "a.xlsx"}
    event = await _group_message(db_session, row, bot, file)
    now = await _reap(db_session, await _begin(db_session, row, keep=held))
    if not held:
        assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
        assert (await _fresh(db_session, row)).waiting_on["kind"] == "queue"
    (again,) = await _queued(db_session, row)
    assert again.inbound_event_id == event.id and again.payload["platform_user_id"] == "ou_a"
    note = again.payload["work_note"]
    assert note.startswith(HEAD) and "看一下这条" in note and SAID not in note


@pytest.mark.parametrize("attached", [False, True])
async def test_someone_speaks_after_a_group_message_was_lost(db_session, attached):
    """没带附件的，原话并进新的一轮；带附件的照原样再排，挂着那条消息，后补的话并进它。"""
    bot, row, first, alice, _, _ = await _started(db_session)
    first.status = "succeeded"
    parts = [{"type": "image", "ref": {"file_key": "img_1"}}] if attached else []
    event = await _group_message(db_session, row, bot, *parts)
    await _reap(db_session, await _begin(db_session, row))
    await _asked(db_session, await _fresh(db_session, row), alice, "顺便改标题")
    *before, new = await _queued(db_session, row)
    assert "顺便改标题" in new.payload["work_note"]
    assert (SAID in new.payload["work_note"]) is not attached
    assert before == []
    assert (new.inbound_event_id == event.id) is attached


async def test_what_someone_said_to_the_employee_directly_is_repeated_as_him(db_session):
    """群里直接找它说的一轮断了：重来仍以说话的人的身份做，不换成代表人。"""
    bot, row, first, alice, bob, _ = await _started(db_session)
    event = await _group_message(db_session, row, bot)
    (_, turn) = await _queued(db_session, row)
    first.status = "succeeded"
    turn.user_id, turn.payload = bob.id, {"platform_user_id": "ou_b", "serialize_session": True}
    now = await _reap(db_session, await _begin(db_session, row))
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (again,) = await _queued(db_session, row)
    assert again.inbound_event_id == event.id and again.payload["work_task_id"] == row.id
    assert again.payload["platform_user_id"] == "ou_b"
    assert again.payload["work_triggered_by"]["act_as"] == str(bob.id)


# ---- 人办完之后续接的一轮 ---------------------


def test_every_result_of_a_confirmed_write_is_known():
    """新加一种「点卡执行、结果写在载荷上」的续接，这里也要认得，不然断了就会重做。"""
    keys = {*turns.RESULTS, feishu_resume.PAYLOAD_KEY, browser_files.RESULT}
    known = {key for key in steering._NOT_PLAIN if key.endswith(("_result", "_resume"))}
    assert known == keys


@pytest.mark.parametrize("key", [*turns.RESULTS, feishu_resume.PAYLOAD_KEY])
@pytest.mark.parametrize("held", [False, True])
async def test_what_was_already_written_is_told_again(db_session, monkeypatch, key, held):
    """他点了确认卡，平台已经执行：续接那一轮断了，重来时要知道做过，不能再做一遍。"""
    if held:
        lead, _, _, bob, row, child = await _lead_waits(db_session, monkeypatch)
        origin = await _asked(db_session, row, bob, "把价格改成 9")
    else:
        _, row, origin, _, _, _ = await _started(db_session)
        origin.payload = {**origin.payload, "work_note": "把价格改成 9"}
    payload = {**origin.payload, key: "第 1 项已执行成功"}
    user = await db_session.get(User, origin.user_id)
    await _continue(db_session, origin, "chat", user, **payload)
    for _ in range(2):
        now = await _reap(db_session, await _begin(db_session, row, keep=held))
        if not held:
            assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
            await db_session.commit()
        (again,) = await _queued(db_session, row)
        note = again.payload["work_note"]
        assert note.count("把价格改成 9") == 1
        if key == feishu_resume.PAYLOAD_KEY:
            assert note.count(turns.AUTHORIZED) == 1
        else:
            assert note.count("第 1 项已执行成功") == 1 and "不要重做" in note


async def _credential_turn(db_session, origin: Task, user: User, *, save: bool = True) -> Task:
    form = CredentialRequest(
        bot_id=origin.bot_id,
        user_id=user.id,
        origin_kind="chat",
        origin_task_id=origin.id,
        origin_chat_id="oc_g",
        origin_chat_type="group",
        fields=[{"key": "DEMO_KEY"}],
        save=save,
        status="submitted",
        expires_at=utcnow() + timedelta(minutes=30),
    )
    db_session.add(form)
    await db_session.flush()
    payload = {"credential_request_id": str(form.id), "platform_user_id": "ou_b"}
    return await _continue(db_session, origin, "credential_resume", user, **payload)


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize("opened", [True, False])
async def test_a_lost_turn_after_a_credential_form_comes_back(db_session, opened, save):
    _, row, first, _, bob, _ = await _started(db_session)
    turn = await _credential_turn(db_session, first, bob, save=save)
    # 还没开轮时任务停在等他填：他已经填过了，不能接着等。
    row.status, row.waiting_on = "waiting", {"kind": "human", "human_text": "等填写凭证"}
    await db_session.commit()
    now = await _reap(db_session, await _begin(db_session, row) if opened else turn)
    row = await _fresh(db_session, row)
    assert (await _run_of(db_session, turn)).status == "failed"
    assert row.waiting_on["kind"] == "retry" and row.waiting_on["turns"] == [turn.id]
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (again,) = await _queued(db_session, row)
    note = again.payload["work_note"]
    assert "DEMO_KEY" in note and ("已通过安全表单存好凭证" in note) is save
    assert ("重新请他填" in note) is not save
    # 还是以填表的人的身份做。
    assert again.kind == "chat" and again.payload["platform_user_id"] == "ou_b"
    assert again.payload["work_triggered_by"]["act_as"] == str(bob.id)


async def test_a_lost_turn_after_an_approval_says_it_was_approved(db_session):
    _, row, first, alice, _, _ = await _started(db_session)
    db_session.add(
        CloudPendingApproval(
            external_id="cm-1-aa",
            task_id=first.id,
            bot_id=first.bot_id,
            user_id=alice.id,
            session_key=first.session_key,
            product="slb",
            action="AddEntry",
            request_hash="h",
            status="approved",
            approval_id="apv-1",
        )
    )
    turn = await _continue(
        db_session, first, "approval_resume", alice, external_id="cm-1-aa", platform_user_id="ou_a"
    )
    now = await _reap(db_session, await _begin(db_session, row))
    assert (await _run_of(db_session, turn)).ended_at is not None
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1
    (again,) = await _queued(db_session, row)
    assert "apv-1" in again.payload["work_note"] and "已批准" in again.payload["work_note"]


async def test_a_lost_turn_after_a_choice_card_is_found_by_its_run(db_session):
    """答完选择卡续接的一轮挂在群的会话上，靠运行记录认出是哪件任务。"""
    _, row, first, alice, _, _ = await _started(db_session)
    turn = await _continue(db_session, first, "choice_submit", alice, platform_user_id="ou_a")
    now = await _reap(db_session, await _begin(db_session, row))
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "retry" and row.waiting_on["turns"] == [turn.id]
    assert await wakeups.tick(db_session, now + timedelta(seconds=90)) == 1


async def test_pausing_keeps_what_the_form_turn_was_told(db_session, monkeypatch):
    lead, cipher, alice, bob, row, child = await _lead_waits(db_session, monkeypatch)
    origin = await _asked(db_session, row, bob, SAID)
    await _credential_turn(db_session, origin, bob)
    await _begin(db_session, row)
    assert await _click(db_session, lead, cipher, row, "alice", "pause") == "work_task_paused"
    assert "DEMO_KEY" in str((await _fresh(db_session, row)).delivery["github_wake"])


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


async def test_two_turns_that_cannot_be_handed_over_ask_once_and_keep_both(db_session):
    _, row, first, alice, _, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    service.stuck(row, "缺地址", handler=None, candidates=[])
    second = await _asked(db_session, row, alice, "顺便改标题")
    for turn in (first, second):
        row = await _fresh(db_session, row)
        await work._close(db_session, row, "执行员工的运行时不可用", turn.id, BASE)
        turn.status = "failed"
        await db_session.commit()
    asks = select(func.count()).select_from(OutboxItem)
    asks = asks.where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:ask:%"))
    assert await db_session.scalar(asks) == 1
    await _asked(db_session, await _fresh(db_session, row), alice, "好了，接着做")
    (queued,) = await _queued(db_session, row)
    note = queued.payload["work_note"]
    assert SAID in note and "顺便改标题" in note and "好了，接着做" in note


async def test_two_people_whose_turns_cannot_be_handed_over_are_asked_once(db_session):
    """两轮是两个人的，不能并：同一个原因只发一张卡，恢复后各按各的身份重来。"""
    _, row, first, alice, bob, _ = await _started(db_session)
    first.payload = {**first.payload, "work_note": SAID}
    row.principal_pinned = False
    service.stuck(row, "缺地址", handler=None, candidates=[])
    second = await _asked(db_session, row, bob, "顺便改标题")
    seen = set()
    for turn in (first, second):
        row = await _fresh(db_session, row)
        await work._close(db_session, row, "执行员工的运行时不可用", turn.id, BASE)
        turn.status = "failed"
        await db_session.commit()
        seen.add((await _fresh(db_session, row)).ask["id"])
    assert len(seen) == 1
    row = await _fresh(db_session, row)
    assert row.waiting_on["turns"] == [first.id, second.id]
    await _asked(db_session, row, bob, "好了，接着做")
    old, new = await _queued(db_session, row)
    assert old.payload["platform_user_id"] == "ou_a" and SAID in old.payload["work_note"]
    assert "顺便改标题" in new.payload["work_note"] and SAID not in new.payload["work_note"]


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


async def test_a_turn_waiting_for_quota_does_not_hold_up_the_rest(db_session, monkeypatch):
    """插进来的一轮要等几天额度：子任务的结果照样交回、先做，不跟着等。"""
    _, _, _, _, row, child, later = await _waits_for_quota(db_session, monkeypatch)
    assert not await patrol.running(db_session, row)
    child = await _fresh(db_session, child)
    child.status, child.waiting_on, child.summary = "done", None, "改好了"
    await db_session.flush()
    await flow.resume_parent(db_session, row.id, base_url="", child=child)
    await db_session.commit()
    result = await _latest_turn(db_session, row)
    assert result.payload["work_trigger"] == "resume" and SAID not in result.payload["work_note"]
    assert await patrol.running(db_session, row)
    assert (await _claimed(db_session)).id == result.id
    assert [turn.id for turn in await _queued(db_session, row)] == [later.id]


async def test_a_postponed_turn_keeps_its_place_once_it_is_due(db_session, monkeypatch):
    _, _, _, bob, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    later.run_after = utcnow()
    await _asked(db_session, row, bob, "标题也改")
    assert (await _claimed(db_session)).id == later.id
    assert await _claimed(db_session) is None


async def test_speaking_again_takes_over_the_postponed_words(db_session, monkeypatch):
    """他又说了一句：之前那句不能放到几天后才办，并进这一轮。"""
    _, _, _, bob, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    await _asked(db_session, row, bob, "额度补上了，接着做")
    (queued,) = await _queued(db_session, row)
    note = queued.payload["work_note"]
    assert queued.id != later.id and SAID in note and "额度补上了" in note
    await db_session.refresh(later)
    assert later.status == "cancelled"


async def test_a_turn_that_works_releases_the_postponed_one(db_session, monkeypatch):
    """同一会话里别的一轮做成了，说明额度回来了：等着的不用等到原定时间。"""
    lead, _, _, _, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    before = dict((await _fresh(db_session, row)).waiting_on)
    await _settle(db_session, row, lead, later, "还没好", code="RelayError")
    await db_session.refresh(later)
    assert later.run_after > utcnow() + timedelta(days=2)
    await _settle(db_session, row, lead, SimpleNamespace(id=0), "看过了", status="success")
    await db_session.refresh(later)
    assert later.run_after <= utcnow() and (await _fresh(db_session, row)).waiting_on == before


async def test_more_turns_out_of_quota_wait_together(db_session, monkeypatch):
    """额度没回来之前又断了一轮：并进等着的那一轮，不越排越多、不多算次数。"""
    lead, _, _, bob, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    another = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=lead.id,
            kind="chat",
            user_id=bob.id,
            session_key=later.session_key,
            inbound_event_id=later.inbound_event_id,
            payload={**later.payload, "work_redo": False, "work_original": "标题也改"},
        ),
    )
    another.status = "failed"
    await _settle(db_session, row, lead, another, "try again in 3 days", code="rate_limited")
    (queued,) = await _queued(db_session, row)
    assert queued.id == later.id and SAID in queued.payload["work_note"]
    note = queued.payload["work_note"]
    assert note.index(SAID) < note.index("标题也改")
    assert len(await _events(db_session, row, wakeups.PARKED)) == 1


async def test_a_periodic_check_in_adds_nothing_to_the_waiting_turn(db_session, monkeypatch):
    """额度没回来时巡检叫起来的一轮也断：定时复盘的话不往等着的那一轮里堆，过了截止这类要带上。"""
    lead, _, _, bob, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    before = later.payload["work_note"]
    for note in (
        f"{turns.PATROL_HEAD}{row.code} 已经一小时没有新进展",
        f"{patrol.OVERDUE_HEAD}，还没完成",
    ):
        await execute.start(
            db_session,
            row,
            bot=lead,
            trigger="patrol",
            triggered_by={"patrol": True},
            note=note,
            silent=True,
            wake=True,
        )
        row.waiting_on = {"kind": "task", "human_text": "等子任务"}
        turn = await _latest_turn(db_session, row)
        turn.status = "failed"
        await _settle(db_session, row, lead, turn, "try again in 3 days", code="rate_limited")
        (queued,) = await _queued(db_session, row)
        assert queued.id == later.id
        if row.code in note:
            assert queued.payload["work_note"] == before
    assert SAID in queued.payload["work_note"]
    assert patrol.OVERDUE_HEAD in queued.payload["work_note"]


# ---- 暂停、结束、改派 ---------------------


@pytest.mark.parametrize("how", ["card", "group"])
async def test_pausing_stops_a_postponed_turn_and_keeps_its_note(db_session, monkeypatch, how):
    """等额度的一轮随暂停停掉：额度回来、别的轮做成都不再放它出来，说明留给继续那一轮。"""
    lead, cipher, alice, _, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    if how == "card":
        await _click(db_session, lead, cipher, row, "alice", "pause")
    else:
        assert "已暂停" in await _stop_in_group(db_session, row, alice)
    paused = dict((await _fresh(db_session, row)).waiting_on)
    assert paused["kind"] == "paused"
    await db_session.refresh(later)
    # 马上收走，不在队列里留到三天后。
    assert later.cancel_requested_at is not None and later.run_after <= utcnow()
    later.status = "cancelled"
    await recover.lost(db_session, later, error_code=None, reason="停了", now=utcnow(), base_url="")
    await db_session.commit()
    now = datetime.now(UTC)
    assert await wakeups.quota_restored(db_session, now, bot_id=lead.id) == 0
    assert await wakeups.tick(db_session, now + timedelta(days=4)) == 0
    assert (await _fresh(db_session, row)).waiting_on == paused
    assert await _queued(db_session, row) == []
    await _click(db_session, lead, cipher, row, "alice", "resume")
    (queued,) = await _queued(db_session, row)
    assert queued.payload["work_note"].count(SAID) == 1


async def test_a_turn_that_cannot_be_handed_over_leaves_a_paused_task_alone(db_session):
    _, row, turn, _, _, _ = await _started(db_session)
    turn.payload = {**turn.payload, "work_note": SAID}
    row.waiting_on = paused = {"kind": "paused", "human_text": "alice暂停了"}
    await work._close(db_session, row, "执行员工的运行时不可用", turn.id, BASE)
    await db_session.commit()
    row = await _fresh(db_session, row)
    assert row.waiting_on == paused and row.ask is None
    assert SAID in str(row.delivery["github_wake"])


async def test_someone_who_cannot_pause_changes_nothing(db_session, monkeypatch):
    _, _, _, _, row, _, later = await _waits_for_quota(db_session, monkeypatch)
    stranger = User(display_name="dave", login_name="dave")
    db_session.add(stranger)
    await db_session.flush()
    assert "管理员能叫停" in await _stop_in_group(db_session, row, stranger)
    row = await _fresh(db_session, row)
    assert row.waiting_on["kind"] == "task" and not (row.delivery or {}).get("github_wake")
    await db_session.refresh(later)
    assert later.run_after > utcnow() + timedelta(days=2)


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
    await _stop_in_group(db_session, row, alice)
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "paused"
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
            ctx = SimpleNamespace(
                work_choice=None, task=await session.get(Task, ids[3]), public_base_url=""
            )
            intake = SimpleNamespace(
                model=None, bot=bot, session_key=key, speaker=SimpleNamespace(user_id=None)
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
            await stop.lock_turns(session, code)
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


async def test_a_group_pause_is_recorded_again_after_losing_a_deadlock(
    db_engine, db_session, monkeypatch
):
    """群里叫停和那一轮收尾互相等、被数据库挑中退出：重跑一遍，不能没停下也没人知道。"""
    import asyncpg

    record, calls = dispatch.record, 0

    async def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        done = await record(*args, **kwargs)
        if calls == 1:
            raise asyncpg.DeadlockDetectedError("deadlock detected")
        return done

    monkeypatch.setattr(dispatch, "record", flaky)
    answer = plan(action="clarify", question="要停哪一件？")
    _, _, stream, decision, _, _ = await _dispatch_turn(
        db_engine, db_session, monkeypatch, answer, mode="on"
    )
    assert calls == 2 and decision.outcome != "dispatch_failed"
    assert "要停哪一件" in stream.final_text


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
