"""一轮对话按员工和平台的设置派出去：会话留多久、思考深度、工作目录、底座、时限，以及第一帧。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.db.models import ChatLog, ChatSession, Setting, TaskStream
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.runtime_nodes.transport import TOTAL_TIMEOUT_EXTENSION
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import seed_bot


@pytest.mark.parametrize(
    ("kept_hours", "idle_hours", "resumed"),
    [(24, 30, False), (240, 100, True)],
    ids=["shorter_than_default", "longer_than_default"],
)
async def test_a_conversation_is_kept_for_as_long_as_the_platform_is_set_to(
    db_engine, db_session, kept_hours, idle_hours, resumed
):
    bot, _, _ = await seed_bot(db_session)
    db_session.add(Setting(key="session_ttl_hours", value=kept_hours))
    await db_session.commit()
    relay = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "你好"), relay)
    await db_session.execute(
        update(ChatSession).values(last_active_at=datetime.now(UTC) - timedelta(hours=idle_hours))
    )
    await db_session.commit()
    await run(db_engine, await chat_task(db_session, bot, "接着说"), relay)
    first, second = (request["session_id"] for request in relay.requests)
    assert (first == second) is resumed


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("vllm/claude-sonnet-4-6", "low"),
        ("codex/gpt-5.5", "high"),
        ("vllm/claude-sonnet-4-6", None),
    ],
    ids=["claude", "codex", "not_set"],
)
async def test_the_employees_thinking_effort_goes_to_the_model(
    db_engine, db_session, model, effort
):
    bot, _, _ = await seed_bot(db_session, model=model, effort=effort)
    relay = FakeRelay("normal")
    await run(db_engine, await chat_task(db_session, bot, "你好"), relay)
    # 没设档位的不带这个字段，由命令行自己定。
    assert relay.requests[0].get("effort") == effort
    assert ("effort" in relay.requests[0]) is (effort is not None)


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_a_turn_runs_in_the_employees_directory_on_its_own_backend(
    db_engine, db_session, provider
):
    model = {"claude": "vllm/claude-sonnet-4-6", "codex": "codex/gpt-5.5"}[provider]
    bot, _, _ = await seed_bot(db_session, model=model)
    # 正文里带着 Codex 驱动报错的固定写法：只有 Codex 员工的这一轮算失败。
    relay = FakeRelay("codex_error")
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, relay)
    [request] = relay.requests
    assert (request["working_dir"], request["model"]) == (bot.working_dir, model)
    # 轮数上限只有 Claude 的驱动认。
    assert ("max_turns" in request) is (provider == "claude")
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log.status == {"claude": "success", "codex": "error"}[provider]


class WatchedRelay(FakeRelay):
    """请求到达的那一刻，记下它声明的时限和用户此时看得到的内容。"""

    def __init__(self, engine) -> None:  # type: ignore[no-untyped-def]
        super().__init__("normal")
        self.factory = make_session_factory(engine)
        self.limits: dict[str, Any] = {}
        self.shown: str | None = None

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.limits = dict(request.extensions)
        async with self.factory() as session:
            self.shown = await session.scalar(select(TaskStream.thinking_md))
        return await super()._handle(request)


async def test_the_user_sees_it_thinking_before_the_model_is_asked(db_engine, db_session):
    bot, _, _ = await seed_bot(db_session)
    relay = WatchedRelay(db_engine)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, relay)
    assert msg("thinking_start") in (relay.shown or "")
    assert (await stream_of(db_session, task.id)).is_complete


async def test_a_turn_may_run_as_long_as_the_employee_is_set_to(db_engine, db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.sse_timeout_seconds = 5400
    await db_session.commit()
    relay = WatchedRelay(db_engine)
    await run(db_engine, await chat_task(db_session, bot, "跑个长任务"), relay)
    assert relay.limits[TOTAL_TIMEOUT_EXTENSION] == 5400
    # 整轮可以很长，但中间两分钟没有一个字节就当流断了。
    assert relay.limits["timeout"]["read"] == 120
