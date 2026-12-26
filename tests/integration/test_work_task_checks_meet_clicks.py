"""平台定时看任务时，人正好在点、另一边正在改（已写下、还没提交）：等他改完按改后的办；两边同时看到
同一件，话只说一遍。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import OutboxItem, User, WorkTask
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import (
    cards,
    execute,
    merge_review,
    reach,
    retest,
    review_pass,
    service,
    ship,
)
from coreman.core.work_tasks import wakeups as retries
from coreman.runtime.scheduler import reaper
from tests.integration.test_work_task_pause import PAUSED
from tests.integration.test_work_task_progress import _mark_sent, _progress_items, _setup
from tests.integration.test_work_task_reach import BASE, _asked, _fail, _sends, _unseen
from tests.integration.test_work_task_reach import _events as _unreached
from tests.integration.test_work_task_recover import _begin, _run_of
from tests.integration.test_work_task_recover import _events as _told
from tests.integration.test_work_task_retest import STEP, _retests, _staff, _work
from tests.integration.test_work_task_retest_staffing import (
    _asked_to_arrange,
    _nobody_to_send,
    _written_down,
)
from tests.integration.test_work_task_review_pass import (
    DAY,
    PR,
    _events,
    _person,
    _reminders,
    _review,
)
from tests.integration.test_work_task_ship import MERGE_CARD
from tests.integration.test_work_task_ship_github import ISSUANCE, Case, _case, _push
from tests.integration.test_work_task_stuck import _fresh, _queued, _started

TIMEOUT = 15
BLOCKED = text(
    "SELECT count(*) FROM pg_locks l WHERE NOT l.granted AND :pid = ANY(pg_blocking_pids(l.pid))"
)
Step = Callable[[AsyncSession], Awaitable[Any]]


class Pause:
    """让平台停在某一步：到了就报到，放行才往下走。只停第一次。"""

    def __init__(self) -> None:
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def __call__(self) -> None:
        self.reached.set()
        await self.go.wait()


async def beside(
    engine: AsyncEngine,
    change: Step,
    call: Step,
    *,
    at: Pause | None = None,
    then: Step | None = None,
) -> tuple[Any, bool]:
    """另一处做了 `change`、还没提交时做 `call`；等它停在那边的锁上（或自己做完）才提交。返回
    `call` 的结果、它有没有等过。`at`：`call` 走到这一步才做 `change`；`then`：提交前那边再做的。"""
    factory = make_session_factory(engine)

    async def called() -> Any:
        async with factory() as session:
            result = await call(session)
            await session.commit()
            return result

    running: asyncio.Task[Any] | None = None
    try:
        async with asyncio.timeout(TIMEOUT), factory() as other, factory() as probe:
            pid = await other.scalar(text("SELECT pg_backend_pid()"))
            if at is not None:
                running = asyncio.create_task(called())
                while not at.reached.is_set():
                    assert not running.done(), "没走到要停的那一步就结束了"
                    await asyncio.sleep(0.01)
            await change(other)
            await other.flush()
            if at is not None:
                at.go.set()
            running = running or asyncio.create_task(called())
            waited = False
            while not running.done() and not waited:
                waited = bool(await probe.scalar(BLOCKED, {"pid": pid}))
                await probe.rollback()
                await asyncio.sleep(0.01)
            if then is not None:
                await then(other)
            await other.commit()
            return await running, waited
    finally:
        if running is not None:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


def changing(row_id: int, **values: Any) -> Step:
    """别处锁住这件任务、改成这样。"""

    async def change(session: AsyncSession) -> None:
        row = await session.get(WorkTask, row_id, with_for_update=True)
        assert row is not None
        for name, value in values.items():
            setattr(row, name, value)

    return change


def answering(row_id: int, user_id: Any, option: str) -> Step:
    """他在卡上点了一项。"""

    async def change(session: AsyncSession) -> None:
        row = await session.get(WorkTask, row_id, with_for_update=True)
        user = await session.get(User, user_id)
        assert row is not None and row.ask is not None and user is not None
        await service.answer(session, row, user, ask_id=row.ask["id"], option=option, text="不对")

    return change


async def _reach(session: AsyncSession) -> int:
    return await reach.tick(session, utcnow(), BASE)


# ---- 卡没送到 ----


async def test_a_card_being_answered_is_not_sent_again(db_engine, db_session):
    """补发之前他正好在任务页上答了：不再给他补发一张点了没用的卡。"""
    _, _, _, bob, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    await beside(db_engine, answering(row.id, bob.id, "accept"), _reach)
    assert len(await _sends(db_session, "bob")) == 1
    assert await _unreached(db_session, row) == []
    assert (await _fresh(db_session, row)).status == "in_progress"


async def test_a_card_whose_task_is_being_edited_is_still_sent_again(db_engine, db_session):
    """补发时有人正在改这件事的别的内容：等他改完照样补发，不能当成处理过、再也没人告诉他。"""
    _, _, _, _, row = await _asked(db_session)
    (first,) = await _sends(db_session, "bob")
    await _fail(db_session, first)
    done, _ = await beside(db_engine, changing(row.id, title="整理供货名单"), _reach)
    assert done == 1 and len(await _sends(db_session, "bob")) == 2


async def test_a_pause_clicked_while_the_lead_is_being_woken_stays(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """告诉上级 AI「他没收到」、正给它排一轮时有人点了暂停：排在后面生效，不被这一轮盖掉。"""
    row, _, woken = await _unseen(db_session, monkeypatch, "问一")
    # 停着等人补充：叫醒它会改写它在等什么。
    row.waiting_on = {"kind": "human", "human_text": "等补充价目表"}
    await db_session.commit()
    factory, start = make_session_factory(db_engine), execute.start
    clicking: list[asyncio.Task[None]] = []

    async def click() -> None:
        async with factory() as session:
            await changing(row.id, status="waiting", waiting_on=PAUSED)(session)
            await session.commit()

    async def clicked_first(session: AsyncSession, *args: Any, **kwargs: Any) -> None:
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        clicking.append(asyncio.create_task(click()))
        async with factory() as probe:
            while not clicking[0].done() and not await probe.scalar(BLOCKED, {"pid": pid}):
                await probe.rollback()
                await asyncio.sleep(0.01)
        await start(session, *args, **kwargs)

    monkeypatch.setattr(execute, "start", clicked_first)
    try:
        async with asyncio.timeout(TIMEOUT):
            async with factory() as session:
                assert await _reach(session) == 1
                await session.commit()
            await clicking[0]
    finally:
        for one in clicking:
            one.cancel()
        await asyncio.gather(*clicking, return_exceptions=True)
    assert len(await woken()) == 1
    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)


async def test_the_requester_hears_once_for_each_task_and_person(db_session):
    """同一件事换了人又没收到、同一个人另一件事没收到：各说一次；重复来的不多说。"""
    _, _, alice, bob, row = await _asked(db_session, dispatcher=False)
    carol = await _person(db_session, "carol")
    other = await service.create(
        db_session, alice, title="核对报价", assignee=service.Assignee("human", bob.id)
    )
    for _ in range(2):
        for task, person in ((row, bob), (row, carol), (other, bob)):
            line = f"{person.display_name}没收到这张卡"
            await reach.record(db_session, task, person, line, BASE)
    await db_session.commit()
    said = [str(item.payload["card"]) for item in await _sends(db_session, "alice")]
    assert [("bob没收到" in one, "carol没收到" in one) for one in said] == [
        (True, False),
        (False, True),
        (True, False),
    ]


# ---- 一轮断了 ----


async def test_a_lost_turn_keeps_the_pause_being_made(db_engine, db_session):
    """看护收走断掉的一轮时人正点着暂停：任务仍是「已暂停」，不自己重来，也不改成卡住找人。"""
    _, row, *_ = await _started(db_session)
    turn = await _begin(db_session, row)
    now = datetime.now(UTC)
    turn.claimed_at = turn.heartbeat_at = now - timedelta(minutes=5)
    await db_session.commit()

    async def reap(session: AsyncSession) -> int:
        return await reaper.reap_lost_tasks(session, now, base_url=BASE)

    paused = changing(row.id, status="waiting", waiting_on=PAUSED)
    reaped, _ = await beside(db_engine, paused, reap)
    assert reaped == 1
    row = await _fresh(db_session, row)
    assert row.status == "waiting" and row.waiting_on["kind"] == "paused" and row.ask is None
    assert (await _run_of(db_session, turn)).status == "cancelled"
    assert await _told(db_session, row, retries.PARKED) == []
    assert await _queued(db_session, row) == []


# ---- 上线前的复测 ----


def _sweep(engine: AsyncEngine, case: Case) -> Step:
    """平台按自己的连接看一轮合并、发布。"""

    async def tick(_: AsyncSession) -> None:
        case.at += timedelta(seconds=20)
        async with case.github.client as http:
            factory = make_session_factory(engine)
            assert await ship.tick(factory, case.at, ISSUANCE, base_url=BASE, http=http) == 1

    return tick


async def _about_to_retest(db_session, monkeypatch) -> tuple[Case, WorkTask, Pause]:
    """合并、构建都好了，平台正要派人复测：停在挑人之前。"""
    case = await _case(db_session, monkeypatch, [STEP])
    await _work(case, await _staff(case, "e1"), "评审退货页面", PR)
    case.github.pushes = [_push(status="in_progress", conclusion=None)]
    question = await case.approve(MERGE_CARD, "ship_ok")
    await case.tick()
    assert await _retests(case, question) == []
    case.github.pushes[0].update(status="completed", conclusion="success")
    pause, latest = Pause(), retest._latest

    async def stop_first(*args: Any) -> Any:
        found = await latest(*args)
        await pause()
        return found

    monkeypatch.setattr(retest, "_latest", stop_first)
    await db_session.commit()
    return case, question, pause


async def test_nobody_is_sent_to_retest_what_is_being_cancelled(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """正要派人复测时这件被取消：不派，取消也不被盖回去。"""
    case, question, pause = await _about_to_retest(db_session, monkeypatch)
    cancelled = changing(question.id, status="cancelled", waiting_on=None)
    await beside(db_engine, cancelled, _sweep(db_engine, case), at=pause)
    assert await _retests(case, question) == []
    question = await _fresh(db_session, question)
    assert (question.status, question.waiting_on) == ("cancelled", None)


async def test_cancelling_the_goal_from_above_never_waits_for_the_retest(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """取消整件事由下往上锁：平台也先等下面这件，等的时候不占着上级，两边不会互相等死。"""
    case, question, pause = await _about_to_retest(db_session, monkeypatch)

    async def and_above(session: AsyncSession) -> None:
        # 占着的话这里当场报错，不用等数据库判死锁。
        row = await session.get(WorkTask, case.row.id, with_for_update={"nowait": True})
        assert row is not None
        row.status, row.waiting_on = "cancelled", None
        await session.flush()

    below = changing(question.id, status="cancelled", waiting_on=None)
    sweep = _sweep(db_engine, case)
    await beside(db_engine, below, sweep, at=pause, then=and_above)
    assert await _retests(case, question) == []
    assert (await _fresh(db_session, question)).status == "cancelled"


async def test_a_lead_being_paused_is_not_woken_to_arrange_the_retest(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的员工刚才忙、没叫成；再去叫它时整件事正被暂停：不叫醒，记进经过。"""
    case, question = await _nobody_to_send(db_session, monkeypatch)
    row, waiting = case.row, case.row.waiting_on
    row.dispatcher_bot_id, row.status, row.waiting_on = None, "in_progress", None
    await db_session.commit()
    await case.tick(20)
    assert await _asked_to_arrange(case) == []
    row.status, row.waiting_on = "waiting", waiting
    await db_session.commit()

    paused = changing(row.id, status="waiting", waiting_on=PAUSED)
    await beside(db_engine, paused, _sweep(db_engine, case))
    row = await _fresh(db_session, row)
    assert (row.status, row.waiting_on) == ("waiting", PAUSED)
    assert await _asked_to_arrange(case) == []
    assert await _written_down(case, question) == [f"{question.code} 上线前要安排测试环境复测"]


