"""任务平台的账：每叫起一轮、每问一次判断模型都有一条；记不进去、新问法出错都不影响原来的决定。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from structlog.testing import capture_logs

from coreman.core.chat.decider import Decision
from coreman.core.db.models import (
    Bot,
    RuntimeNode,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
    WorkTaskSignal,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    execute,
    flow,
    github_hooks,
    judging,
    patrol,
    results,
    service,
    signal_report,
    signals,
    wakeups,
)
from tests.integration.test_work_task_github_hooks import (
    HEAD,
    MERGE_SHA,
    PR,
    _event,
    _latest_turn,
    _pr_open,
    _run,
)
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_patrol import _age, _finish_runs, _use


@dataclass
class World:
    db: Any
    lead: Bot
    worker: Bot
    alice: User
    turn: Task
    row: WorkTask

    async def child(self) -> WorkTask:
        """牵头的派出一件子任务，停下等它。"""
        made = await _use(
            self.db,
            self.row,
            self.lead,
            self.turn,
            "create_task",
            {
                "title": "改退货页面",
                "brief": "两步提交",
                "assignee": {"type": "bot", "id": str(self.worker.id)},
            },
        )
        assert made.get("code"), made
        assert (await _use(self.db, self.row, self.lead, self.turn, "wait_for", {}))["ok"]
        await _finish_runs(self.db, self.row)
        child = await self.db.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
        assert isinstance(child, WorkTask)
        return child

    async def forget(self) -> None:
        """前面造状态时记下的不看。"""
        await self.db.execute(delete(WorkTaskSignal))
        await self.db.commit()

    async def signals(self, kind: str) -> list[WorkTaskSignal]:
        return list(
            await self.db.scalars(
                select(WorkTaskSignal)
                .where(WorkTaskSignal.kind == kind)
                .order_by(WorkTaskSignal.id)
            )
        )

    async def start(self, **values: Any) -> None:
        await execute.start(
            self.db,
            self.row,
            bot=self.lead,
            trigger="chat",
            triggered_by={"user_id": str(self.alice.id)},
            note="接着做",
            silent=True,
            wake=True,
            **values,
        )

    async def turns(self) -> int:
        count = await self.db.scalar(select(func.count()).select_from(Task))
        assert count is not None
        return count


@pytest.fixture
async def world(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(github_hooks, "enabled", lambda: True)
    monkeypatch.setattr(github_hooks, "config", lambda: github_hooks.Config())
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    return World(db_session, lead, staff[0], alice, turn, row)


def _near(at: datetime, other: datetime) -> bool:
    return abs((at - other).total_seconds()) < 1


# ---- 叫起一轮 --------------------------------------------------------------------------------


async def test_every_turn_started_is_recorded(world: World) -> None:
    w = world
    await _finish_runs(w.db, w.row)
    await w.forget()
    ago = utcnow() - timedelta(minutes=3)
    await w.start(happened_at=ago)
    [woke] = await w.signals("wake")
    turn = await _latest_turn(w.db, w.row)
    assert (woke.work_task_id, woke.chat_task_id) == (w.row.id, turn.id)
    assert (woke.source, woke.route, woke.note) == ("person", "direct", "chat")
    assert woke.occurred_at == ago and _near(woke.handled_at, utcnow())

    # 并进排着的那一轮也算叫过，指的是同一轮；没说什么时候发生的就是现在。
    await w.start()
    first, second = await w.signals("wake")
    assert second.chat_task_id == turn.id and _near(second.occurred_at, utcnow())


async def test_a_record_that_cannot_be_written_does_not_stop_the_wake(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库里拒收、和记之前就出错的，都照常叫起来。"""
    w = world
    await _finish_runs(w.db, w.row)
    await w.forget()
    before = await w.turns()
    monkeypatch.setattr(signals, "source_of", lambda *a: None)  # source 不能为空：库里拒收
    with capture_logs() as logs:
        await w.start()
    await w.db.commit()
    assert [log["event"] for log in logs if log["log_level"] == "warning"] == [
        "work_task_signal_failed"
    ]
    assert await w.signals("wake") == [] and await w.turns() == before + 1
    turn = await _latest_turn(w.db, w.row)
    assert turn.status == "queued" and turn.payload["work_note"] == "接着做"

    await _finish_runs(w.db, w.row)

    def broken(*args: Any) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(signals, "source_of", broken)
    await w.start()
    await w.db.commit()
    assert await w.signals("wake") == [] and await w.turns() == before + 2


