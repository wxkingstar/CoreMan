"""一次定时执行从头到尾：带上检查脚本的数据、暂存的写操作发卡或作废、中途取消、超时与提问的收尾。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import ENV_AAD
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    ChatLog,
    CronJob,
    CronRun,
    OutboxItem,
    Task,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.relay.client import RelayClient
from coreman.core.relay.sse import SseEvent, TextDelta
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api import test_systems_write_confirm as writes
from tests.api.test_systems_write_confirm import fake  # noqa: F401
from tests.fakes import fake_relay
from tests.fakes.business_system import FakeBusinessSystem
from tests.fakes.fake_relay import DONE, FINISH, USAGE, FakeRelay, _chunk, _text
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import MASTER, build_ctx, user_input

# 等一件马上就该发生的事：只在用例失败时才会真的等满。
PATIENCE = 5.0


class ActingRelay(FakeRelay):
    """模型开口之前先做一件事（调用平台工具、管理员点了取消）。"""

    def __init__(self, scenario: str, act: Callable[[], Awaitable[None]]) -> None:
        super().__init__(scenario)
        self._act = act

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            await self._act()
        return await super()._handle(request)


class HangingRelay(FakeRelay):
    """说了半句就一直不出下一个字，直到调用方断开。"""

    def __init__(self) -> None:
        super().__init__("normal")
        self.speaking, self.closed = asyncio.Event(), asyncio.Event()

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_Hanging(self)
        )


class _Hanging(httpx.AsyncByteStream):
    def __init__(self, relay: HangingRelay) -> None:
        self._relay = relay

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _text("先看看数据").encode()
        self._relay.speaking.set()
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self._relay.closed.set()


async def _the_run(session: AsyncSession) -> CronRun:
    run = await session.scalar(select(CronRun).execution_options(populate_existing=True))
    assert run is not None
    return run


async def _ended(session: AsyncSession, task: Task) -> Task:
    row = await session.get(Task, task.id, populate_existing=True)
    assert row is not None
    return row


async def _pushed(session: AsyncSession) -> list[OutboxItem]:
    return list(await session.scalars(select(OutboxItem).order_by(OutboxItem.id)))


async def _claimed(engine: AsyncEngine, session: AsyncSession, **kw: Any) -> Task:
    now = utcnow()
    await job(session, now, target_chats=["test-group"], **kw)
    await run_tick(make_session_factory(engine), now)
    return await claim(session)


# ---- 指令与环境 ------------------------------------------------------------------


async def test_what_the_check_script_found_goes_into_the_instruction(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    script = (
        "def should_trigger(ctx):\n"
        ' return {"trigger": True, "prompt_appendix": "昨日订单 42 单，退货 3 单"}'
    )
    task = await _claimed(db_engine, db_session, precheck_script=script)
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)
    told = "请生成日报\n\n昨日订单 42 单，退货 3 单"
    assert user_input(relay.requests[0]) == told
    # 执行记录和对话记录上看到的就是当时发给模型的那份。
    assert (await _the_run(db_session)).prompt == told
    log = await db_session.scalar(select(ChatLog))
    assert log is not None and log.message_content == told


async def test_platform_only_help_settings_from_the_bot_are_dropped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """求助地址和令牌只由平台逐次签发；这个员工没有求助对象，配置里写的同名项不能原样下发。"""
    task = await _claimed(db_engine, db_session)
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    env = {
        "COREMAN_COLLABORATION_URL": "https://help.example.com/mcp",
        "COREMAN_COLLABORATION_TOKEN": "stale-token",
        "COREMAN_BOT_HELP_URL": "https://help.example.com/bots",
        "REPORT_REGION": "north",
    }
    bot.env_vars_enc = Cipher(MASTER).encrypt(json.dumps(env), ENV_AAD)
    await db_session.commit()
    relay = FakeRelay("normal")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)
    sent = relay.requests[0]["env_vars"]
    assert sent["REPORT_REGION"] == "north"
    assert [k for k in sent if k.startswith(("COREMAN_COLLABORATION_", "COREMAN_BOT_HELP_"))] == []


# ---- 执行中暂存的业务系统写操作 -----------------------------------------------------


async def _staging_run(
    client: Any, app: Any, engine: AsyncEngine, session: AsyncSession, scenario: str
) -> tuple[Task, CronRun]:
    """跑一次定时任务，途中准备一条写操作；`cancelled` 是准备完之后管理员点了取消。"""
    bot, user, _ = await writes.turn(session, app)
    bot.created_by = user.id
    session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    now = utcnow()
    row = CronJob(
        bot_id=bot.id,
        created_by=user.id,
        name="补货",
        cron_expression="0 9 * * *",
        prompt="库存不足的建一张草稿单",
        next_run_at=now,
        target_chats=["test-group"],
    )
    session.add(row)
    await session.commit()
    await run_tick(make_session_factory(engine), now)
    task = await claim(session)
    # 下次执行的时间定死，不随当前钟点变。
    await session.refresh(row)
    row.next_run_at = now + timedelta(hours=6)
    await session.commit()

    async def act() -> None:
        (out,) = await writes.stage(client, app, task, user, writes.draft("SKU-1"))
        assert out["status"] == "pending_confirmation"
        if scenario == "cancelled":
            await tasks.request_cancel(session, task.id, "cron_cancelled")
            await session.commit()

    relay = ActingRelay("normal" if scenario == "cancelled" else scenario, act)
    ctx = build_ctx(engine, task, relay_client_factory=lambda _: relay.client())
    ctx.cipher = app.state.cipher
    await CronRunHandler().run(ctx)
    assert len(relay.requests) == 1
    return task, await _the_run(session)


async def _cards(session: AsyncSession) -> list[OutboxItem]:
    return [item for item in await _pushed(session) if "card" in item.payload]


@pytest.mark.parametrize("outcome", ["success", "incomplete"])
async def test_writes_staged_by_a_finished_run_wait_on_a_private_card(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "incomplete",
        lambda: [
            _text("草稿单备好了\nCRON_INCOMPLETE: 有两个仓查不到"),
            FINISH,
            _chunk(None, usage=USAGE),
            DONE,
        ],
    )
    scenario = "normal" if outcome == "success" else outcome
    _, run = await _staging_run(client, app, db_engine, db_session, scenario)
    assert run.status == outcome
    (card,) = await _cards(db_session)
    assert card.kind == "send" and card.target == {"chat_id": "oc_private"}
    assert "建一张草稿单" in json.dumps(card.payload["card"], ensure_ascii=False)
    # 没点确认之前什么都不会写进业务系统；到下次执行前都能点。
    assert writes.posts(fake) == []
    state = await writes.batch(db_session)
    assert state.status == "open" and state.expires_at is not None
    assert timedelta(hours=5) < state.expires_at - utcnow() <= timedelta(hours=6)


@pytest.mark.parametrize("scenario", ["relay_error", "cancelled"])
async def test_writes_staged_by_an_unfinished_run_are_dropped(
    client: Any,
    app: Any,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    fake: FakeBusinessSystem,  # noqa: F811
    scenario: str,
) -> None:
    task, run = await _staging_run(client, app, db_engine, db_session, scenario)
    assert run.status == "failed"
    ended = await _ended(db_session, task)
    assert ended.status == ("cancelled" if scenario == "cancelled" else "failed")
    assert await _cards(db_session) == []
    assert (await writes.batch(db_session)).status == "cancelled"
    assert writes.posts(fake) == []


# ---- 停下、超时、没人能答的提问 -----------------------------------------------------


async def _until_done(running: asyncio.Task[None]) -> None:
    """等执行自己收尾；没停下来就断掉它并报错，不让用例挂住。"""
    try:
        done, _ = await asyncio.wait({running}, timeout=PATIENCE)
        assert done, "执行没有停下来"
        await running
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("by", ["request", "process_exit"])
async def test_stopping_a_run_midway_closes_the_model_stream(
    db_engine: AsyncEngine, db_session: AsyncSession, by: str
) -> None:
    task = await _claimed(db_engine, db_session)
    relay = HangingRelay()
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    running = asyncio.create_task(CronRunHandler().run(ctx))
    await asyncio.wait_for(relay.speaking.wait(), PATIENCE)
    if by == "request":
        # 管理员点了停止，worker 的下一次心跳把它带进来。
        await tasks.request_cancel(db_session, task.id, "cron_cancelled")
        await db_session.commit()
        await ctx.heartbeat()
    else:
        running.cancel()
    await _until_done(running)

    # 断开连接就是让运行时停下：不能让模型接着跑、接着动外面的东西。
    assert relay.closed.is_set()
    ended = await _ended(db_session, task)
    assert (ended.status, ended.error_code) == ("cancelled", "cancelled")
    run = await _the_run(db_session)
    assert (run.status, run.error_message, run.reply) == ("failed", "cancelled", None)
    assert run.finished_at is not None
    assert await _pushed(db_session) == []
    log = await db_session.scalar(select(ChatLog))
    assert log is not None and (log.status, log.error_code) == ("error", "cancelled")


class _DeafClient(RelayClient):
    """不理会总时限的运行时客户端：只剩执行器自己的兜底时限管得住它。"""

    def __init__(self) -> None:
        super().__init__("http://relay.test", transport=FakeRelay().transport)
        self.speaking = asyncio.Event()

    async def chat_stream(self, *_: Any, **__: Any) -> AsyncIterator[SseEvent]:  # type: ignore[override]
        yield TextDelta("先看看数据")
        self.speaking.set()
        await asyncio.Event().wait()


async def test_a_run_past_its_time_limit_is_recorded_as_timed_out(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = await _claimed(db_engine, db_session)
    bot = await db_session.get(Bot, task.bot_id)
    assert bot is not None
    client = _DeafClient()
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: client)
    loop = asyncio.get_running_loop()
    clock, skipped = loop.time, [0.0]
    monkeypatch.setattr(loop, "time", lambda: clock() + skipped[0])
    running = asyncio.create_task(CronRunHandler().run(ctx))
    await asyncio.wait_for(client.speaking.wait(), PATIENCE)
    # 时钟直接拨到员工的执行时限之后。
    skipped[0] = bot.sse_timeout_seconds + 120.0
    await _until_done(running)

    ended = await _ended(db_session, task)
    assert (ended.status, ended.error_code) == ("timed_out", "timeout")
    run = await _the_run(db_session)
    assert (run.status, run.error_message) == ("failed", "timeout")
    (pushed,) = await _pushed(db_session)
    said = pushed.payload["markdown"]
    assert said.startswith("**定时任务执行失败**") and "timeout" in said


async def test_a_question_nobody_can_answer_ends_the_run_and_keeps_what_was_written(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    task = await _claimed(db_engine, db_session)
    relay = FakeRelay("ask_user")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)
    ended = await _ended(db_session, task)
    assert (ended.status, ended.error_code) == ("failed", "interactive_answer_required")
    run = await _the_run(db_session)
    assert (run.status, run.error_message) == ("failed", "interactive_answer_required")
    assert run.reply == "先说一句"
    (pushed,) = await _pushed(db_session)
    # 群里收到的是失败通知，不是那半截话。
    assert pushed.payload["markdown"].startswith("**定时任务执行失败**")
    assert "先说一句" not in pushed.payload["markdown"]
