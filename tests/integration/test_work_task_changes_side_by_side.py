"""两处同时动同一件任务：后到的等先到的写完再接着做，谁的话、谁的结果都不丢，也不做第二遍。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    Bot,
    OutboxItem,
    Task,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.work_tasks import chat_create, client_tasks, due, execute, service
from tests.integration.test_work_task_acceptance import (  # noqa: F401 dev 是夹具
    FIRST,
    KEY,
    NEXT,
    PR,
    WEB,
    WEB_KEY,
    Dev,
    dev,
)
from tests.integration.test_work_task_chat_create import _args, _person, _setup
from tests.integration.test_work_task_notices_sent_once import (
    BASE,
    _asked_in_group,
    _nudges,
    _own_tasks,
)
from tests.integration.test_work_task_results import _drain, _ready, _runs
from tests.integration.test_work_task_ship import _click
from tests.integration.test_work_task_waits import _ends, _webhook_on  # noqa: F401
from tests.integration.worker_helpers import MASTER

TIMEOUT = 15
Step = Callable[[AsyncSession], Awaitable[Any]]


async def _overlap(engine: AsyncEngine, first: Step, second: Step) -> tuple[Any, Any, bool]:
    """`first` 写下、还没提交时开始 `second`，等它停在锁上或自己做完，再提交 `first`。
    返回两边的结果，和 `second` 有没有等过。"""
    factory = make_session_factory(engine)

    async def beside() -> Any:
        async with factory() as session:
            result = await second(session)
            await session.commit()
            return result

    async with asyncio.timeout(TIMEOUT), factory() as session, factory() as probe:
        done = await first(session)
        await session.flush()
        running = asyncio.create_task(beside())
        try:
            waited = False
            while not running.done() and not waited:
                waited = bool(
                    await probe.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                )
                await probe.rollback()
                await asyncio.sleep(0.01)
            await session.commit()
            return done, await running, waited
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


async def test_the_same_proposal_sent_twice_at_once_gets_one_card(db_engine, db_session):
    bot, alice, bob, turn = await _setup(db_session)

    async def propose(session: AsyncSession) -> dict[str, Any]:
        return await chat_create.propose(
            session,
            bot=await session.get(Bot, bot.id),
            chat_task=await session.get(Task, turn.id),
            user=await session.get(User, alice.id),
            args=_args("human", bob.id),
        )

    first, second, _ = await _overlap(db_engine, propose, propose)
    assert first == second and second["status"] == "pending_confirmation"
    sent = select(func.count()).select_from(OutboxItem).where(OutboxItem.kind == "send")
    assert await db_session.scalar(sent) == 1


async def test_two_requests_past_the_door_at_once_create_one_task(db_engine, db_session):
    """业务系统同一个编号的两次请求都验完签名才到这里：后一次拿到前一次建的那件，不报冲突。"""
    alice, bob = await _person(db_session, "alice"), await _person(db_session, "bob")
    caller = {"app_key": "watch", "name": "监控", "secret_enc": "v1:unused"}
    db_session.add(ApiClient(**caller, scopes=["work_tasks"], task_creator_ids=[alice.id]))
    await db_session.commit()

    async def create(session: AsyncSession) -> tuple[str, bool]:
        client = await session.get(ApiClient, "watch")
        assert client is not None
        row, created = await client_tasks.create(
            session,
            client,
            request_id="finding-1",
            creator="alice",
            assignee_type="human",
            assignee="bob",
            title="核对告警",
            summary="",
            brief="",
            priority="normal",
            due_at=None,
            chat_id=None,
            start=False,
            base_url=BASE,
            cipher=Cipher(MASTER),
        )
        return row.code, created

    first, second, _ = await _overlap(db_engine, create, create)
    assert first[1] and second == (first[0], False)
    assert list(await db_session.scalars(select(WorkTask.assignee_user_id))) == [bob.id]


async def test_two_people_accepting_at_once_are_both_recorded(db_engine, dev: Dev):  # noqa: F811
    """两个人各验各的 PR，同时点了通过：两次验收都记着，问合并时哪个都不用再验。"""
    await dev.opened(WEB, head=NEXT)
    hers = await dev.ask(prs=[PR], to_user_id=str(dev.alice.id))
    his = await dev.ask(prs=[WEB], to_user_id=str(dev.bob.id))

    async def alice_accepts(session: AsyncSession) -> None:
        question = await session.get(WorkTask, hers.id, with_for_update=True)
        user = await session.get(User, dev.alice.id)
        await service.answer(
            session, question, user, ask_id=question.ask["id"], option="accepted", channel="web"
        )

    async def bob_accepts(session: AsyncSession) -> None:
        question = await session.get(WorkTask, his.id, with_for_update=True)
        await _click(session, question, await session.get(User, dev.bob.id), "accepted")

    await _overlap(db_engine, alice_accepts, bob_accepts)
    await dev.db.refresh(dev.row)
    assert [(one["approver_id"], one["heads"]) for one in dev.accepted()] == [
        (str(dev.alice.id), {KEY: FIRST}),
        (str(dev.bob.id), {WEB_KEY: NEXT}),
    ]


async def test_accepting_while_the_platform_merges_keeps_the_merge(db_engine, dev: Dev):  # noqa: F811
    """他点通过时平台刚好合并完：合并记录还在，阶段不退回「已验收」，验收也记上。"""
    asked = await dev.ask(prs=[PR])

    async def merges(session: AsyncSession) -> None:
        root = await session.get(WorkTask, dev.row.id, with_for_update=True)
        history = [*root.delivery["history"], {"stage": "merged", "url": PR}]
        root.delivery = {**root.delivery, "stage": "merged", "history": history}

    async def alice_accepts(session: AsyncSession) -> None:
        question = await session.get(WorkTask, asked.id, with_for_update=True)
        await _click(session, question, await session.get(User, dev.alice.id), "accepted")

    await _overlap(db_engine, merges, alice_accepts)
    await dev.db.refresh(dev.row)
    assert dev.row.delivery["stage"] == "merged"
    assert [h["stage"] for h in dev.row.delivery["history"]][-2:] == ["merged", "accepted"]


async def test_words_on_two_subtasks_at_once_all_reach_the_lead(
    db_engine, db_session, monkeypatch: pytest.MonkeyPatch
):
    """牵头的正在跑一轮，两个人同时在两件子任务上补话：先存着，这一轮完了都交给它。"""
    s = await _ready(db_session, monkeypatch, "A", "B")
    a, b = s.children
    a.principal_user_id, b.principal_user_id = s.alice.id, s.bob.id
    turn = await _runs(s)

    def says(child: WorkTask, user: User, words: str) -> Step:
        async def tell(session: AsyncSession) -> bool:
            return await execute.tell_parent(
                session,
                await session.get(WorkTask, child.id),
                await session.get(User, user.id),
                words,
            )

        return tell

    told = await _overlap(db_engine, says(a, s.alice, "口径改成按天"), says(b, s.bob, "表头用中文"))
    assert told[:2] == (True, True)
    await s.db.refresh(s.row)
    await _ends(s, turn, "这一轮做完了。")
    seen = await _drain(s)
    assert "口径改成按天" in seen and "表头用中文" in seen


async def test_a_deadline_being_changed_does_not_hold_up_other_reminders(db_engine, db_session):
    """有人正在延期其中一件：别的任务的提醒不等他；这一件按延期后的时间，不再提醒。"""
    now = datetime.now(UTC)
    _, _, (moving, other) = await _own_tasks(
        db_session, "交季度预算", "交年度预算", due_at=now + timedelta(hours=30)
    )
    later = now + timedelta(hours=31)

    async def postpones(session: AsyncSession) -> None:
        due.postpone(await session.get(WorkTask, moving.id, with_for_update=True), 7, later)

    async def reminds(session: AsyncSession) -> int:
        return await due.tick(session, later, BASE)

    _, sent, waited = await _overlap(db_engine, postpones, reminds)
    assert sent == 1 and not waited
    assert await due.tick(db_session, later, BASE) == 0
    kinds = select(WorkTaskEvent.work_task_id).where(WorkTaskEvent.kind == "overdue")
    assert list(await db_session.scalars(kinds)) == [other.id]


async def test_two_schedulers_remind_an_open_question_once(db_engine, db_session):
    """两个进程同时发现没人答：群里只 @ 一次，经过里也只记一次。"""
    _, _, later = await _asked_in_group(db_session)

    async def reminds(session: AsyncSession) -> int:
        return await due.remind_asks(session, later)

    first, second, _ = await _overlap(db_engine, reminds, reminds)
    assert (first, second) == (1, 0) and len(await _nudges(db_session)) == 1
    noted = select(func.count()).where(WorkTaskEvent.kind == "ask_reminded")
    assert await db_session.scalar(noted) == 1