async def test_github_news_counts_from_when_it_arrived(world: World) -> None:
    w = world
    await _pr_open(w.db, w.row, w.lead, w.turn)
    await _finish_runs(w.db, w.row)
    await w.forget()
    merged = await _event(
        w.db,
        "pull_request",
        {
            "action": "closed",
            "pull_request": {
                "number": 7,
                "merged": True,
                "state": "closed",
                "html_url": PR,
                "merge_commit_sha": MERGE_SHA,
                "head": {"sha": HEAD},
            },
        },
    )
    merged.received_at = utcnow() - timedelta(minutes=4)
    assert await github_hooks.tick(w.db, utcnow(), github_hooks.Config()) == 1
    [woke] = await w.signals("wake")
    assert (woke.source, woke.note) == ("github", "github")
    assert _near(woke.occurred_at, merged.received_at)


async def test_ci_counts_from_the_last_run_that_finished(world: World) -> None:
    w = world
    await _pr_open(w.db, w.row, w.lead, w.turn)
    await _event(
        w.db,
        "pull_request",
        {"action": "synchronize", "pull_request": {"number": 7, "head": {"sha": HEAD}}},
    )
    await _event(w.db, "workflow_run", _run(1, "tests", "queued", None))
    assert (await _use(w.db, w.row, w.lead, w.turn, "wait_for_ci", {"pr_url": PR}))["ok"]
    await _finish_runs(w.db, w.row)
    await w.forget()
    ended = await _event(w.db, "workflow_run", _run(1, "tests", "completed", "failure"))
    now = utcnow() + timedelta(minutes=2)
    assert await github_hooks.tick(w.db, now, github_hooks.Config()) == 1
    [woke] = await w.signals("wake")
    assert woke.source == "ci" and woke.occurred_at == ended.received_at


async def test_children_count_from_when_the_last_one_was_done(world: World) -> None:
    w = world
    child = await w.child()
    await _finish_runs(w.db, child)
    await _age(w.db, child, 20)
    await w.forget()
    child.status = "done"
    done = service.add_event(
        w.db, child, kind="completed", actor_type="bot", actor_id=str(w.worker.id), human_text="好"
    )
    await w.db.flush()
    done.created_at = utcnow() - timedelta(minutes=6)
    await w.db.flush()
    await flow.resume_parent(w.db, w.row.id, base_url="", child=child)
    [woke] = await w.signals("wake")
    assert (woke.work_task_id, woke.source) == (w.row.id, "child")
    assert woke.occurred_at == done.created_at


@pytest.mark.parametrize(
    ("wake_on", "ended", "minutes"),
    [
        # 有一件就该交：等得最久的那件说了算。
        ("any", ("done", "done"), 50),
        # 说好等齐的：最后一件有结果才该交。
        ("all", ("done", "done"), 5),
        # 说好等齐，但有一件没做成：那时就该交了。
        ("all", ("cancelled", "done"), 50),
        ("all", ("done", "cancelled"), 5),
        # 旧版本写下的没有这一项：那时默认等齐，照等齐算（见 flow._ready）。
        (None, ("done", "done"), 5),
        (None, ("cancelled", "done"), 50),
    ],
)
async def test_children_handed_back_together(
    world: World, wake_on: str | None, ended: tuple[str, str], minutes: int
) -> None:
    """几件一起交回时，记的是「该交了」的那一刻，不会被后来的一件盖掉。"""
    w = world
    children = [await w.child(), await w.child()]
    waiting = {k: v for k, v in (w.row.waiting_on or {}).items() if k != "wake_on"}
    w.row.waiting_on = {**waiting, "wake_on": wake_on} if wake_on else waiting
    for child in children:
        await _finish_runs(w.db, child)
        await _age(w.db, child, 100)
    await w.forget()
    now = utcnow()
    for child, status, ago in zip(children, ended, (50, 5), strict=True):
        child.status = status
        done = service.add_event(
            w.db,
            child,
            kind="completed",
            actor_type="bot",
            actor_id=str(w.worker.id),
            human_text="好",
        )
        await w.db.flush()
        done.created_at = now - timedelta(minutes=ago)
    results.store(w.row, children[0].code)
    await w.db.flush()
    await flow.resume_parent(w.db, w.row.id, base_url="", child=children[1])
    [woke] = await w.signals("wake")
    assert woke.source == "child" and woke.occurred_at == now - timedelta(minutes=minutes)


