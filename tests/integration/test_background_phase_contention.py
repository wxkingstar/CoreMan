"""后台阶段那一行同时被几处改：看着它的任务、换运行时、本人点停止撞在一起时，后到的按最新状态处理。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.chat import background_runs
from coreman.core.db.models import BackgroundRun, InboundEvent, Task
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.background_watch import BackgroundWatchHandler, handle_card
from tests.fakes.fake_relay import DONE, _text
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.test_background_runs import (
    OWNER,
    LiveRelay,
    bg_task,
    feishu_bot,
    feishu_task,
    make_run,
    outbox_items,
    runtime,
    system_task,
    with_delivery,
)
from tests.integration.worker_helpers import build_ctx

SWITCHED = "background_switched_notice"


async def late(
    engine: AsyncEngine,
    first: Callable[[AsyncSession], Awaitable[Any]],
    second: Coroutine[Any, Any, Any],
) -> Any:
    """`first` 改完还没提交时 `second` 开始，确认它停在锁上再提交；返回 `second` 的结果。"""
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as session:
        await first(session)
        running = asyncio.create_task(second)
        try:
            await waiting_on_locks(engine, [running])
            await session.commit()
            return await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)


def watching(engine: AsyncEngine, task: Task, script: list[str]) -> Coroutine[Any, Any, None]:
    ctx = build_ctx(engine, task, relay_client_factory=LiveRelay(attaches=[script]).client)
    return BackgroundWatchHandler(reconnect=(0.01,)).run(ctx)


def ended(*items: dict[str, Any]) -> str:
    return runtime({"background_end": {"state": "finished", "tasks": list(items)}})


async def shown_states(session: AsyncSession) -> list[str]:
    """开工那一轮的卡片依次被刷成了什么状态。"""
    return [
        item.payload["_background_card"]["state"]
        for item in await outbox_items(session)
        if "_background_card" in item.payload
    ]


async def test_progress_arriving_while_the_runtime_is_switched_does_not_revive_the_tasks(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    task = await system_task(db_session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    progress = [bg_task("a", last_progress="跑测试"), bg_task("b"), bg_task("c")]
    await late(
        db_engine,
        lambda session: background_runs.close_for_bot(session, bot.id, notice=SWITCHED),
        watching(db_engine, task, [runtime({"background_tasks": progress}), DONE]),
    )
    await db_session.refresh(run)
    # 已经告诉他停了：各项保持停止，卡片不再刷回去。
    assert run.state == "stopped"
    assert [(item["id"], item["status"]) for item in run.tasks] == [
        ("a", "stopped"),
        ("b", "stopped"),
    ]
    assert await shown_states(db_session) == ["stopped"]


async def test_finishing_while_the_runtime_is_switched_keeps_the_outcome_already_told(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    task = await system_task(db_session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    script = [ended(bg_task("a", "completed"), bg_task("b", "completed")), DONE]
    await late(
        db_engine,
        lambda session: background_runs.close_for_bot(session, bot.id, notice=SWITCHED),
        watching(db_engine, task, script),
    )
    await db_session.refresh(run)
    assert run.state == "stopped" and run.close_reason == "reset"
    assert await shown_states(db_session) == ["stopped"]
    assert len([i for i in await outbox_items(db_session) if "markdown" in i.payload]) == 1


async def test_replies_delivered_by_two_watchers_at_once_are_both_counted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """交接时新旧两个观察任务各发一个回合：两条都发出去，回合数不少记。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    payload = {"run_id": run.id}
    old = await system_task(db_session, bot, background_runs.WATCH_KIND, payload)
    new = await system_task(db_session, bot, background_runs.WATCH_KIND, payload)
    done = ended(bg_task("a", "completed"), bg_task("b", "completed"))
    await at_once(
        db_engine,
        select(BackgroundRun).where(BackgroundRun.id == run.id),
        watching(db_engine, old, [_text("甲做完了"), runtime({"turn_end": {}}), done, DONE]),
        watching(db_engine, new, [_text("乙做完了"), runtime({"turn_end": {}}), done, DONE]),
    )
    await db_session.refresh(run)
    texts = [
        i.payload["markdown"] for i in await outbox_items(db_session) if "markdown" in i.payload
    ]
    assert [[word in text for text in texts] for word in ("甲", "乙")] == [
        [True, False],
        [False, True],
    ]
    assert run.turns == 2


@pytest.mark.parametrize("silent", [False, True])
async def test_the_last_reply_meeting_the_deadline_is_closed_as_out_of_time(
    db_engine: AsyncEngine, db_session: AsyncSession, silent: bool
) -> None:
    """最后一段回复与平台按时限关掉撞在一起：结局写「到了时限」，不说成被人停掉。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    run.silent = silent
    await db_session.commit()
    task = await system_task(db_session, bot, background_runs.WATCH_KIND, {"run_id": run.id})
    stopped = runtime({"background_end": {"state": "stopped", "tasks": [bg_task("a")]}})

    async def out_of_time(session: AsyncSession) -> None:
        held = await session.get(BackgroundRun, run.id, with_for_update=True)
        assert held is not None and await background_runs.request_close(session, held, "expired")

    await late(
        db_engine, out_of_time, watching(db_engine, task, [_text("做到一半"), stopped, DONE])
    )
    await db_session.refresh(run)
    assert run.state == "expired"
    texts = [
        i.payload["markdown"] for i in await outbox_items(db_session) if "markdown" in i.payload
    ]
    if silent:
        # 不出声的一轮：正文留着，结局随它交回任务。
        assert run.result_text == "做到一半" and texts == []
    else:
        assert len(texts) == 2 and "做到一半" in texts[0] and "到了任务时限" in texts[1]


async def test_stopping_everything_just_as_the_phase_ends_says_it_is_too_late(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    origin = await feishu_task(db_session, bot, "开工", claim=False)
    await with_delivery(db_session, origin, "om_card")
    run.card_ref = {"task_id": origin.id}
    await db_session.commit()
    click = await system_task(db_session, bot, "card_action", {"platform_user_id": OWNER})

    async def finish(session: AsyncSession) -> None:
        held = await session.get(BackgroundRun, run.id, with_for_update=True)
        assert held is not None and await background_runs.end(session, held, "finished")

    async def press() -> str:
        ctx = build_ctx(db_engine, click)
        async with ctx.session_factory() as session:
            outcome = await handle_card(
                session,
                ctx,
                bot,
                InboundEvent(reply_context={"message_id": "om_card"}),
                {"task_id": background_runs.card_task_id(run.id), "level": background_runs.ALL},
            )
            await session.commit()
        return outcome

    assert await late(db_engine, finish, press()) == "late"
    await db_session.refresh(run)
    assert run.state == "finished" and run.close_reason is None
    # 已经结束的不再叫节点去停。
    controls = select(Task).where(Task.kind == background_runs.CONTROL_KIND)
    assert list(await db_session.scalars(controls)) == []