# ---- 没人验收自动通过 ----


def _pull(*, merged: bool) -> merge_review.PullRequest:
    state = "closed" if merged else "open"
    return merge_review.PullRequest("t", "a" * 40, state, merged, base="main")


def _passing(now: datetime) -> Step:
    async def tick(session: AsyncSession) -> int:
        return await review_pass.tick(session, now, BASE)

    return tick


async def _by_private_card(db_session) -> tuple[WorkTask, OutboxItem]:
    """验收人不在群里：卡在私聊，已经发到。"""
    _, _, _, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    root.reviewer_user_id = bob.id
    service.to_review(root, f"已改好 {PR}")
    await cards.sync(
        db_session,
        root,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    (sent,) = await _sends(db_session, "bob")
    await _mark_sent(db_session, sent, "om_dm")
    await db_session.commit()
    return root, sent


async def _another(db_session, root: WorkTask) -> WorkTask:
    """同一位验收人还有一件在等。"""
    row = WorkTask(
        title="核对报价",
        brief="b",
        status="in_progress",
        requester_bot_id=root.assignee_bot_id,
        principal_user_id=root.principal_user_id,
        reviewer_user_id=root.reviewer_user_id,
        assignee_bot_id=root.assignee_bot_id,
    )
    db_session.add(row)
    await db_session.flush()
    service.to_review(row, "核对好了")
    return row


def _undated(row: WorkTask) -> None:
    """有自动通过之前就在等的，没有日期。"""
    row.ask = {k: v for k, v in row.ask.items() if k not in (service.PASS_AT, "reminded")}


async def _updates(db_session) -> list[str]:
    found = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [str(item.payload["card"]) for item in found if item.target["message_id"] == "om_dm"]


@pytest.mark.parametrize("where", ["group", "private"])
async def test_two_checks_at_once_remind_him_once(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, where: str
):
    """进程交接时两边同时看到同一件该提醒了：只 @ 他一次，原来的卡只改一次。"""
    if where == "group":
        _, _, root = await _review(db_session, f"已改好 {PR}")
        await _mark_sent(db_session, (await _progress_items(db_session, root))[0], "om_card")
        await db_session.commit()
    else:
        root, _ = await _by_private_card(db_session)
    now = datetime.fromisoformat(root.ask[service.PASS_AT]) - DAY
    beaten = False

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        nonlocal beaten
        if not beaten:
            # 这一边在等 GitHub，另一边整轮做完了。
            beaten = True
            async with make_session_factory(db_engine)() as other:
                assert await review_pass.tick(other, now, BASE) == 1
        return _pull(merged=True)

    monkeypatch.setattr(merge_review, "read", read)
    async with make_session_factory(db_engine)() as mine:
        await review_pass.tick(mine, now, BASE)
    assert beaten and len(await _reminders(db_session)) == 1
    assert len(await _updates(db_session)) == (1 if where == "private" else 0)


async def test_two_reviews_due_the_same_moment_are_each_reminded(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """一批以前就在等的是同一刻补上的日期、同一刻到期：每件各提醒一次，各改各的卡。"""

    async def merged(url: str, *, http: Any = None) -> merge_review.PullRequest:
        return _pull(merged=True)

    monkeypatch.setattr(merge_review, "read", merged)
    root, _ = await _by_private_card(db_session)
    other = await _another(db_session, root)
    other.ask = {**other.ask, service.PASS_AT: root.ask[service.PASS_AT]}
    await cards.sync(
        db_session,
        other,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    await _mark_sent(db_session, (await _sends(db_session, "bob"))[-1], "om_other")
    await db_session.commit()
    now = datetime.fromisoformat(root.ask[service.PASS_AT]) - DAY
    assert await review_pass.tick(db_session, now, BASE) == 2
    said = " ".join(str(item.payload["card"]) for item in await _reminders(db_session))
    assert len(await _reminders(db_session)) == 2
    assert root.title in said and other.title in said
    changed = await db_session.scalars(
        select(OutboxItem.target).where(OutboxItem.kind == "card_update")
    )
    assert sorted(target["message_id"] for target in changed) == ["om_dm", "om_other"]


async def test_the_private_card_changes_once_for_each_new_line(db_session):
    """哪天通过、为什么先不通过、先放着：每变一次卡就改一次；没变的再来不多改。"""
    root, _ = await _by_private_card(db_session)
    at = datetime.fromisoformat(root.ask[service.PASS_AT])
    for change in (
        {"held": "PR #7 还没合并或关闭"},
        {"held": ""},
        {service.PASS_AT: (at + DAY).isoformat()},
        {"parked": True},
    ):
        root.ask = {**root.ask, **change}
        for _ in range(2):
            await review_pass.redraw(db_session, root, BASE)
    await db_session.commit()
    held, cleared, later, parked = await _updates(db_session)
    assert "还没合并或关闭" in held and "还没人验收就自动通过" in cleared
    assert "还没人验收就自动通过" in later and later != cleared
    assert review_pass.PARKED in parked


@pytest.mark.parametrize("option", ["pass", "reject"])
@pytest.mark.parametrize("moment", ["reminder", "deadline"])
async def test_his_answer_being_saved_beats_the_deadline(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch, moment: str, option: str
):
    """平台读完 GitHub 时他点的那一下还在保存：等它存好，不再提醒，也不盖成自动通过。"""
    _, alice, root = await _review(db_session, f"改好了 {PR}")
    if moment == "deadline":
        root.ask = {**root.ask, "reminded": True}
        await db_session.commit()
    at = datetime.fromisoformat(root.ask[service.PASS_AT])
    pause = Pause()

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        await pause()
        return _pull(merged=True)

    monkeypatch.setattr(merge_review, "read", read)
    now = at - DAY if moment == "reminder" else at + timedelta(minutes=1)
    answer = answering(root.id, alice.id, option)
    changed, _ = await beside(db_engine, answer, _passing(now), at=pause)
    assert changed == 0
    row = await _fresh(db_session, root)
    assert row.ask is None and (row.status == "done") is (option == "pass")
    assert await _reminders(db_session) == []
    assert await _events(db_session, row, "review_auto_pass") == []


async def test_dating_old_reviews_goes_around_the_one_being_answered(db_engine, db_session):
    """给以前就在等的补日期时，有一件他正在答：跳过它、不等，别的照样补上；他答的不被盖掉。"""
    _, alice, root = await _review(db_session)
    other = await _another(db_session, root)
    for row in (root, other):
        _undated(row)
    await db_session.commit()
    now = datetime.now(UTC)
    _, waited = await beside(db_engine, answering(root.id, alice.id, "pass"), _passing(now))
    assert not waited
    root, other = await _fresh(db_session, root), await _fresh(db_session, other)
    assert (root.status, root.ask) == ("done", None)
    assert other.ask[service.PASS_AT] == (now + service.AUTO_PASS_AFTER).isoformat()


async def test_a_review_just_dated_can_be_answered_while_github_is_read(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """刚补上日期的那件不能一直占着：平台接着替别的读 GitHub 要好几秒，这期间他照样点得动。"""
    _, alice, root = await _review(db_session, f"改好了 {PR}")
    other = await _another(db_session, root)
    _undated(other)
    await db_session.commit()
    answered = False

    async def read(url: str, *, http: Any = None) -> merge_review.PullRequest:
        nonlocal answered
        async with make_session_factory(db_engine)() as session:
            # 占着的话当场报错，不用等。
            await session.get(WorkTask, other.id, with_for_update={"nowait": True})
            await answering(other.id, alice.id, "pass")(session)
            await session.commit()
        answered = True
        return _pull(merged=True)

    monkeypatch.setattr(merge_review, "read", read)
    now = datetime.fromisoformat(root.ask[service.PASS_AT]) - DAY
    assert await review_pass.tick(db_session, now, BASE) == 1
    assert answered and (await _fresh(db_session, other)).status == "done"
