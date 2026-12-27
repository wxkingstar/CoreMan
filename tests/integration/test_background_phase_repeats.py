"""后台阶段：几处同时要停、要收尾，或同一件事来第二次时，只办一次、只说一次；换一段各办各的。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import background_runs
from coreman.core.db.models import BackgroundRun, Bot, InboundEvent, RelayServer, Task
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.background_watch import handle_card
from coreman.runtime.worker.commands import do_stop
from tests.integration.lockstep import TIMEOUT
from tests.integration.test_background_runs import (
    OWNER,
    bg_task,
    feishu_bot,
    feishu_task,
    make_run,
    outbox_items,
    system_task,
    with_delivery,
)
from tests.integration.worker_helpers import build_ctx

Step = Callable[[AsyncSession], Awaitable[Any]]
SWITCHED = "background_switched_notice"


async def meet(engine: AsyncEngine, first: Step, second: Step) -> Any:
    """`first` 改完还没提交时另一个会话开始 `second`，等它停在锁上（或已做完）再提交；
    返回 `second` 的结果。"""

    async def other() -> Any:
        async with factory() as session:
            result = await second(session)
            await session.commit()
            return result

    factory = make_session_factory(engine)
    async with asyncio.timeout(TIMEOUT), factory() as session, factory() as probe:
        await first(session)
        running = asyncio.create_task(other())
        try:
            while not running.done() and not await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            ):
                await probe.rollback()
                await asyncio.sleep(0.01)
            await session.commit()
            return await running
        finally:
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await running


async def beside(engine: AsyncEngine, holding: Step, other: Step) -> Any:
    """`holding` 占着没提交时另一个会话做完 `other`：要等锁的话直接报错，不会一直挂着。"""
    factory = make_session_factory(engine)
    async with asyncio.timeout(TIMEOUT), factory() as holder, factory() as session:
        await holding(holder)
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        result = await other(session)
        await session.commit()
        await holder.commit()
        return result


def on_run(run_id: int, act: Callable[[AsyncSession, BackgroundRun], Awaitable[Any]]) -> Step:
    """读出这一段再动手；不加锁，读到的就是当时已提交的样子。"""

    async def step(session: AsyncSession) -> Any:
        run = await session.get(BackgroundRun, run_id)
        assert run is not None
        return await act(session, run)

    return step


async def two_runs(
    session: AsyncSession, bot: Bot, relay: RelayServer, **kw: Any
) -> tuple[BackgroundRun, BackgroundRun]:
    """同一位员工两个会话各有一段。"""
    first = await make_run(session, bot, relay, **kw)
    first.session_key = first.chat_id = "oc_first"
    await session.commit()
    return first, await make_run(session, bot, relay, **kw)


async def payloads(session: AsyncSession, kind: str) -> list[dict[str, Any]]:
    rows = await session.scalars(select(Task).where(Task.kind == kind).order_by(Task.id))
    return [row.payload for row in rows]


def stopping(how: str, engine: AsyncEngine, bot: Bot, command: Task) -> Step:
    """会停掉后台阶段的三条路：重置会话、换运行时、发「停止」。"""
    ctx = build_ctx(engine, command)

    async def stop(session: AsyncSession) -> Any:
        if how == "reset":
            return await background_runs.close_for_session(session, bot.id, "oc_chat", "reset")
        if how == "switch":
            return await background_runs.close_for_bot(session, bot.id, notice=SWITCHED)
        return await do_stop(session, ctx, bot.id, "oc_chat", OWNER)

    return stop


@pytest.mark.parametrize("how", ["reset", "switch", "stop"])
async def test_a_phase_that_just_finished_is_not_stopped_again(
    db_engine: AsyncEngine, db_session: AsyncSession, how: str
) -> None:
    """后台刚全部做完、还没提交，这时重置会话、换运行时或发「停止」：结局仍是做完，不说被停了。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    command = await system_task(db_session, bot, "command", {"platform_user_id": OWNER})
    result = await meet(
        db_engine,
        on_run(run.id, lambda s, r: background_runs.end(s, r, "finished")),
        stopping(how, db_engine, bot, command),
    )
    assert result == {"reset": None, "switch": 0, "stop": msg("nothing_running")}[how]
    await db_session.refresh(run)
    assert run.state == "finished" and run.close_reason is None
    assert {item["status"] for item in run.tasks} == {"running"}
    assert await payloads(db_session, background_runs.CONTROL_KIND) == []
    assert await outbox_items(db_session) == []


