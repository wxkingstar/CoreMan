"""运行时出错之后用户与管理员看到什么：卡片标不标中断、后台结果送不送得到、账号状态记成哪一类。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import service
from coreman.core.bus import tasks
from coreman.core.chat import background_runs, liveness
from coreman.core.i18n.messages import msg
from coreman.core.relay.client import RelayError
from coreman.runtime.worker.background_watch import BackgroundWatchHandler
from tests.fakes.fake_relay import DONE, USAGE, FakeRelay, _chunk, _text
from tests.integration.test_api_task_model_override import _setup
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.test_background_runs import (
    LiveRelay,
    bg_task,
    feishu_bot,
    make_run,
    outbox_items,
    runtime,
    system_task,
)
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import build_ctx, seed_bot


async def breaking(frames: list[str], error: Exception) -> AsyncIterator[bytes]:
    for frame in frames:
        yield frame.encode()
    raise error


class BrokenRelay(FakeRelay):
    """对话开了头，读到一半连接出错。"""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=breaking([_text("查到一半")], self.error))


class RefusingRelay(FakeRelay):
    """对话直接回一个带原因的 HTTP 错误。"""

    def __init__(self, reason: str) -> None:
        super().__init__()
        self.reason = reason

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=self.reason)


# ---- 卡片标不标「已中断」 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ReadTimeout("quiet"), liveness.REASON_RELAY_SILENT),
        # 普通的连接错误没有中断一说，照「连接出现错误」收尾。
        (httpx.ReadError("reset"), None),
    ],
    ids=["silent", "reset"],
)
async def test_a_node_that_goes_quiet_marks_the_card_as_interrupted(
    db_engine: AsyncEngine, db_session: AsyncSession, error: Exception, reason: str | None
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "查一下")
    await run(db_engine, task, BrokenRelay(error))
    done = await tasks.get(db_session, task.id)
    assert done is not None and (done.status, done.error_code) == ("failed", "RelayError")
    activity = (await stream_of(db_session, task.id)).activity or {}
    assert activity.get("interrupted") == reason
    heading = liveness.final_heading(activity)
    assert heading == (f"❌ 已中断：{reason}" if reason else liveness.DONE_HEADING)


# ---- 后台任务的结果 ----------------------------------------------------------------


class BreakingLiveRelay(LiveRelay):
    """第一次接后台输出时出错，之后照脚本来。"""

    def __init__(self, broken: httpx.Response | Exception, attaches: list[list[str]]) -> None:
        super().__init__(attaches=list(attaches))
        self.broken: httpx.Response | Exception | None = broken

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.broken is None or request.url.path != "/live/attach":
            return await super()._handle(request)
        self.requests.append((request.url.path, {}))
        broken, self.broken = self.broken, None
        if isinstance(broken, Exception):
            raise broken
        return broken


FINISHED_TURN = [
    runtime({"background_tasks": [bg_task("a", "completed"), bg_task("b")]}),
    _text("A 做完了"),
    _chunk(None, usage=USAGE),
    runtime({"turn_end": {"merged": False}}),
]


@pytest.mark.parametrize(
    "broken",
    [
        # 结果已经送出一次才断：重连后驱动补发同一个回合，不能再送一遍。
        lambda: httpx.Response(200, content=breaking(FINISHED_TURN, httpx.ReadError("reset"))),
        lambda: httpx.Response(200, content=breaking(FINISHED_TURN, httpx.ReadTimeout("quiet"))),
        lambda: httpx.Response(500, text="driver restarting"),
        lambda: httpx.ConnectError("refused"),
    ],
    ids=["dropped", "silent", "http_500", "refused"],
)
async def test_background_results_survive_a_broken_connection(
    db_engine: AsyncEngine, db_session: AsyncSession, broken: Any
) -> None:
    bot, relay_row = await feishu_bot(db_session)
    background = await make_run(db_session, bot, relay_row)
    ending = {"state": "finished", "tasks": [bg_task("b", "completed")]}
    relay = BreakingLiveRelay(
        broken(), [[*FINISHED_TURN, runtime({"background_end": ending}), DONE]]
    )
    watch = await system_task(
        db_session, bot, background_runs.WATCH_KIND, {"run_id": background.id}
    )
    await BackgroundWatchHandler(reconnect=(0.01,)).run(
        build_ctx(db_engine, watch, relay_client_factory=relay.client)
    )
    assert len(relay.bodies("/live/attach")) == 2
    done = await tasks.get(db_session, watch.id)
    assert done is not None and (done.status, done.error_code) == ("succeeded", None)
    await db_session.refresh(background)
    assert (background.state, background.turns) == ("finished", 1)
    [reply] = [i for i in await outbox_items(db_session) if "markdown" in i.payload]
    assert reply.payload["markdown"] == msg("background_done_prefix", which="①") + "\n\nA 做完了"


async def test_watching_past_the_deadline_is_an_ordinary_relay_error() -> None:
    """观察任务只认 RelayError 来重连：等到总时限也要报成它，不能把超时原样抛出去。"""

    async def endless() -> AsyncIterator[bytes]:
        yield b": keepalive\n\n"
        await asyncio.Event().wait()

    relay = BreakingLiveRelay(httpx.Response(200, content=endless()), [])
    client = relay.client()
    try:
        with pytest.raises(RelayError, match="总时长"):
            async with asyncio.timeout(5):
                async for _ in client.live_attach(str(uuid.uuid4()), total_timeout=0.05):
                    pass
    finally:
        await client.aclose()


# ---- 账号与模型状态 ----------------------------------------------------------------

LOGIN_PROBLEMS = [
    ("Your account is on hold and can't use this service.", "account_restricted"),
    ("Not logged in · Please run /login", "authentication_error"),
]


@pytest.mark.parametrize(("reason", "code"), LOGIN_PROBLEMS)
async def test_account_problems_are_recorded_even_when_the_turn_names_its_model(
    db_engine: AsyncEngine, db_session: AsyncSession, reason: str, code: str
) -> None:
    """业务系统指定模型的一轮：坏掉的是账号，不能当成模型自己的问题放过，否则下次还会选中它。"""
    _, relay, _, client, _ = await _setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="分析一下",
        request_id="req-1",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    await _trigger_sent(db_session, row)
    await _run(db_engine, await _claim(db_session), relay=RefusingRelay(reason))
    await db_session.refresh(relay)
    assert relay.model_health is not None
    assert relay.model_health["requested_model"] == "claude-haiku-4-5"
    assert (relay.health_status, relay.model_health["error_code"]) == ("auth_fail", code)


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("You have reached your usage limit for this week", "quota_limited"),
        ("Too many requests, slow down", "rate_limited"),
    ],
)
async def test_limits_hit_by_a_named_model_leave_the_instance_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, reason: str, code: str
) -> None:
    """限额、限流只怪那一轮指定的模型，不连累同一实例上的其他员工；没指定时才记到实例上。"""
    bot, relay, _, client, _ = await _setup(db_session)
    relay.health_status = "healthy"
    await db_session.commit()
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="分析一下",
        request_id="req-1",
        model="claude-haiku-4-5",
    )
    await db_session.commit()
    await _trigger_sent(db_session, row)
    await _run(db_engine, await _claim(db_session), relay=RefusingRelay(reason))
    await db_session.refresh(relay)
    assert (relay.health_status, relay.model_health) == ("healthy", None)

    task = await chat_task(db_session, bot, "再查一下", sender="ou_alice", chat_id="p2p-alice")
    await run(db_engine, task, RefusingRelay(reason))
    await db_session.refresh(relay)
    assert relay.model_health is not None
    assert (relay.health_status, relay.model_health["error_code"]) == ("down", code)