async def test_a_result_nobody_waited_for_counts_on_its_own(world: World) -> None:
    """说好等齐的那几件之外、存着没交的一件：它有结果时就该交了。"""
    w = world
    stray, waited = await w.child(), await w.child()
    assert w.row.waiting_on is not None
    w.row.waiting_on = {**w.row.waiting_on, "codes": [waited.code], "wake_on": "all"}
    await w.forget()
    now = utcnow()
    for child, ago in ((stray, 40), (waited, 5)):
        await _finish_runs(w.db, child)
        await _age(w.db, child, 100)
        child.status = "done"
        done = service.add_event(
            w.db, child, kind="completed", actor_type="bot", actor_id="x", human_text="好"
        )
        await w.db.flush()
        done.created_at = now - timedelta(minutes=ago)
        results.store(w.row, child.code)
    await w.db.flush()
    await flow.resume_parent(w.db, w.row.id, base_url="", child=waited)
    [woke] = await w.signals("wake")
    assert woke.occurred_at == now - timedelta(minutes=40)


async def test_a_result_carried_along_does_not_move_the_time(world: World) -> None:
    """别的事叫起的一轮顺路带上存着的结果：只记一条，时间是叫它的那件事的，不是那件结果的。"""
    w = world
    child = await w.child()
    await _finish_runs(w.db, child)
    await _age(w.db, child, 100)
    child.status = "done"
    results.store(w.row, child.code)
    await w.db.flush()
    await w.forget()
    await execute.start(
        w.db, w.row, bot=w.lead, trigger="resume", triggered_by={"github": True}, note="发布了"
    )
    turn = await _latest_turn(w.db, w.row)
    assert turn.payload["work_triggered_by"]["children"] == [child.code]
    [woke] = await w.signals("wake")
    assert woke.source == "event" and _near(woke.occurred_at, utcnow())


async def test_a_change_to_what_was_settled_counts_from_when_he_changed_it(world: World) -> None:
    """他改了先定下的事：从他改的那一刻算，不是当初定下的时候。"""
    w = world
    child = await w.child()
    await _finish_runs(w.db, child)
    await _age(w.db, child, 100)
    child.status = "done"
    changed = service.human_event(w.db, child, w.alice, "answer", "改成乙", {})
    await w.db.flush()
    changed.created_at = utcnow() - timedelta(minutes=2)
    await w.db.flush()
    await w.forget()
    await flow.hand_back_changed(w.db, child, w.alice, "改成乙")
    [woke] = await w.signals("wake")
    assert woke.source == "child" and woke.occurred_at == changed.created_at


