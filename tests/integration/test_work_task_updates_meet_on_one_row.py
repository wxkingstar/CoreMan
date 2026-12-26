"""同一件任务、同一张卡正被别处改着（已写下、还没提交）时又来一处要动它：等那边写完，按写完的样子办，
两边写的都留着。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    OutboxItem,
    ReleaseHold,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    handover,
    holds,
    lead_note,
    live_check,
    member_tools,
    people,
    progress,
    reach,
    service,
)
from coreman.runtime.worker.chat import work
from tests.integration.lockstep import at_once
from tests.integration.test_busy_merge import _claim
from tests.integration.test_work_task_group_create import BASE
from tests.integration.test_work_task_group_create import _person as _group_person
from tests.integration.test_work_task_group_manage import _group
from tests.integration.test_work_task_handover import _ask as _ask_in_group
from tests.integration.test_work_task_holds import WAIT, live  # noqa: F401 live 是夹具
from tests.integration.test_work_task_holds import _hold as _register_hold
from tests.integration.test_work_task_lead_note import NOTE, _notes, _working
from tests.integration.test_work_task_live_check import MERGED, _merged_already
from tests.integration.test_work_task_people import _comment, _employee, _turns
from tests.integration.test_work_task_progress import _progress_items, _subtask, _tool
from tests.integration.test_work_task_progress import _setup as _group_task
from tests.integration.test_work_task_reach import _asked, _fail, _sends
from tests.integration.test_work_task_ship_github import SAND, _case
from tests.integration.test_work_task_waits import (
    _use,
    _webhook_on,  # noqa: F401 整个文件都当作开了 webhook
)
from tests.integration.worker_helpers import seed_bot

TIMEOUT = 15
BLOCKED = text(
    "SELECT count(*) FROM pg_locks l WHERE NOT l.granted AND :pid = ANY(pg_blocking_pids(l.pid))"
)
Step = Callable[[AsyncSession], Awaitable[Any]]
# 平台在别处记下的一次发布。
NEWS = [{"env": "sand", "conclusion": "success", "repo": "o/other", "url": "", "run_id": 900}]


async def _beside(engine: AsyncEngine, first: Step, second: Step) -> tuple[Any, bool]:
    """`first` 写下、还没提交时开始 `second`，等它停在 `first` 的锁上或自己做完，再提交 `first`。
    返回 `second` 的结果，和它有没有等过。"""
    factory = make_session_factory(engine)

    async def later() -> Any:
        async with factory() as session:
            result = await second(session)
            await session.commit()
            return result

    async with asyncio.timeout(TIMEOUT), factory() as session, factory() as probe:
        await first(session)
        await session.flush()
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        running = asyncio.create_task(later())
        try:
            waited = False
            while not running.done() and not waited:
                waited = bool(await probe.scalar(BLOCKED, {"pid": pid}))
                await asyncio.sleep(0.01)
            await session.commit()
            return await running, waited
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


def _writes(row_id: int, **values: Any) -> Step:
    """别处改了这件任务。"""

    async def step(session: AsyncSession) -> None:
        row = await session.get(WorkTask, row_id, with_for_update=True)
        assert row is not None
        for key, value in values.items():
            setattr(row, key, value)

    return step


async def _records_release(session: AsyncSession, root_id: int) -> None:
    root = await session.get(WorkTask, root_id, with_for_update=True)
    assert root is not None
    root.delivery = {**(root.delivery or {}), "deployments": NEWS}


# ---- 转交、登记先后、补充 ----


@pytest.mark.parametrize("meanwhile", ["他正在答", "正换给另一位"])
async def test_a_card_being_answered_or_passed_is_not_passed_again(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, meanwhile: str
):
    lead, _, alice, bob, _, turn, _, row = await _group(db_session, monkeypatch)
    carol, dave = [await _group_person(db_session, name) for name in ("carol", "dave")]
    question = await _ask_in_group(db_session, row, lead, turn, bob)
    ask, ids = question.ask, (question.id, row.id, alice.id, bob.id, carol.id, dave.id)

    async def answers(session: AsyncSession) -> None:
        at = await session.get(WorkTask, ids[0], with_for_update=True)
        him = await session.get(User, ids[3])
        await service.answer(session, at, him, ask_id=ask["id"], option=ask["options"][0]["key"])

    async def passes(session: AsyncSession, to: Any) -> None:
        at, user = await session.get(WorkTask, ids[1]), await session.get(User, ids[2])
        await handover.hand_over(session, at, user, service.Assignee("human", to), base_url=BASE)

    async def refused(session: AsyncSession) -> str:
        try:
            await passes(session, ids[4])
        except service.WorkTaskError as exc:
            return exc.message
        return ""

    answered = meanwhile == "他正在答"
    first = answers if answered else lambda session: passes(session, ids[5])
    said, _ = await _beside(db_engine, first, refused)
    assert "刚刚有人答了或已经变了" in said
    await db_session.refresh(question)
    assert (question.status == "done") is answered
    assert question.assignee_user_id == (ids[3] if answered else ids[5])


async def test_a_wait_the_platform_just_ended_is_not_lifted_again(
    db_engine,
    db_session,
    monkeypatch: pytest.MonkeyPatch,
    live: dict[str, bool],  # noqa: F811
):
    """平台刚核对到要等的已经上线：员工这时来解除的，告诉它已经解除，留下的是真正的原因。"""
    case = await _case(db_session, monkeypatch, [SAND])
    await _register_hold(case)
    live["live"] = True
    ids = (case.row.id, case.lead.id, case.turn.id)

    async def checks(session: AsyncSession) -> None:
        assert await holds.pending(session, "o/r") == []

    async def lifts(session: AsyncSession) -> dict[str, Any]:
        row, lead = await session.get(WorkTask, ids[0]), await session.get(Bot, ids[1])
        turn = await session.get(Task, ids[2])
        return await _use(session, row, lead, turn, "hold_release", {**WAIT, "lift": "不等了"})

    refused, _ = await _beside(db_engine, checks, lifts)
    assert refused.get("error") and "已经解除" in refused["message"]
    hold = await db_session.scalar(select(ReleaseHold).execution_options(populate_existing=True))
    assert "已经上线" in hold.cleared_why


async def test_a_note_read_as_the_task_is_cancelled_does_not_bring_it_back(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    child, pass_on = await _working(db_session, monkeypatch)
    head = None
    while head is None or head.session_key != f"work:{child.code}":
        head = await _claim(db_session)
        assert head is not None
    assert (await pass_on())["ok"]
    await db_session.commit()
    (note,) = await _notes(db_session, child)
    await db_session.refresh(child)
    assert child.waiting_on["kind"] == "queue"
    ids = (head.id, note.id)
    await db_session.commit()

    async def reads(session: AsyncSession) -> None:
        running = await session.get(Task, ids[0], with_for_update=True)
        queued = await session.get(Task, ids[1], with_for_update=True)
        await lead_note.read(session, running, queued, base_url="")

    await _beside(
        db_engine,
        _writes(child.id, status="cancelled", waiting_on=None, closed_at=utcnow()),
        reads,
    )
    await db_session.refresh(child)
    assert child.status == "cancelled"
    # 补充照样算看到了，记在经过里。
    said = await db_session.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == child.id)
    )
    assert f"已看到补充：{NOTE}" in list(said)


# ---- 整件事上的合并、发布记录 ----


async def test_a_merge_found_on_github_keeps_what_was_just_recorded(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """核对到有人手工合并了，平台同时在记另一个仓库的发布：两样都记下。"""
    _, _, _, row = await _merged_already(db_session, monkeypatch)
    root_id = row.id
    await db_session.commit()

    async def looks(session: AsyncSession) -> list[str]:
        return await live_check.still_open(session, await session.get(WorkTask, root_id))

    opened, _ = await _beside(db_engine, lambda session: _records_release(session, root_id), looks)
    assert opened == []
    await db_session.refresh(row)
    assert row.delivery["merge_sha"] == MERGED and row.delivery["deployments"] == NEWS


# ---- 人的附件、收尾时后面排着的一轮 ----


async def test_an_attachment_does_not_wake_a_task_being_cancelled(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    s = await _employee(db_session, monkeypatch, running=False)
    s.row.status = "waiting"
    s.row.waiting_on = {
        "kind": "human",
        "user_id": str(s.alice.id),
        "human_text": "等补充：最新的价目表",
    }
    await db_session.commit()
    root_id, code, alice_id = s.root.id, s.row.code, s.alice.id

    async def attaches(session: AsyncSession) -> None:
        user = await session.get(User, alice_id)
        await people.attached(session, root_id, code, user, "价目表.xlsx", base_url=BASE)

    await _beside(
        db_engine,
        _writes(s.row.id, status="cancelled", waiting_on=None, closed_at=utcnow()),
        attaches,
    )
    await db_session.refresh(s.row)
    assert s.row.status == "cancelled" and await _turns(db_session, s.row) == []


async def test_a_following_turn_being_called_off_is_not_left_the_result(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """收尾时后面排着的那一轮正被撤掉：这一轮的结果照样记下，不留给一个不会再跑的回合。"""
    s = await _employee(db_session, monkeypatch)
    assert await _comment(s, "按钮改成蓝色")
    (queued,) = await _turns(db_session, s.row)
    code, bot_id, turn_id, queued_id = s.row.code, s.row.assignee_bot_id, s.turn.id, queued.id
    await db_session.commit()

    async def calls_off(session: AsyncSession) -> None:
        assert await tasks.request_cancel(session, queued_id, "user_stop")

    async def ends(session: AsyncSession) -> None:
        await work.settle_turn(
            session,
            code=code,
            bot_id=bot_id,
            chat_task_id=turn_id,
            body=f"{code} 完成：页面改成两步了",
            log_status="success",
            error_message=None,
            base_url=BASE,
        )

    await _beside(db_engine, calls_off, ends)
    await db_session.refresh(s.row)
    assert s.row.summary == "页面改成两步了"
    await db_session.refresh(queued)
    assert "页面改成两步了" not in queued.payload["work_note"]


# ---- 建任务、进展卡、没送到的卡 ----


async def test_the_same_request_retried_at_once_makes_one_task(db_engine, db_session):
    """客户端没等到回应又发了一次：后到的拿到先建的那件，只开工一次；说明不同的、别人提的另建。"""
    bot, _, _ = await seed_bot(db_session)
    bot.platform, bot.name = "feishu", "小工"
    alice, bob = [await _group_person(db_session, name) for name in ("alice", "bob")]
    alice_id, bob_id, key = alice.id, bob.id, bot.bot_key
    await db_session.commit()
    args = {"title": "修好价格筛选", "brief": "修好筛选", "assignee": key, "code_state": "pushed"}

    async def create(user_id: Any = alice_id, **more: str) -> dict[str, Any]:
        async with make_session_factory(db_engine)() as session:
            out = await member_tools.dispatch(
                session,
                await session.get(User, user_id),
                "task_create",
                {**args, **more},
                base_url=BASE,
                client="test",
                ip=None,
            )
            await session.commit()
            return out

    first, second = await at_once(
        db_engine, select(User.id).where(User.id == alice_id), create(), create()
    )
    assert first["code"] == second["code"], (first, second)
    assert "existing" not in first and second["existing"] is True
    assert len(list(await db_session.scalars(select(WorkTask.id)))) == 1
    assert len(list(await db_session.scalars(select(Task.id)))) == 1
    others = [await create(brief="修好排序"), await create(bob_id)]
    assert all("existing" not in made for made in others), others
    assert len({first["code"], *(made["code"] for made in others)}) == 3


async def test_a_card_going_out_right_now_can_still_be_updated(db_engine, db_session):
    """进展卡正在发出去，这时又有变化：发出去的消息号留着，变化改在那条消息上。"""
    lead, helper, _, root = await _group_task(db_session)
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "接口"))
    await progress.refresh(db_session, root, base_url=BASE)
    (card,) = await _progress_items(db_session, root)
    root.title = "订单系统对接"
    await db_session.commit()
    card_id, root_id = card.id, root.id

    async def goes_out(session: AsyncSession) -> None:
        item = await session.get(OutboxItem, card_id, with_for_update=True)
        await _mark_sent_uncommitted(session, item, "om_card")

    async def changes(session: AsyncSession) -> None:
        await progress.refresh(session, await session.get(WorkTask, root_id), base_url=BASE)

    await _beside(db_engine, goes_out, changes)
    sent, update = await _progress_items(db_session, root)
    assert sent.status == "sent" and sent.payload["_feishu_message_id"] == "om_card"
    assert update.kind == "card_update" and update.target["message_id"] == "om_card"
    assert "订单系统对接" in str(update.payload["card"])


async def _mark_sent_uncommitted(session: AsyncSession, item: OutboxItem, message_id: str) -> None:
    item.status, item.sent_at = "sent", utcnow() - timedelta(seconds=30)
    item.payload = {**item.payload, "_feishu_message_id": message_id}


async def test_a_lost_card_another_process_is_handling_does_not_hold_up_the_rest(
    db_engine, db_session
):
    """发布交接时两个调度器都在看没送到的卡：正在处理的那张让给它，别的照样当场补发；它没处理成的
    下一次接着处理，处理过的不再处理。"""
    _, lead, alice, bob, _ = await _asked(db_session)
    other = await service.create(
        db_session, alice, title="核对合同", assignee=service.Assignee("human", bob.id)
    )
    await cards.sync(
        db_session, other, before_ask=None, before_status="", actor_id=alice.id, base_url=BASE
    )
    await db_session.commit()
    first, second = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await _fail(db_session, second)
    lead_id, first_id, second_key = lead.id, first.id, second.dedupe_key

    async def takes(session: AsyncSession) -> None:
        await session.get(OutboxItem, first_id, with_for_update=True)

    async def sweeps(session: AsyncSession) -> int:
        return await reach.tick(session, utcnow(), BASE)

    handled, waited = await _beside(db_engine, takes, sweeps)
    assert (handled, waited) == (1, False)
    (again,) = (item for item in await _sends(db_session, "bob") if item.bot_id == lead_id)
    assert again.dedupe_key.startswith(second_key)
    for left in (1, 0):
        assert await sweeps(db_session) == left
        await db_session.commit()
