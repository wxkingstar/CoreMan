"""一轮收尾、点卡片时，另一个操作正好改着同一件事还没提交：等它写完，按最新的情况处理。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import service as api_tasks
from coreman.core.bus import tasks
from coreman.core.chat import background_runs, busy_choice, human_collaboration
from coreman.core.chat import bot_collaboration as bot_help
from coreman.core.db.models import (
    ApiTask,
    BackgroundRun,
    BotCollaboration,
    HumanCollaboration,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.busy_choice import handle as choose
from coreman.runtime.worker.chat.api import resolve_turn_model
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_api_task_model_override as api_model
from tests.integration import test_bot_collaboration as peer
from tests.integration import test_human_collaboration as colleague
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.test_background_runs import (
    feishu_bot,
    feishu_task,
    make_run,
    system_task,
)
from tests.integration.test_chat_handler import chat_task, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot


class Finishing(ChatTaskHandler):
    """模型已经说完、还没开始收尾时停住，等用例放行。"""

    def __init__(self) -> None:
        super().__init__()
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    async def _record_final(self, *args: Any) -> Any:
        self.reached.set()
        await self.go.wait()
        return await super()._record_final(*args)


@asynccontextmanager
async def about_to_finish(
    engine: AsyncEngine, task: Task, scenario: str = "normal"
) -> AsyncIterator[tuple[Finishing, asyncio.Task[None]]]:
    fake = FakeRelay(scenario)
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: fake.client())
    handler = Finishing()
    running = asyncio.create_task(handler.run(ctx))
    try:
        async with asyncio.timeout(TIMEOUT):
            reached = asyncio.create_task(handler.reached.wait())
            await asyncio.wait({reached, running}, return_when=asyncio.FIRST_COMPLETED)
            assert not running.done(), "没走到收尾就结束了"
            yield handler, running
            await running
        await ctx.chat_logs.drain(5)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def outcome(session: AsyncSession, task: Task) -> tuple[str, str | None]:
    row = await session.get(Task, task.id, populate_existing=True)
    assert row is not None
    return row.status, row.error_code


async def test_a_stop_written_just_as_the_turn_finishes_still_counts(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    async with (
        make_session_factory(db_engine)() as stopper,
        about_to_finish(db_engine, task) as (handler, running),
    ):
        assert await tasks.request_cancel(stopper, task.id, "user_stop")
        handler.go.set()
        await waiting_on_locks(db_engine, [running])
        await stopper.commit()
    assert await outcome(db_session, task) == ("cancelled", "user_stop")
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert not final.endswith(msg("done_suffix"))


@pytest.mark.parametrize("helper", ["employee", "colleague"])
async def test_stopping_a_turn_that_asked_for_help_never_deadlocks_with_its_finish(
    db_engine: AsyncEngine, db_session: AsyncSession, helper: str
) -> None:
    """停止先锁求助再停任务；收尾也按这个次序拿锁，两边不会各拿一把互相等。"""
    model: type[BotCollaboration] | type[HumanCollaboration]
    if helper == "employee":
        *_, task, asked = await peer.setup(db_session)
        model = BotCollaboration
    else:
        _, origin, expert, _, task = await colleague.setup(db_session)
        asked = await colleague.register(db_session, task, origin, expert)
        model = HumanCollaboration
    async with (
        make_session_factory(db_engine)() as stopper,
        about_to_finish(db_engine, task) as (handler, running),
    ):
        # 比数据库判定死锁的时间短：任务被收尾那边占着就当场报错，不等谁被挑中退出。
        await stopper.execute(text("SET LOCAL lock_timeout = '500ms'"))
        held = await stopper.get(model, asked.id, with_for_update=True)
        handler.go.set()
        await waiting_on_locks(db_engine, [running])
        if isinstance(held, BotCollaboration):
            await bot_help.close(stopper, held, "cancelled", "用户停止了协作")
        else:
            assert isinstance(held, HumanCollaboration)
            await human_collaboration.close(stopper, held, "cancelled", "发起人已停止")
            assert await tasks.request_cancel(stopper, task.id, "user_stop")
        await stopper.commit()
    assert (await outcome(db_session, task))[0] == "cancelled"
    row = await db_session.get(model, asked.id, populate_existing=True)
    assert row is not None and row.status == "cancelled"
    if helper == "employee":
        assert (await stream_of(db_session, task.id)).final_text == "本次协作已停止。"
    # 求助没有发出去：没有人被打扰。
    assert row.request_outbox_id is None
    said = await db_session.scalars(select(OutboxItem.payload))
    assert not any(str(asked.question) in str(payload) for payload in said)


@pytest.mark.parametrize("choice", [busy_choice.BG_STOP, busy_choice.BG_WAIT])
async def test_choosing_for_background_work_that_is_just_ending_says_it_is_done(
    db_engine: AsyncEngine, db_session: AsyncSession, choice: str
) -> None:
    """后台任务正在收尾时点了「等」或「停」：告诉他已经做完了，不说在等、也不再去停。"""
    bot, relay = await feishu_bot(db_session)
    run = await make_run(db_session, bot, relay)
    held = await feishu_task(db_session, bot, "我的事", chat_type="group", claim=False)
    held.payload = {**held.payload, "background_hold": str(run.id), "chat_id": "oc_chat"}
    held.run_after = background_runs.hold_until(run)
    await db_session.commit()
    click = await system_task(
        db_session,
        bot,
        "card_action",
        {"platform_user_id": held.payload["platform_user_id"], "chat_id": "oc_chat"},
    )
    ctx = build_ctx(db_engine, click)
    action = {"task_id": busy_choice.card_task_id(held.id), "event_key": choice}

    async def clicked() -> tuple[str, dict[str, Any] | None]:
        async with ctx.session_factory() as session:
            answer = await choose(session, ctx, bot, action, "")
            await session.commit()
            return answer

    async with asyncio.timeout(TIMEOUT), ctx.session_factory() as ending:
        # 收尾那边占着这段后台任务，还没写完；这时候点了卡片。
        current = await ending.get(BackgroundRun, run.id, with_for_update=True)
        assert current is not None
        clicking = asyncio.create_task(clicked())
        try:
            await waiting_on_locks(db_engine, [clicking])
            current.state = "finished"
            await ending.commit()
            result, card = await clicking
        finally:
            clicking.cancel()
    assert result == "late" and msg("busy_bg_done_title") in str(card)
    await db_session.refresh(run)
    assert run.state == "finished" and run.close_reason is None
    stops = select(Task.id).where(Task.kind == background_runs.CONTROL_KIND)
    assert await db_session.scalar(stops) is None


async def test_a_turn_starting_meanwhile_keeps_the_model_the_task_fell_back_to(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """指定的模型用不了、任务刚定下改用默认模型还没提交，同一任务的下一轮不能又换回去。"""
    bot, relay, _, client, _ = await api_model._setup(db_session)
    row, _ = await api_tasks.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="核对数据",
        request_id=None,
        model="gpt-5.4",
    )
    await db_session.commit()
    key = f"api:{row.id}"
    factory = make_session_factory(db_engine)

    async def next_turn() -> str | None:
        async with factory() as session:
            # 这时候运行时已经换成支持那个模型的了。
            now = await session.get(type(relay), relay.id)
            assert now is not None
            now.model_provider = "codex"
            _, model, _ = await resolve_turn_model(session, key, bot, now)
            await session.commit()
            return model

    async with asyncio.timeout(TIMEOUT), factory() as first:
        _, model, _ = await resolve_turn_model(first, key, bot, relay)
        await first.flush()
        assert model == bot.model
        running = asyncio.create_task(next_turn())
        try:
            await waiting_on_locks(db_engine, [running])
            await first.commit()
            assert await running == bot.model
        finally:
            running.cancel()
    row = await db_session.get(ApiTask, row.id, populate_existing=True)
    assert row.effective_model == bot.model and row.model_overridden is False