async def test_failing_to_tell_when_it_happened_does_not_stop_the_wake(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    child = await w.child()
    await _finish_runs(w.db, child)
    await w.forget()
    before = await w.turns()

    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(signals, "_ended", broken)
    child.status = "done"
    await w.db.flush()
    await flow.resume_parent(w.db, w.row.id, base_url="", child=child)
    await w.db.commit()
    assert await w.turns() == before + 1


async def test_quota_counts_from_the_promised_time(world: World) -> None:
    w = world
    await _finish_runs(w.db, w.row)
    await w.db.execute(update(RuntimeNode).values(heartbeat_at=utcnow()))
    due = utcnow() - timedelta(minutes=5)
    w.row.status = "waiting"
    w.row.waiting_on = {
        "kind": "retry",
        "reason": "quota",
        "resume_at": due.isoformat(),
        "tries": 1,
        "human_text": "额度用完",
    }
    await w.forget()
    assert await wakeups.tick(w.db, utcnow()) == 1
    [woke] = await w.signals("wake")
    # 额度恢复了接着做：平台自己接的，不是有新的事。
    assert (woke.source, woke.route, woke.note) == ("quota", "platform", "quota")
    assert woke.occurred_at == due


async def test_patrol_counts_from_the_time_it_was_asked_to_wake(world: World) -> None:
    w = world
    due = utcnow() + timedelta(minutes=30)
    waited = await _use(w.db, w.row, w.lead, w.turn, "wait_for", {"wake_at": due.isoformat()})
    assert waited["ok"], waited
    await _finish_runs(w.db, w.row)
    await w.forget()
    # 约好的时间在过去：把等待改早，巡检照常看现在。
    due = utcnow() - timedelta(minutes=7)
    w.row.waiting_on = {**(w.row.waiting_on or {}), "wake_at": due.isoformat()}
    await _age(w.db, w.row, 40)
    assert await patrol.tick(w.db, utcnow()) == 1
    [woke] = await w.signals("wake")
    assert woke.source == "deadline" and woke.occurred_at == due


@pytest.mark.parametrize(
    ("trigger", "by", "note", "source"),
    [
        ("chat", {"user_id": "u"}, "", "person"),
        ("approval", {}, "", "approval"),
        ("expired", {}, "", "deadline"),
        ("runtime", {}, "", "node"),
        ("subtask", {"bot_id": "b"}, "", "lead"),
        ("patrol", {"patrol": True}, "看一下", "patrol"),
        ("patrol", {"patrol": True}, patrol.OVERDUE_HEAD, "deadline"),
        ("patrol", {"patrol": True, "resumed_by": "u"}, "", "person"),
        ("resume", {"children": ["T-1"]}, "", "child"),
        ("resume", {"github": True}, "", "event"),
        # 子任务上有人说了话是人叫的；卡没送到、要安排复测，是平台因为那件子任务叫的。
        ("child_comment", {"user_id": "u"}, "", "person"),
        ("child_comment", {"child": "T-1"}, "", "child"),
        ("retest", {"child": "T-1"}, "", "child"),
        ("没见过的", {}, "", "person"),
    ],
)
def test_sources(trigger: str, by: dict[str, Any], note: str, source: str) -> None:
    assert signals.source_of(trigger, by, note) == source


# ---- 判断模型 --------------------------------------------------------------------------------


class Model:
    """两种问法各答各的；`shadow` 可以是要抛出的异常。"""

    def __init__(self, live: Any, shadow: Any = 0.0) -> None:
        self.live, self.shadow = live, shadow
        self.seen: dict[str, dict[str, Any]] = {}

    async def should_interject(self, state: dict[str, Any], *, instruction: str = "") -> Decision:
        old = instruction == patrol.JUDGE_INSTRUCTION
        assert old or instruction == judging.SHADOW_INSTRUCTION
        self.seen["live" if old else "shadow"] = state
        said = self.live if old else self.shadow
        if isinstance(said, BaseException):
            raise said
        if isinstance(said, dict):
            return Decision(**{"probability": None, "model": "m-1", "latency_ms": 12, **said})
        return Decision(probability=said, model="m-1", latency_ms=12)


@pytest.fixture
async def due(world: World) -> World:
    """到了复盘的时候：子任务在员工手里，没有卡住的迹象。"""
    child = await world.child()
    await _age(world.db, world.row, 11)
    await _age(world.db, child, 11)
    await world.forget()
    return world


@pytest.mark.parametrize(
    ("live", "shadow", "woke", "route", "note", "told"),
    [
        (0.9, 0.0, 1, "model", "yes", "no"),
        (0.1, 0.9, 0, "held", "no", "yes"),
        (0.1, 0.3, 0, "held", "no", "yes"),  # 新问法的门槛更低
        ({"error": "http_500"}, 0.0, 1, "direct", "error:http_500", "no"),
        ({"refused": True}, 0.0, 1, "direct", "refused", "no"),
        (0.1, {"refused": True}, 0, "held", "no", "refused"),
        (0.1, {"error": "ReadTimeout"}, 0, "held", "no", "error:ReadTimeout"),
        (0.1, RuntimeError("boom"), 0, "held", "no", "error:RuntimeError"),
        (0.9, RuntimeError("boom"), 1, "model", "yes", "error:RuntimeError"),
    ],
)
async def test_the_new_question_never_changes_the_decision(
    due: World, live: Any, shadow: Any, woke: int, route: str, note: str, told: str
) -> None:
    """叫不叫只看原来的问法；新问法答什么、出不出错都只是记下来。"""
    now = utcnow()
    assert await patrol.tick(due.db, now, Model(live, shadow)) == woke
    old, new = await due.signals("judge")
    assert (old.route, old.note) == (route, note)
    assert (new.route, new.note) == ("shadow", told)
    # 同一次复盘的两条配得上对。
    assert old.work_task_id == new.work_task_id == due.row.id
    assert old.occurred_at == new.occurred_at == now
    assert old.probability == (live if isinstance(live, float) else None)
    assert (old.model, old.latency_ms, old.source) == ("m-1", 12, "patrol")
    assert len(await due.signals("wake")) == woke


async def test_without_a_model_only_that_is_recorded(due: World) -> None:
    assert await patrol.tick(due.db, utcnow(), None) == 1
    [only] = await due.signals("judge")
    assert (only.route, only.note, only.probability) == ("direct", "unset", None)


async def test_a_stalled_child_skips_the_old_question(due: World) -> None:
    """看着卡住了直接叫，不问原来的；新问法照样记一条，好比较。"""
    child = await due.db.scalar(select(WorkTask).where(WorkTask.parent_id == due.row.id))
    turn = await _latest_turn(due.db, child)
    turn.status, turn.claimed_at = "running", utcnow() - timedelta(hours=1)
    turn.started_at = turn.heartbeat_at = turn.claimed_at
    due.db.add(
        WorkTaskRun(
            work_task_id=child.id,
            bot_id=due.worker.id,
            chat_task_id=turn.id,
            session_key=turn.session_key,
            trigger="subtask",
            status="running",
            started_at=turn.claimed_at,
        )
    )
    child.status = "in_progress"
    await due.db.commit()
    model = Model(0.0, 0.9)
    assert await patrol.tick(due.db, utcnow(), model) == 1
    assert set(model.seen) == {"shadow"}
    [told] = model.seen["shadow"]["children"]
    assert told["looks_stuck"] and told["turn_running"] is True
    old, new = await due.signals("judge")
    assert (old.route, old.note, old.model) == ("direct", "stalled", None)
    assert (new.route, new.note) == ("shadow", "yes")


@pytest.mark.parametrize("broken", [False, True])
async def test_a_wake_that_keeps_failing_is_not_asked_about_again(
    due: World, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    """叫不起来的（代表人停用了）巡检每 30 秒又来一遍：10 分钟里只另问一次、只记一次；账写不进去
    （`broken`）也一样。"""
    if broken:

        async def lost(*_: Any, **__: Any) -> None:
            return None

        monkeypatch.setattr(signals, "save", lost)
    db = due.db
    child = await db.scalar(select(WorkTask).where(WorkTask.parent_id == due.row.id))
    await _age(db, due.row, 40)
    await _age(db, child, 40)
    await db.execute(
        update(User).where(User.id == due.row.principal_user_id).values(status="disabled")
    )
    await db.commit()
    db.expire_all()
    await due.forget()
    asked: list[str] = []

    class Counting(Model):
        async def should_interject(
            self, state: dict[str, Any], *, instruction: str = ""
        ) -> Decision:
            asked.append(instruction)
            return await super().should_interject(state, instruction=instruction)

    now, judged = utcnow(), {}
    for i in range(10):
        later = now + timedelta(seconds=30 * i)
        assert await patrol.tick(db, later, Counting(0.9), judged) == 0
    assert asked.count(judging.SHADOW_INSTRUCTION) == 1
    assert len(await due.signals("judge")) == (0 if broken else 2)
    await patrol.tick(db, now + patrol.STEP, Counting(0.9), judged)
    assert asked.count(judging.SHADOW_INSTRUCTION) == 2
    assert len(await due.signals("judge")) == (0 if broken else 4)


async def test_the_new_question_waits_for_all_the_old_ones(world: World) -> None:
    """判断模型同时只接得下几个：原来的都问完了才问新的，也不一起挤上去。"""
    db = world.db
    for number in range(5):
        root = WorkTask(
            title=f"事 {number}",
            status="waiting",
            assignee_bot_id=world.lead.id,
            dispatcher_bot_id=world.lead.id,
            requester_user_id=world.alice.id,
            principal_user_id=world.alice.id,
            claimed_at=utcnow(),
            tracked=True,
        )
        db.add(root)
        await db.flush()
        child = WorkTask(
            title="子任务",
            status="in_progress",
            assignee_bot_id=world.worker.id,
            requester_bot_id=world.lead.id,
            parent_id=root.id,
            root_id=root.id,
        )
        db.add(child)
        await db.flush()
        root.root_id, root.waiting_on = root.id, {"kind": "task", "codes": [child.code]}
    before = utcnow() - timedelta(minutes=12)
    await db.execute(update(WorkTask).values(created_at=before, updated_at=before))
    await db.commit()
    db.expire_all()
    await world.forget()

    class Busy:
        def __init__(self) -> None:
            self.order: list[str] = []
            self.flying = self.peak = 0

        async def should_interject(self, state: Any, *, instruction: str = "") -> Decision:
            self.order.append("live" if instruction == patrol.JUDGE_INSTRUCTION else "shadow")
            self.flying += 1
            self.peak = max(self.peak, self.flying)
            await asyncio.sleep(0.01)
            self.flying -= 1
            return Decision(probability=0.1, model="m-1", latency_ms=12)

    model = Busy()
    assert await patrol.tick(db, utcnow(), model) == 0
    assert model.order == ["live"] * 5 + ["shadow"] * 5
    assert model.peak <= judging.AT_ONCE


async def test_what_people_wrote_is_neither_sent_nor_kept(due: World) -> None:
    """人写的话只说有过、什么时候，原文不发给判断模型、也不留下来；引着他的话的系统经过一样。"""
    db, row = due.db, due.row
    child = await db.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    words = "示例口令-123"
    said = [
        service.human_event(db, child, due.alice, "comment", f"alice：先用 {words}"),
        service.human_event(db, child, due.alice, "answer", f"alice回复：{words}"),
        service.add_event(
            db,
            row,
            kind="comment",
            actor_type="system",
            actor_id=None,
            human_text=f"发起人改过原消息，以这版为准：{words}",
            detail={"edited": "om_1"},
        ),
        service.add_event(
            db,
            child,
            kind="github",
            actor_type="system",
            actor_id=None,
            human_text=f"{words}（不是成员）在 PR 上留言",
            detail={"outsider": True},
        ),
    ]
    await db.flush()
    for event in said:
        event.created_at = utcnow() - timedelta(minutes=12)
    db.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=due.lead.id,
            chat_task_id=due.turn.id,
            session_key=due.turn.session_key,
            trigger="patrol",
            status="done",
            started_at=utcnow() - timedelta(minutes=30),
        )
    )
    model = Model(0.1, 0.1)
    await db.commit()
    await patrol.tick(db, utcnow(), model)
    seen = model.seen["shadow"]
    assert words not in json.dumps(seen, ensure_ascii=False)
    assert [fact["what"] for fact in seen["new_facts"]][:3] == [
        "发起人改了或撤回了原消息",
        "有人答复了",
        "有人补充了一句",
    ]
    [told] = seen["children"]
    assert told["last_action"] == {"what": "有人答复了", "minutes_ago": 12}
    for signal in await due.signals("judge"):
        assert words not in json.dumps(signal.snapshot, ensure_ascii=False)


