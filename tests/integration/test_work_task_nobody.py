"""没人管的事：正常在等的一种都不能误报；真没人管的连着两次都看到才记一条，不补叫。"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, event, func, select, update
from structlog.testing import capture_logs

from coreman.core.bus import tasks
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    CredentialRequest,
    InteractionState,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
    WorkTaskFeishuGrant,
    WorkTaskRun,
    WorkTaskSignal,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import cards, execute, flow, nobody, results, service
from coreman.runtime.worker.chat import work
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_handover import _hand_over, _step
from tests.integration.test_work_task_patrol import _finish_runs, _use

LONG = timedelta(hours=1)


@dataclass
class World:
    db: Any
    now: datetime
    lead: Bot
    worker: Bot
    alice: User
    bob: User
    turn: Task

    async def task(self, **values: Any) -> WorkTask:
        """AI 员工手里的一件顶层的事，一小时没人动过。"""
        given: dict[str, Any] = {
            "title": "核对退货单",
            "status": "waiting",
            "assignee_bot_id": self.worker.id,
            "requester_user_id": self.alice.id,
            "principal_user_id": self.alice.id,
            "claimed_at": self.now - LONG,
            "updated_at": self.now - LONG,
            **values,
        }
        row = WorkTask(**given)
        self.db.add(row)
        await self.db.flush()
        if row.root_id is None:
            row.root_id = row.id
            await self.db.flush()
        return row

    async def turn_of(self, row: WorkTask, status: str = "succeeded", **values: Any) -> Task:
        """它跑过（或正在跑、在排队）的一轮。"""
        turn = await tasks.enqueue(
            self.db,
            tasks.NewTask(
                bot_id=row.assignee_bot_id,
                kind="chat",
                user_id=self.alice.id,
                session_key=f"work:{row.code}",
                payload=values.pop("payload", {}),
            ),
        )
        assert turn is not None
        turn.status = status
        for key, value in values.items():
            setattr(turn, key, value)
        if status != "queued":
            self.db.add(
                WorkTaskRun(
                    work_task_id=row.id,
                    bot_id=row.assignee_bot_id,
                    chat_task_id=turn.id,
                    session_key=turn.session_key,
                    trigger="chat",
                    status="done" if status == "succeeded" else "running",
                )
            )
        await self.db.flush()
        return turn

    async def outbox(self, key: str, status: str = "sent", **payload: Any) -> OutboxItem:
        item = OutboxItem(
            bot_id=self.lead.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target={},
            payload=payload,
            status=status,
        )
        self.db.add(item)
        await self.db.flush()
        return item

    def ask(self, kind: str = "handle", **values: Any) -> dict[str, Any]:
        made = service.make_ask(
            kind=kind, to_user_id=self.bob.id, question="文案用哪一版？", options=[]
        )
        return {**made, "created_at": (self.now - LONG).isoformat(), **values}

    async def reasons(self, now: datetime | None = None) -> dict[str, str]:
        await self.db.flush()
        return {left.code: left.reason for left in await nobody.find(self.db, now or self.now)}


@pytest.fixture
async def world(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> World:
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    # 建群带出来的那件事不看：下面的都自己造。
    row.status = "done"
    await _finish_runs(db_session, row)
    return World(db_session, utcnow(), lead, staff[0], alice, bob, turn)


HUMAN = {"kind": "human", "human_text": "等他回话"}


async def _running(w: World) -> None:
    row = await w.task(status="in_progress")
    await w.turn_of(row, "running", heartbeat_at=w.now - timedelta(seconds=20))


async def _long_running(w: World) -> None:
    """跑了几个小时，心跳还在：时间长不算没人管。"""
    row = await w.task(status="in_progress")
    await w.turn_of(row, "running", started_at=w.now - 5 * LONG, heartbeat_at=w.now)


async def _running_in_a_chat(w: World) -> None:
    """有人在对话里直接叫它做，那一轮不在任务会话里。"""
    row = await w.task(status="in_progress")
    turn = await w.turn_of(row, "running", heartbeat_at=w.now)
    turn.session_key = "chat-1"


async def _queued(w: World) -> None:
    row = await w.task(waiting_on={"kind": "queue"})
    await w.turn_of(row, "queued", run_after=w.now - timedelta(minutes=3))


async def _postponed(w: World) -> None:
    """等额度的一轮放回队列，约了几小时以后。"""
    row = await w.task(waiting_on={"kind": "queue"})
    await w.turn_of(row, "queued", run_after=w.now + 3 * LONG, payload={"work_redo": "true"})


async def _background(w: World) -> None:
    row = await w.task(status="in_progress")
    turn = await w.turn_of(row)
    w.db.add(
        BackgroundRun(
            bot_id=w.worker.id,
            session_key=f"work:{row.code}",
            relay_session_id=uuid.uuid4(),
            origin_task_id=turn.id,
            owner_platform_user_id="alice",
            platform="feishu",
            chat_id="c",
            chat_type="single",
            deadline=w.now + LONG,
        )
    )


async def _just_moved(w: World) -> None:
    await w.task(status="in_progress", updated_at=w.now - timedelta(seconds=90))


async def _paused(w: World) -> None:
    root = await w.task(waiting_on={"kind": "paused"})
    # 整件事暂停了，下面的跟着停。
    await w.task(status="in_progress", parent_id=root.id, root_id=root.id)


async def _shipping(w: World) -> None:
    """平台正在替人合并：问合并的那一件，和不在等它的牵头的事，都不算没人管。"""
    root = await w.task(status="in_progress", assignee_bot_id=w.lead.id)
    await w.task(
        waiting_on={"kind": "ship", "state": "merging", "queued_at": w.now.isoformat()},
        parent_id=root.id,
        root_id=root.id,
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
    )


async def _shipping_waits_for_him(w: World) -> None:
    """替他合并时停下等他填令牌：在他手里，多久都不算平台卡住。"""
    since = (w.now - timedelta(days=5)).isoformat()
    await w.task(
        waiting_on={"kind": "ship", "state": "token", "queued_at": since},
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
    )


async def _to_be_started(w: World) -> None:
    await w.task(status="todo", claimed_at=None)
    await w.task(status="todo", claimed_at=None, assignee_bot_id=None)


async def _in_a_persons_hands(w: World) -> None:
    await w.task(status="in_progress", assignee_bot_id=None, assignee_user_id=w.bob.id)


async def _private_card(w: World) -> None:
    ask = w.ask()
    row = await w.task(ask=ask, waiting_on=HUMAN)
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}", _feishu_message_id="om_1")


async def _card_on_its_way(w: World) -> None:
    ask = w.ask()
    row = await w.task(ask=ask, waiting_on=HUMAN)
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}", "pending")


async def _group_card(w: World) -> None:
    """问题画在群里的进展卡上：后来又原地更新过，看最新的那次。"""
    root = await w.task(status="waiting", waiting_on={"kind": "task", "codes": []})
    ask = w.ask("accept")
    child = await w.task(
        status="todo",
        claimed_at=None,
        parent_id=root.id,
        root_id=root.id,
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
        ask=ask,
    )
    root.waiting_on = {"kind": "task", "codes": [child.code]}
    key = f"work-task:{root.id}:progress"
    await w.outbox(key, _progress={"attn": []})
    await w.outbox(f"{key}:u:1", _progress={"attn": [f"ask:{ask['id']}"]})


async def _in_review(w: World) -> None:
    ask = w.ask("review")
    row = await w.task(status="review", waiting_on=None, ask=ask)
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}")


async def _old_card(w: World) -> None:
    """卡发出去 8 天了：出站记录已经清掉，查不到不等于没发。"""
    old = (w.now - timedelta(days=8)).isoformat()
    await w.task(ask=w.ask(created_at=old), waiting_on=HUMAN)


async def _told_in_the_group(w: World) -> None:
    """没有问题要他点，进展卡上点了他的名、写着在群里回复。"""
    row = await w.task(
        waiting_on=HUMAN,
        dispatcher_bot_id=w.lead.id,
        platform="feishu",
        chat_id="oc_1",
        tracked=True,
    )
    await w.outbox(f"work-task:{row.id}:progress", _progress={"attn": ["wait:等他回话"]})


async def _told_in_the_chat(w: World) -> None:
    """直接派给员工的事停下等人：那一轮的回复就发在他的对话里。"""
    row = await w.task(waiting_on=HUMAN)
    await w.turn_of(row, payload={"work_silent": False})


async def _told_in_the_group_long_ago(w: World) -> None:
    """群里等他回话 8 天，出站记录清掉了；其间任务上又记过一笔，看着像刚停下的。"""
    await w.task(
        waiting_on=HUMAN,
        dispatcher_bot_id=w.lead.id,
        platform="feishu",
        chat_id="oc_1",
        tracked=True,
    )


async def _stopped_subtask(w: World) -> None:
    """员工拆出来的子任务卡住了：算有了结果，交给上级安排，它自己不算没人管。"""
    parent = await w.task(status="in_progress")
    await w.turn_of(parent, "running", heartbeat_at=w.now)
    await w.task(
        waiting_on=HUMAN, parent_id=parent.id, root_id=parent.id, requester_bot_id=w.lead.id
    )


async def _write_card(w: World) -> None:
    row = await w.task(waiting_on={**HUMAN, "write_card": True})
    turn = await w.turn_of(row, payload={"work_silent": True})
    w.db.add(
        InteractionState(
            bot_id=w.worker.id,
            kind="systems_write",
            scope_key=str(turn.id),
            state={},
            expires_at=w.now + LONG,
        )
    )


async def _credential_form(w: World) -> None:
    row = await w.task(waiting_on={**HUMAN, "credential": {"keys": ["TOKEN"]}})
    turn = await w.turn_of(row, payload={"work_silent": True})
    w.db.add(
        CredentialRequest(
            bot_id=w.worker.id,
            user_id=w.bob.id,
            origin_kind="chat",
            origin_task_id=turn.id,
            origin_chat_id="c",
            origin_chat_type="single",
            expires_at=w.now + LONG,
        )
    )


async def _feishu_grant(w: World) -> None:
    row = await w.task(waiting_on=None, status="in_progress")
    grant = WorkTaskFeishuGrant(
        root_id=row.id,
        work_task_id=row.id,
        bot_id=w.worker.id,
        user_id=w.bob.id,
        chat_id="c",
        expires_at=w.now + LONG,
    )
    w.db.add(grant)
    await w.db.flush()
    row.status = "waiting"
    row.waiting_on = {"kind": "feishu_grant", "grant_id": str(grant.id)}


async def _child_with_a_card(w: World) -> None:
    """等的几件都停下等人了，但人手里的卡、表单还能办：办完还会有结果。"""
    for given in (_write_card, _credential_form):
        await given(w)
    children = list(await w.db.scalars(select(WorkTask).where(WorkTask.status == "waiting")))
    ask = w.ask("accept")
    children.append(
        await w.task(waiting_on=HUMAN, ask=ask, assignee_bot_id=None, assignee_user_id=w.bob.id)
    )
    await w.outbox(f"work-task:{children[-1].id}:ask:{ask['id']}")
    for child in children:
        root = await w.task(waiting_on={"kind": "task", "codes": [child.code]})
        child.parent_id, child.root_id = root.id, root.id
        child.requester_bot_id = w.lead.id


async def _runtime(w: World) -> None:
    await w.task(waiting_on={**HUMAN, "auto": {"on": "runtime", "at": w.now.isoformat()}})


async def _ci(w: World) -> None:
    since = (w.now - timedelta(minutes=80)).isoformat()
    await w.task(waiting_on={"kind": "ci", "ci": {"pr_url": "u", "since": since}})


async def _merge_card(w: World) -> None:
    """等检查过了自动发合并卡：没有时限。"""
    since = (w.now - 9 * LONG).isoformat()
    ci = {"pr_url": "u", "since": since, "card": "x"}
    await w.task(waiting_on={"kind": "ci", "ci": ci})


async def _quota(w: World) -> None:
    at = (w.now + 2 * LONG).isoformat()
    await w.task(waiting_on={"kind": "retry", "reason": "quota", "resume_at": at})


async def _node(w: World) -> None:
    at = (w.now - 7 * LONG).isoformat()
    await w.task(waiting_on={"kind": "retry", "reason": "offline", "at": at, "node_id": "n"})


async def _approval(w: World) -> None:
    at = (w.now + timedelta(minutes=5)).isoformat()
    await w.task(waiting_on={"kind": "approval", "approval": {"what": "发票", "next_at": at}})


async def _wake_at(w: World) -> None:
    at = (w.now + 20 * LONG).isoformat()
    await w.task(waiting_on={"kind": "task", "codes": [], "wake_at": at})


async def _events(w: World) -> None:
    event = {"key": "k", "what": "web 发布到测试环境", "since": w.now.isoformat()}
    await w.task(waiting_on={"kind": "task", "codes": [], "events": [event]})


async def _children(w: World) -> None:
    """等两件，一件停了、一件在跑：还会有结果。"""
    root = await w.task()
    going = await w.task(status="in_progress", parent_id=root.id, root_id=root.id)
    await w.turn_of(going, "running", heartbeat_at=w.now)
    done = await w.task(status="done", parent_id=root.id, root_id=root.id)
    root.waiting_on = {"kind": "task", "codes": [going.code, done.code]}


async def _github_news(w: World) -> None:
    """GitHub 有动静、刚才没叫起来，过一会儿再叫。"""
    wake = {"at": w.now.isoformat(), "note": "合并了", "tries": 1, "next": w.now.isoformat()}
    await w.task(status="in_progress", delivery={"github_wake": [wake]})


async def _record(w: World) -> None:
    """自动记下的，跟着原处走；上级关了还开着的，不再找人。"""
    await w.task(waiting_on={"kind": "external"}, origin_ref="chat:9")
    closed = await w.task(status="done")
    await w.task(status="in_progress", parent_id=closed.id, root_id=closed.id)


async def _handed_to_a_colleague(w: World) -> None:
    """整件事转给同事，等他接：卡在他手里。下面没结束的照旧在做。"""
    ask = w.ask("accept")
    root = await w.task(
        status="todo",
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
        ask=ask,
        waiting_on=None,
        delivery={"held_events": [{"key": "k", "what": "发布", "since": w.now.isoformat()}]},
    )
    await w.outbox(f"work-task:{root.id}:ask:{ask['id']}")
    step = await w.task(status="in_progress", parent_id=root.id, root_id=root.id)
    await w.turn_of(step, "running", heartbeat_at=w.now)


async def _kept_for_himself(w: World) -> None:
    """群里的事他说自己做：进展卡上留着「已完成」，不为它点他的名。下面停下的那件私聊告诉过他。"""
    root = await w.task(
        status="in_progress",
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
        ask=w.ask("accept", own=True),
        waiting_on=None,
        dispatcher_bot_id=w.lead.id,
        platform="feishu",
        chat_id="oc_1",
        tracked=True,
    )
    await w.outbox(f"work-task:{root.id}:progress", _progress={"attn": []})
    await w.task(waiting_on=HUMAN, parent_id=root.id, root_id=root.id, requester_bot_id=w.lead.id)


async def _paused_in_a_persons_hands(w: World) -> None:
    """由人负责的事也能暂停：他的卡、原来的状态收着，下面的跟着停。"""
    root = await w.task(
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
        ask=w.ask("accept", own=True),
        waiting_on={"kind": "paused", "held": {"status": "in_progress", "waiting_on": None}},
    )
    await w.task(status="in_progress", parent_id=root.id, root_id=root.id)


async def _writing(w: World) -> None:
    """平台在替它写测试系统，没有人要点；这一批写了几个小时也还在写。"""
    waiting = {"kind": "writes", "human_text": "平台正在执行一批写操作", "write_card": True}
    row = await w.task(waiting_on=waiting)
    turn = await w.turn_of(row, payload={"work_silent": True, "work_task_id": row.id})
    w.db.add(
        InteractionState(
            bot_id=w.worker.id,
            kind="systems_batch",
            scope_key=str(turn.id),
            status="submitted",
            state={"direct": True, "origin_task_id": turn.id, "started_at": w.now.isoformat()},
            updated_at=w.now - 3 * LONG,
        )
    )


async def _card_sent_again(w: World) -> None:
    """执行员工对他不可见，卡由调度员补发了一次。"""
    ask = w.ask()
    row = await w.task(ask=ask, waiting_on=HUMAN)
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}", "failed")
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}:resent")


async def _retest(w: World) -> None:
    """点了同意，平台在等测试环境的复测：合并问题、复测的那件、等它的牵头的事都有着落。"""
    root = await w.task(assignee_bot_id=w.lead.id)
    question = await w.task(
        code=f"{root.code}-Q1",
        waiting_on={"kind": "ship", "state": "retest", "queued_at": w.now.isoformat()},
        parent_id=root.id,
        root_id=root.id,
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
    )
    root.waiting_on = {"kind": "task", "codes": [question.code], "wake_on": "any"}
    await w.task(
        waiting_on=HUMAN, parent_id=question.id, root_id=root.id, requester_bot_id=w.lead.id
    )


async def _shipping_again_after_a_long_pause(w: World) -> None:
    """合并排着队时整件事停了五天，十分钟前才继续：停着的时间不算平台没做。"""
    root = await w.task(status="in_progress", assignee_bot_id=w.lead.id)
    await w.task(
        waiting_on={
            "kind": "ship",
            "state": "queued",
            "queued_at": (w.now - timedelta(days=5)).isoformat(),
        },
        parent_id=root.id,
        root_id=root.id,
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
    )
    went_on = service.human_event(w.db, root, w.alice, "comment", "继续推进", {"paused": False})
    await w.db.flush()
    went_on.created_at = w.now - timedelta(minutes=10)


async def _numbered_question(w: World) -> None:
    """问人的问题编号是 T-n-Qn，和子任务一样算在等的里面。"""
    root = await w.task(assignee_bot_id=w.lead.id)
    ask = w.ask()
    question = await w.task(
        code=f"{root.code}-Q1",
        status="todo",
        claimed_at=None,
        brief="[问题]\n用哪一版",
        parent_id=root.id,
        root_id=root.id,
        assignee_bot_id=None,
        assignee_user_id=w.bob.id,
        ask=ask,
    )
    await w.outbox(f"work-task:{question.id}:ask:{ask['id']}")
    root.waiting_on = {"kind": "task", "codes": [question.code], "wake_on": "any"}


async def _set_aside_for_an_approval(w: World) -> None:
    """停下等他批准，原来在等的先收着：过了时限也不急，他点了再接着等。"""
    ask = w.ask("approve", holds=True)
    kept = {"kind": "ci", "ci": {"pr_url": "u", "since": (w.now - 9 * LONG).isoformat()}}
    row = await w.task(ask=ask, waiting_on={**HUMAN, "kept": kept})
    await w.outbox(f"work-task:{row.id}:ask:{ask['id']}")


async def _results_kept_for_the_next_turn(w: World) -> None:
    """跑着的时候又有结果、有人补了话，存着等这一轮收尾一起交。"""
    row = await w.task(
        status="in_progress",
        delivery={"unseen_children": ["T-1"], "hand_now": True},
    )
    await w.turn_of(row, "running", heartbeat_at=w.now)


FINE: list[Callable[[World], Awaitable[None]]] = [
    _running,
    _long_running,
    _running_in_a_chat,
    _queued,
    _postponed,
    _background,
    _just_moved,
    _paused,
    _shipping,
    _shipping_waits_for_him,
    _to_be_started,
    _in_a_persons_hands,
    _private_card,
    _card_on_its_way,
    _group_card,
    _in_review,
    _old_card,
    _told_in_the_group,
    _told_in_the_group_long_ago,
    _told_in_the_chat,
    _stopped_subtask,
    _write_card,
    _credential_form,
    _feishu_grant,
    _child_with_a_card,
    _runtime,
    _ci,
    _merge_card,
    _quota,
    _node,
    _approval,
    _wake_at,
    _events,
    _children,
    _github_news,
    _record,
    _handed_to_a_colleague,
    _kept_for_himself,
    _paused_in_a_persons_hands,
    _writing,
    _card_sent_again,
    _retest,
    _shipping_again_after_a_long_pause,
    _numbered_question,
    _set_aside_for_an_approval,
    _results_kept_for_the_next_turn,
]


@pytest.mark.parametrize("given", FINE, ids=lambda f: f.__name__.lstrip("_"))
async def test_no_false_alarm(world: World, given: Callable[[World], Awaitable[None]]) -> None:
    await given(world)
    assert await world.reasons() == {}


async def test_each_kind_of_nobody(world: World) -> None:
    w, ago = world, (world.now - LONG).isoformat()
    expect: dict[str, str] = {}

    async def left(reason: str, **values: Any) -> WorkTask:
        row = await w.task(**values)
        expect[row.code] = reason
        return row

    await left("nobody", status="in_progress")
    await left("nobody", status="todo")
    await left("no_turn", waiting_on={"kind": "queue"})
    lost = await left("turn_lost", status="in_progress")
    await w.turn_of(lost, "running", heartbeat_at=w.now - timedelta(minutes=20))
    slow = await left("queued_long", waiting_on={"kind": "queue"})
    await w.turn_of(slow, "queued", run_after=w.now - timedelta(minutes=45))
    await left("no_card", ask=w.ask(), waiting_on=HUMAN)
    failed = w.ask()
    row = await left("no_card", ask=failed, waiting_on=HUMAN)
    await w.outbox(f"work-task:{row.id}:ask:{failed['id']}", "failed")
    silent = await left("no_card", waiting_on=HUMAN)
    await w.turn_of(silent, payload={"work_silent": True})
    gone = User(login_name="gone", display_name="gone", status="disabled")
    w.db.add(gone)
    await w.db.flush()
    await left("asked_inactive", ask=w.ask(to_user_id=str(gone.id)), waiting_on=HUMAN)
    await left("write_card_gone", waiting_on={**HUMAN, "write_card": True})
    await left("credential_gone", waiting_on={**HUMAN, "credential": {"keys": []}})
    await left("writes_gone", waiting_on={"kind": "writes", "write_card": True})
    # 整件事由人负责，他却已经停用；转给同事等他接，卡没发出去；调度员补发也没送到。
    held = {"assignee_bot_id": None, "assignee_user_id": gone.id}
    own = w.ask("accept", to_user_id=str(gone.id), own=True)
    await left("asked_inactive", status="in_progress", ask=own, **held)
    held = {"assignee_bot_id": None, "assignee_user_id": w.bob.id}
    await left("no_card", status="todo", ask=w.ask("accept"), dispatcher_bot_id=w.lead.id, **held)
    # 任务页上直接派给同事的，没有能给他发卡的飞书员工。
    await left("no_channel", status="todo", ask=w.ask("accept"), **held)
    unsent = w.ask()
    row = await left("no_card", ask=unsent, waiting_on=HUMAN)
    for tail in ("", ":resent"):
        await w.outbox(f"work-task:{row.id}:ask:{unsent['id']}{tail}", "failed")
    await left("grant_gone", waiting_on={"kind": "feishu_grant", "grant_id": str(uuid.uuid4())})
    late = (w.now - timedelta(hours=2)).isoformat()
    await left("ci_overdue", waiting_on={"kind": "ci", "ci": {"pr_url": "u", "since": late}})
    await left("retry_overdue", waiting_on={"kind": "retry", "resume_at": ago})
    await left("approval_overdue", waiting_on={"kind": "approval", "approval": {"next_at": ago}})
    await left("wake_overdue", waiting_on={"kind": "task", "codes": [], "wake_at": ago})
    # 平台自己有时限（合并最多重试一天、等节点最多六小时），远远超过了还停着就是平台没管到。
    days = (w.now - timedelta(days=4)).isoformat()
    await left("ship_overdue", waiting_on={"kind": "ship", "queued_at": days})
    # 停过一阵，四天前就继续了。
    row = await left("ship_overdue", waiting_on={"kind": "ship", "queued_at": days})
    went_on = service.human_event(w.db, row, w.alice, "comment", "继续推进", {"paused": False})
    await w.db.flush()
    went_on.created_at, row.updated_at = w.now - timedelta(days=4), w.now - LONG
    await left("node_overdue", waiting_on={"kind": "retry", "reason": "offline", "at": days})
    in_group = await left(
        "no_card",
        waiting_on=HUMAN,
        dispatcher_bot_id=w.lead.id,
        platform="feishu",
        chat_id="oc_1",
        tracked=True,
    )
    await w.outbox(f"work-task:{in_group.id}:progress", _progress={"attn": ["wait:等他回话"]})
    # 之后更新过、上面没有这句了；换下来的那张只剩一句话，不算进展卡。
    await w.outbox(f"work-task:{in_group.id}:progress:u:1", _progress={"attn": []})
    await w.outbox(f"work-task:{in_group.id}:progress:stub:1", _progress_stub=True)
    done = await left("children_done")
    child = await w.task(status="done", parent_id=done.id, root_id=done.id)
    done.waiting_on = {"kind": "task", "codes": [child.code]}
    stuck = await left("children_stuck")
    child = await left("nobody", status="in_progress", parent_id=stuck.id, root_id=stuck.id)
    stuck.waiting_on = {"kind": "task", "codes": [child.code]}
    # 等的那件停下了、没有谁手里有卡：要上级安排，不会自己有结果。
    done = await left("children_done")
    child = await w.task(
        waiting_on=HUMAN, parent_id=done.id, root_id=done.id, requester_bot_id=w.lead.id
    )
    done.waiting_on = {"kind": "task", "codes": [child.code]}
    # 他手里本来有卡，后来不能点了。
    stuck = await left("children_stuck")
    child = await left(
        "no_card", ask=w.ask(), waiting_on=HUMAN, parent_id=stuck.id, root_id=stuck.id
    )
    stuck.waiting_on = {"kind": "task", "codes": [child.code]}

    assert await w.reasons() == expect
    assert set(expect.values()) == set(nobody.REASONS)


async def test_a_question_really_asked_in_the_group_is_not_nobody(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """走真的问人：卡画在群里的进展卡上，认得出；卡没发出去就认得出是没有卡。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    asked = await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {
            "question": "文案用哪一版？",
            "context": "两版都行",
            "must": "unsure",
            "to_user_id": str(bob.id),
        },
    )
    assert asked.get("code"), asked
    assert (await _use(db_session, row, lead, turn, "wait_for", {}))["ok"]
    await _finish_runs(db_session, row)
    later = utcnow() + LONG
    assert await nobody.find(db_session, later) == []

    await db_session.execute(update(OutboxItem).values(status="failed"))
    found = {left.code: left.reason for left in await nobody.find(db_session, later)}
    assert found == {row.code: "children_stuck", asked["code"]: "no_card"}


