"""看护进程每天叫起调度员知识库：当主才跑、带着读群对话要用的密钥，出错一轮不影响下一轮。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, tzinfo
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus.notify import asyncpg_dsn
from coreman.core.config import get_settings
from coreman.core.crypto import Cipher
from coreman.core.db.models import KnowledgeItem, KnowledgeRun
from coreman.core.kb import chats, rounds, runner
from coreman.runtime.scheduler import service
from coreman.runtime.scheduler.service import LOCK_SQL, SchedulerService
from tests.integration import test_kb_runner as kb

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_engine")

LOOP = "scheduler-knowledge"


class AtRunTime(datetime):
    """看护进程看到的时间停在每天该跑的时候，不随用例在几点跑而变。"""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        return kb.NOW.astimezone(tz)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> kb.Model:
    """假节点与假模型；群的情况要用员工的飞书密钥去问，密钥不对就问不到。"""
    node = kb.Node()
    node.session_purge = 1
    fake = kb.Model(node)
    monkeypatch.setattr(kb.rules_backup, "call_agent", node.call_agent)
    monkeypatch.setattr(rounds, "call_agent", node.call_agent)
    monkeypatch.setattr(rounds, "run_round", fake.run_round)

    async def lookup(cipher: Any, _bot: Any, chat_id: str) -> chats.Info | None:
        if not isinstance(cipher, Cipher):
            return None
        return chats.Info(name="订单对接", external=chat_id != "oc_group", humans=2)

    monkeypatch.setattr(chats, "lookup", lookup)
    return fake


async def _until(check: Callable[[], Awaitable[Any]]) -> Any:
    async with asyncio.timeout(15):
        while not (found := await check()):  # noqa: ASYNC110 等的是数据库里的状态
            await asyncio.sleep(0.01)
    return found


async def test_the_leader_compiles_the_wiki_every_day_and_survives_a_bad_round(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    model: kb.Model,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await kb.seed(db_engine)
    await kb.seed_groups(db_engine)
    monkeypatch.setattr(service, "datetime", AtRunTime)
    real, broken = runner.run_due, 1

    async def run_due(*args: Any, **kwargs: Any) -> Any:
        """头一轮撞上没预料到的错，之后照常。"""
        nonlocal broken
        if broken:
            broken -= 1
            raise RuntimeError("synthetic")
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner, "run_due", run_due)

    # 另一台先当着主：这台的循环照转，但什么都不该做。
    other = await asyncpg.connect(asyncpg_dsn(get_settings().database_url))
    assert await other.fetchval(LOCK_SQL)
    svc = SchedulerService(port=0, tick_seconds=60, leader_retry_seconds=0.02)
    rounds_done, real_sleep = 0, svc._sleep

    async def sleep(seconds: float) -> None:
        """只让知识库那条转得快；别的循环转完一轮就停着，不来搅和。"""
        nonlocal rounds_done
        name = asyncio.current_task().get_name()  # type: ignore[union-attr]
        if name == LOOP:
            rounds_done += 1
            await real_sleep(0.01)
        elif name in ("scheduler-leader", "scheduler-heartbeat"):
            await real_sleep(seconds)
        else:
            await svc._stop.wait()

    monkeypatch.setattr(svc, "_sleep", sleep)

    async def turned() -> bool:
        return rounds_done >= goal

    async def finished() -> list[KnowledgeRun]:
        rows = await db_session.scalars(
            select(KnowledgeRun)
            .where(KnowledgeRun.finished_at.is_not(None))
            .execution_options(populate_existing=True)
        )
        return list(rows)

    process = asyncio.create_task(svc.run())
    try:
        goal = 3
        await _until(turned)
        assert (broken, model.calls) == (1, [])

        await other.close()
        [run] = await _until(finished)
        assert (run.status, run.mode) == ("ok", "daily")
        # 今天跑过了，接着转也不再跑。
        goal = rounds_done + 3
        await _until(turned)
        assert len(await finished()) == 1
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(process, 15)
        if not other.is_closed():
            await other.close()

    # 群里说定的事也编进去了：读群要密钥，没带上的话群对话会被悄悄跳过。
    kinds = set(await db_session.scalars(select(KnowledgeItem.source_kind)))
    assert "group" in kinds
    assert "（群聊 2026-11-28，K-" in model.node.files[kb.LEAD_DIR]["docs/roles.md"]
    # 出错的那轮和跑成的那轮都有记录可查。
    logged = capsys.readouterr().out
    assert "knowledge_run_failed" in logged and "knowledge_run_done" in logged