async def test_a_failure_while_recording_does_not_change_the_decision(
    due: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(judging, "shadow_state", broken)
    assert await patrol.tick(due.db, utcnow(), Model(0.9)) == 1
    [old] = await due.signals("judge")
    assert old.note == "yes"


async def test_what_the_new_question_sees(due: World) -> None:
    db, row = due.db, due.row
    row.summary = "这是人写的一大段目标" * 200
    child = await db.scalar(select(WorkTask).where(WorkTask.parent_id == row.id))
    news = service.add_event(
        db, child, kind="ci_failed", actor_type="system", actor_id=None, human_text="检查没通过"
    )
    await db.flush()
    news.created_at = utcnow() - timedelta(minutes=12)
    db.add(
        WorkTaskRun(
            work_task_id=row.id,
            bot_id=due.lead.id,
            chat_task_id=due.turn.id,
            session_key=due.turn.session_key,
            trigger="patrol",
            status="done",
            outcome="看过了，接着等",
            started_at=utcnow() - timedelta(minutes=30),
        )
    )
    model = Model(0.1, 0.9)
    await db.commit()
    await patrol.tick(db, utcnow(), model)
    seen = model.seen["shadow"]
    assert set(seen) == {"task", "lead_last", "children", "new_facts"}
    [told] = seen["children"]
    assert told["code"] == child.code and told["turn_queued"] is True
    assert told["held_by"] == "ai" and told["last_action"]["what"] == "检查没通过"
    assert told["last_action"]["minutes_ago"] == 12
    assert {
        "task": child.code,
        "kind": "ci_failed",
        "what": "检查没通过",
        "minutes_ago": 12,
    } in seen["new_facts"]
    assert seen["lead_last"]["minutes_ago"] == 30
    assert seen["lead_last"]["said"] == "看过了，接着等"
    # 存下来的不带人写的目标，每条不超过 4KB。
    for signal in await due.signals("judge"):
        kept = json.dumps(signal.snapshot, ensure_ascii=False)
        assert signal.snapshot and "一大段目标" not in kept
        assert len(kept.encode()) <= signals.SNAPSHOT_MAX


def test_snapshot_is_cut_to_4kb() -> None:
    def size(state: dict[str, Any]) -> int:
        return len(json.dumps(signals.snapshot(state), ensure_ascii=False).encode())

    def long(n: int) -> dict[str, Any]:
        return {"children": [{"code": f"T-{i}", "what": "字" * 500} for i in range(n)]}

    assert signals.snapshot({"a": "短"}) == {"a": "短"}
    assert signals.snapshot(long(1))["children"][0]["code"] == "T-0"
    assert 0 < size(long(100)) <= signals.SNAPSHOT_MAX
    assert signals.snapshot({str(i): "字" * 50 for i in range(500)}) == {"too_long": True}


# ---- 报告 ------------------------------------------------------------------------------------


async def test_report_numbers(world: World) -> None:
    w, now = world, utcnow()
    await _finish_runs(w.db, w.row)
    w.row.status = "done"  # 名单里不要它
    await w.forget()

    async def wake(source: str, waited: int | None, *, acted: bool = False, days: int = 0) -> None:
        """`waited`：隔了多少秒才开始；空的是没开始就撤了。"""
        task = Task(
            bot_id=w.lead.id,
            kind="chat",
            session_key=f"s-{await w.turns()}",
            payload={},
            status="cancelled" if waited is None else "succeeded",
        )
        w.db.add(task)
        await w.db.flush()
        at = now - timedelta(hours=1, days=days)
        w.db.add(
            WorkTaskSignal(
                work_task_id=w.row.id,
                kind="wake",
                source=source,
                occurred_at=at,
                handled_at=at,
                chat_task_id=task.id,
                route="direct",
            )
        )
        if waited is None:
            return
        started = at + timedelta(seconds=waited)
        w.db.add(
            WorkTaskRun(
                work_task_id=w.row.id,
                bot_id=w.lead.id,
                chat_task_id=task.id,
                session_key=task.session_key,
                trigger=source,
                status="done",
                started_at=started,
                ended_at=started + timedelta(seconds=1),
            )
        )
        if acted:
            w.db.add(
                WorkTaskEvent(
                    work_task_id=w.row.id,
                    kind="subtask",
                    actor_type="bot",
                    actor_id=str(w.lead.id),
                    created_at=started,
                )
            )
        await w.db.flush()

    await w.db.execute(delete(WorkTaskEvent))
    for i in range(1, 11):
        await wake("github", i * 60, acted=i == 1)
    await wake("ci", 30)
    await wake("ci", None)
    await wake("ci", 9999, days=3)  # 不在要看的这一天里

    def judged(note: str, route: str, at: datetime) -> None:
        w.db.add(
            WorkTaskSignal(
                work_task_id=w.row.id,
                kind="judge",
                source="patrol",
                occurred_at=at,
                handled_at=now,
                route=route,
                note=note,
            )
        )

    pairs = [("yes", "no"), ("no", "yes"), ("no", "no"), ("stalled", "yes"), ("refused", "yes")]
    for i, (old, new) in enumerate([*pairs, ("no", "error:http_500")]):
        judged(old, "direct", now - timedelta(minutes=i))
        judged(new, "shadow", now - timedelta(minutes=i))
    judged("unset", "direct", now - timedelta(minutes=30))
    w.db.add(
        WorkTaskSignal(
            work_task_id=w.row.id, kind="stuck", source="check", occurred_at=now, note="no_card"
        )
    )
    left = WorkTask(
        title="没人管的",
        status="in_progress",
        assignee_bot_id=w.worker.id,
        requester_user_id=w.alice.id,
        claimed_at=now - timedelta(hours=1),
        updated_at=now - timedelta(hours=1),
    )
    w.db.add(left)
    await w.db.commit()

    out = await signal_report.report(w.db, now, 1)
    github, ci = out["wakes"]
    assert (github["source"], github["count"]) == ("github", 10)
    assert (github["median"], github["p90"], github["longest"]) == (330.0, 540.0, 600.0)
    assert (ci["count"], ci["never_started"], ci["longest"]) == (1, 1, 30.0)
    assert [item["seconds"] for item in out["slowest"]] == [600, 540, 480, 420, 360]
    assert out["slowest"][0]["code"] == w.row.code
    assert [(r["reason"], r["count"]) for r in out["nobody"]["by_reason"]] == [("no_card", 1)]
    assert [(r["code"], r["reason"]) for r in out["nobody"]["current"]] == [(left.code, "nobody")]
    judge = out["judge"]
    assert judge["live"] == {
        "asked": 5,
        "yes": 1,
        "failed": 1,
        "failure_rate": 0.2,
        "unset": 1,
        "stalled": 1,
    }
    assert (judge["shadow"]["asked"], judge["shadow"]["failed"]) == (6, 1)
    assert (judge["compared"], judge["only_live_yes"], judge["only_shadow_yes"]) == (4, 1, 1)
    assert out["idle"] == {"turns": 11, "idle": 10, "rate": 0.909}
    assert (await signal_report.report(w.db, now, 7))["wakes"][1]["longest"] == 9999


async def test_report_with_nothing_recorded(db_session: Any) -> None:
    out = await signal_report.report(db_session, utcnow(), 1)
    assert out["wakes"] == out["slowest"] == out["nobody"]["current"] == []
    assert out["judge"]["live"]["failure_rate"] is None and out["idle"]["rate"] is None