@pytest.mark.parametrize("how", ["reset", "switch", "stop"])
async def test_a_phase_whose_progress_is_being_saved_is_still_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession, how: str
) -> None:
    """观察任务正在写进度、还没提交：要停的等它写完照样停，不能当成没有在跑的而漏掉。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    command = await system_task(db_session, bot, "command", {"platform_user_id": OWNER})
    latest = [{**item, "last_progress": "快好了"} for item in run.tasks]

    async def save_progress(session: AsyncSession, row: BackgroundRun) -> None:
        row.tasks = latest
        await session.flush()

    await meet(db_engine, on_run(run.id, save_progress), stopping(how, db_engine, bot, command))
    await db_session.refresh(run)
    # 「停止」由节点收尾后才定终态；重置、换运行时当场就定。
    assert run.state == ("running" if how == "stop" else "stopped")
    assert run.close_reason == ("user" if how == "stop" else "reset")
    assert {item["last_progress"] for item in run.tasks} == {"快好了"}
    asked = await payloads(db_session, background_runs.CONTROL_KIND)
    assert [(p["run_id"], p["action"]) for p in asked] == [(run.id, "close")]


async def test_the_patrol_skips_a_phase_someone_is_ending_and_handles_the_rest(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    ending, overdue = await two_runs(db_session, bot, relay, deadline=long_ago)
    counts = await beside(
        db_engine,
        on_run(ending.id, lambda s, r: background_runs.end(s, r, "finished")),
        lambda session: background_runs.tick(session, datetime.now(UTC)),
    )
    assert counts["background_concluded"] == 1
    await db_session.refresh(ending)
    await db_session.refresh(overdue)
    assert (ending.state, overdue.state) == ("finished", "expired")
    notices = [i for i in await outbox_items(db_session) if "markdown" in i.payload]
    assert [i.target["chat_id"] for i in notices] == [overdue.chat_id]


async def test_closing_a_phase_from_two_places_asks_the_node_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)
    await meet(
        db_engine,
        on_run(first.id, lambda s, r: background_runs.request_close(s, r, "user")),
        on_run(first.id, lambda s, r: background_runs.request_close(s, r, "expired")),
    )
    assert await background_runs.request_close(db_session, second, "user")
    await db_session.commit()
    # 已经请求过的再请求：不算新发起，原因以第一次为准（到期与本人点停的说法不同）。
    assert not await background_runs.request_close(db_session, second, "expired")
    await db_session.commit()
    assert second.close_reason == "user"
    asked = await payloads(db_session, background_runs.CONTROL_KIND)
    assert [(p["run_id"], p["action"]) for p in asked] == [
        (first.id, "close"),
        (second.id, "close"),
    ]


async def test_concluding_a_phase_from_two_places_hands_back_and_tells_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)
    first.handback = second.handback = True
    await db_session.commit()
    await meet(
        db_engine,
        on_run(first.id, lambda s, r: background_runs.conclude(s, r, "lost", "tick:1")),
        on_run(first.id, lambda s, r: background_runs.conclude(s, r, "expired", "hold:2")),
    )
    assert await background_runs.conclude(db_session, second, "lost", "tick:1")
    await db_session.commit()
    handed = await payloads(db_session, background_runs.HANDBACK_KIND)
    assert handed == [{"run_id": first.id}, {"run_id": second.id}]
    told = [i.target["chat_id"] for i in await outbox_items(db_session) if "markdown" in i.payload]
    assert told == [first.chat_id, second.chat_id]


async def test_each_card_refresh_goes_out_once_for_each_phase(db_session: AsyncSession) -> None:
    """看护一轮用同一个编号刷所有后台阶段的卡片：各刷各的，同一次重来不多发。"""
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)
    for run, key in ((first, "tick:1"), (first, "tick:1"), (second, "tick:1"), (first, "tick:2")):
        await background_runs.queue_card(db_session, run, key)
    await db_session.commit()
    cards = [i.payload["_background_card"]["run_id"] for i in await outbox_items(db_session)]
    assert cards == [first.id, second.id, first.id]


async def test_a_phase_gets_one_new_watcher_at_a_time(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """看护补观察任务时，旧观察任务也在交接：只多一个；它没了还能再补下一个。"""
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)

    async def hand_over(session: AsyncSession, run: BackgroundRun) -> None:
        generation = await background_runs.watch_generation(session, run.id)
        await background_runs.enqueue_watch(session, run, generation=generation)

    async def patrol(session: AsyncSession) -> dict[str, int]:
        return await background_runs.tick(session, datetime.now(UTC))

    await meet(db_engine, patrol, on_run(first.id, hand_over))
    watchers = await payloads(db_session, background_runs.WATCH_KIND)
    assert sorted((p["run_id"], p["generation"]) for p in watchers) == [
        (first.id, 0),
        (second.id, 0),
    ]
    gone = select(Task.id).where(Task.payload["run_id"].astext == str(first.id))
    await tasks.finish(db_session, (await db_session.scalars(gone)).one(), status="failed")
    assert (await patrol(db_session))["background_rewatched"] == 1
    await db_session.commit()
    watchers = await payloads(db_session, background_runs.WATCH_KIND)
    assert (watchers[-1]["run_id"], watchers[-1]["generation"]) == (first.id, 1)


async def test_pressing_stop_twice_on_one_item_asks_the_node_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)
    for run, card in ((first, "om_first"), (second, "om_second")):
        origin = await feishu_task(db_session, bot, "开工", claim=False)
        await with_delivery(db_session, origin, card)
        run.card_ref = {"task_id": origin.id}
    second.tasks = [bg_task("a"), bg_task("b", "completed")]
    await db_session.commit()
    click = await system_task(db_session, bot, "card_action", {"platform_user_id": OWNER})
    ctx = build_ctx(db_engine, click)

    async def press(run: BackgroundRun, card: str, item: str) -> str:
        async with ctx.session_factory() as session:
            outcome = await handle_card(
                session,
                ctx,
                bot,
                InboundEvent(reply_context={"message_id": card}),
                {"task_id": background_runs.card_task_id(run.id), "level": item},
            )
            await session.commit()
        return outcome

    assert await press(first, "om_first", "a") == "stopping"
    assert await press(first, "om_first", "a") == "late"
    assert await press(first, "om_first", "b") == "stopping"
    assert await press(second, "om_second", "a") == "stopping"
    # 已经做完的一项没有东西可停。
    assert await press(second, "om_second", "b") == "late"
    asked = await payloads(db_session, background_runs.CONTROL_KIND)
    assert [(p["run_id"], p["action"], p["task_id"]) for p in asked] == [
        (first.id, "stop_task", "a"),
        (first.id, "stop_task", "b"),
        (second.id, "stop_task", "a"),
    ]


async def test_ending_a_phase_only_releases_messages_still_waiting_for_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """等这一段的消息有一条已经被领走、正在收尾：放行别的不等它，也不改它；等别的一段的照旧等。"""
    bot, relay = await feishu_bot(db_session)
    first, second = await two_runs(db_session, bot, relay)
    taken = await feishu_task(db_session, bot, "已经领走的")
    waiting = await feishu_task(db_session, bot, "还在等的", claim=False)
    other = await feishu_task(db_session, bot, "等另一段的", claim=False)
    later = datetime.now(UTC) + timedelta(hours=1)
    for task, run in ((taken, first), (waiting, first), (other, second)):
        task.payload = {**task.payload, "background_hold": str(run.id)}
        task.run_after = later
    await db_session.commit()
    await beside(
        db_engine,
        lambda session: tasks.lock(session, taken.id),
        on_run(first.id, lambda s, r: background_runs.end(s, r, "finished")),
    )
    for task in (taken, waiting, other):
        await db_session.refresh(task)
    assert waiting.run_after <= datetime.now(UTC) + timedelta(minutes=1)
    assert "background_hold" not in waiting.payload
    assert (taken.run_after, taken.payload["background_hold"]) == (later, str(first.id))
    assert (other.run_after, other.payload["background_hold"]) == (later, str(second.id))