@pytest.mark.parametrize("to_himself", [True, False])
async def test_a_task_handed_over_to_a_person_is_not_nobody(
    db_session: Any, monkeypatch: pytest.MonkeyPatch, to_himself: bool
) -> None:
    """走真的转交：整件事由他负责，没结束的子任务照旧做。他停用了，或卡没发到他手里，才算没人管。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    step = await _step(db_session, row, lead, turn, staff[0])
    to = alice if to_himself else bob
    await _hand_over(db_session, row, alice, to, mode="whole", children="keep")
    assert row.assignee_bot_id is None and row.assignee_user_id == to.id
    later = utcnow() + timedelta(minutes=10)
    assert await nobody.find(db_session, later) == []

    # 子任务停下来等人：私聊告诉他了，仍在他手里。
    await _finish_runs(db_session, step)
    before = step.status
    service.stuck(step, "缺测试账号", handler=None, candidates=[])
    await flow.settle(
        db_session, step, before_ask=None, before_status=before, actor_id=None, base_url=BASE
    )
    assert await nobody.find(db_session, later) == []

    if not to_himself:
        await db_session.execute(update(OutboxItem).values(status="failed"))
        found = {left.code: left.reason for left in await nobody.find(db_session, later)}
        assert found[row.code] == "no_card"
    to.status = "disabled"
    await db_session.flush()
    found = {left.code: left.reason for left in await nobody.find(db_session, later)}
    assert found[row.code] == "asked_inactive"


async def test_an_approval_card_sent_privately_is_not_nobody(world: World) -> None:
    """走真的发卡：不在群里的事，批准卡私聊发给他。"""
    row = await world.task()
    service.ask_approve(row, world.bob.id, "删掉测试数据")
    await cards.sync(
        world.db, row, before_ask=None, before_status="waiting", actor_id=None, base_url=BASE
    )
    assert row.ask is not None
    row.updated_at = world.now - LONG
    assert await world.reasons() == {}
    await world.db.execute(update(OutboxItem).values(status="skipped"))
    assert await world.reasons() == {row.code: "no_card"}


async def test_a_colleague_who_answered_later_still_holds_his_card(
    db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """他在卡上写「下午给你」，牵头的看过、没另作安排：等的还是他，卡也还能点。"""
    lead, cipher, alice, bob, staff, turn, fake, row = await _group(db_session, monkeypatch)
    made = await _use(
        db_session,
        row,
        lead,
        turn,
        "create_task",
        {
            "title": "提供样本",
            "brief": "脱敏字段",
            "assignee": {"type": "human", "id": str(bob.id)},
            "human_only": "要他本人联系",
            "human_reason": "account",
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    before = child.ask
    await execute.answer(
        db_session,
        child,
        bob,
        ask_id=child.ask["id"],
        option="other",
        text="下午给你",
        channel="feishu",
    )
    await db_session.flush()
    await flow.settle(
        db_session, child, before_ask=before, before_status="todo", actor_id=bob.id, base_url=BASE
    )
    await _finish_runs(db_session, row)
    results.forget(row, [child.code])  # 交给它看过了
    row.status, row.waiting_on = "in_progress", None
    await work._lead_continues(db_session, row, None, "先等他", utcnow(), BASE)
    await _finish_runs(db_session, row)
    assert row.waiting_on["codes"] == [child.code] and flow.settled(child)
    later = utcnow() + timedelta(minutes=5)
    assert await nobody.find(db_session, later) == []

    await db_session.execute(update(OutboxItem).values(status="failed"))
    found = {left.code: left.reason for left in await nobody.find(db_session, later)}
    assert found == {row.code: "children_stuck", child.code: "no_card"}


@pytest.mark.parametrize("ref", ["bot_help:9", "human_help:9"])
async def test_waiting_for_help_recorded_automatically(world: World, ref: str) -> None:
    """在任务会话里找人帮忙，账本把求助记成它的子任务：等回复几小时是正常的。"""
    w = world
    row = await w.task(status="in_progress")
    turn = await w.turn_of(row, "running", heartbeat_at=w.now)
    help_row = await w.task(
        status="in_progress",
        parent_id=row.id,
        root_id=row.id,
        origin_ref=ref,
        requester_bot_id=w.worker.id,
        assignee_bot_id=w.lead.id,
    )
    await w.db.commit()
    assert (await _use(w.db, row, w.worker, turn, "wait_for", {}))["ok"]
    assert row.waiting_on["codes"] == [help_row.code]
    turn.status = "succeeded"
    row.updated_at = w.now - LONG
    assert await w.reasons() == {}

    help_row.status = "done"
    assert await w.reasons() == {row.code: "children_done"}


async def test_the_outbox_is_read_once_for_all_groups(world: World, db_engine: Any) -> None:
    """进展卡在出站表里没有索引可用，一遍只扫一次，和等人的事有几件无关。"""
    w = world
    for _ in range(3):
        root = await w.task(
            waiting_on=HUMAN,
            dispatcher_bot_id=w.lead.id,
            platform="feishu",
            chat_id="oc_1",
            tracked=True,
        )
        await w.outbox(f"work-task:{root.id}:progress", _progress={"attn": ["wait:等他回话"]})
    seen: list[str] = []

    def note(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        seen.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", note)
    try:
        assert await w.reasons() == {}
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", note)
    assert sum("FROM outbox" in statement for statement in seen) == 1


async def _signals(w: World) -> list[WorkTaskSignal]:
    return list(await w.db.scalars(select(WorkTaskSignal).where(WorkTaskSignal.kind == "stuck")))


async def test_only_twice_in_a_row_counts_and_once_a_day(world: World) -> None:
    w, watch = world, nobody.Watch()
    row = await w.task(status="in_progress")
    before = await w.db.scalar(select(func.count()).select_from(WorkTaskEvent))
    turns = await w.db.scalar(select(func.count()).select_from(Task))
    now = w.now
    assert await nobody.tick(w.db, now, watch) == 0
    # 没到 5 分钟不再看。
    assert await nobody.tick(w.db, now + timedelta(minutes=4), watch) == 0
    with capture_logs() as logs:
        assert await nobody.tick(w.db, now + timedelta(minutes=5), watch) == 1
    [said] = [log for log in logs if log["event"] == "work_task_nobody"]
    assert (said["code"], said["reason"], said["log_level"]) == (row.code, "nobody", "warning")
    [signal] = await _signals(w)
    assert (signal.kind, signal.note, signal.work_task_id) == ("stuck", "nobody", row.id)
    assert signal.occurred_at == now and signal.snapshot["status"] == "in_progress"

    # 同一个原因一天只记一次；看护换了一台，从头数，也不重记。
    assert await nobody.tick(w.db, now + timedelta(minutes=10), watch) == 0
    other = nobody.Watch()
    assert await nobody.tick(w.db, now + timedelta(hours=1), other) == 0
    assert await nobody.tick(w.db, now + timedelta(hours=1, minutes=5), other) == 0
    assert await nobody.tick(w.db, now + timedelta(hours=25), other) == 1

    # 只记录，不补叫、不写经过。
    assert await w.db.scalar(select(func.count()).select_from(WorkTaskEvent)) == before
    assert await w.db.scalar(select(func.count()).select_from(Task)) == turns


async def test_a_new_reason_starts_over(world: World) -> None:
    w, watch = world, nobody.Watch()
    row = await w.task(status="in_progress")
    assert await nobody.tick(w.db, w.now, watch) == 0
    row.status, row.waiting_on = "waiting", {"kind": "queue"}
    assert await nobody.tick(w.db, w.now + timedelta(minutes=5), watch) == 0
    assert await nobody.tick(w.db, w.now + timedelta(minutes=10), watch) == 1
    [signal] = await _signals(w)
    assert signal.note == "no_turn"


async def test_someone_we_cannot_send_a_card_to_is_no_alarm(world: World) -> None:
    """他没有飞书身份，本来就只能在任务页上处理：只记一条，不告警；等着他的上级也不算没人管。"""
    w, watch = world, nobody.Watch()
    await w.db.execute(delete(UserIdentity).where(UserIdentity.user_id == w.bob.id))
    parent = await w.task()
    child = await w.task(ask=w.ask(), waiting_on=HUMAN, parent_id=parent.id, root_id=parent.id)
    parent.waiting_on = {"kind": "task", "codes": [child.code]}
    assert await w.reasons() == {child.code: "no_channel"}
    with capture_logs() as logs:
        await nobody.tick(w.db, w.now, watch)
        assert await nobody.tick(w.db, w.now + timedelta(minutes=5), watch) == 1
    assert not [log for log in logs if log["event"] == "work_task_nobody"]
    [signal] = await _signals(w)
    assert (signal.kind, signal.note, signal.work_task_id) == ("stuck", "no_channel", child.id)
