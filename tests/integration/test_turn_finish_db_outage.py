"""收尾时库断几秒：回答已经写完，等库恢复后照常记成功、写上终稿，不让人再发一次。

真的 `ChatTaskHandler` 接脚本化的节点，经可掐断的代理连测试库；断开的时刻由包一层的收尾步骤定，
恢复的时刻由等待时的退避触发（不真的睡）。`WorkerService` 自己直连测试库，处理器抛出来时它总能
记下失败——修复前用户看到的就是它写的那句「没有做完」。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import chat_logs
from coreman.core.chat.content import BuiltContent, ContentBuilder
from coreman.core.db import outage
from coreman.core.db.models import (
    ChatLog,
    CronRun,
    InteractionState,
    OutboxItem,
    Task,
    TaskStream,
    WorkTask,
)
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.i18n.messages import msg
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from coreman.runtime.worker.cron_handler import CronRunHandler
from coreman.runtime.worker.service import WorkerService
from coreman.runtime.worker.stream_writer import StreamWriter
from tests.fakes.db_proxy import DatabaseProxy, database_proxy
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot

ANSWER = "你好，世界\n\n。"


class Blip:
    """一次短时断库：`cut` 掐断，处理器等待恢复时的第二次退避把库接回来。"""

    def __init__(self, proxy: DatabaseProxy) -> None:
        self.proxy = proxy
        self.cuts = 0
        self.waits = 0
        self.restores = True

    async def cut(self) -> None:
        """只在第一次走到时断。"""
        if not self.cuts:
            self.cuts += 1
            await self.proxy.cut()

    async def sleep(self, _seconds: float) -> None:
        self.waits += 1
        if self.waits == 2 and self.restores:
            await self.proxy.restore()

    def before(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        """让 `owner.name` 第一次被调用时先断库。"""
        real: Callable[..., Any] = getattr(owner, name)

        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            await self.cut()
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapped)


@pytest.fixture
async def blip(migrated_database: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Blip]:
    async with database_proxy(migrated_database) as proxy:
        blip = Blip(proxy)
        monkeypatch.setattr(outage, "asyncio", SimpleNamespace(sleep=blip.sleep))
        yield blip


async def _turn(
    db_engine: AsyncEngine,
    session: AsyncSession,
    proxy: DatabaseProxy,
    scenario: str = "normal",
    handler: ChatTaskHandler | None = None,
) -> tuple[Task, TaskStream]:
    bot, _, _ = await seed_bot(session)
    task = await chat_task(session, bot, "改一下代码")
    task_id = task.id
    engine = make_engine(proxy.url)
    try:
        ctx = build_ctx(engine, task, relay_client_factory=lambda _r: FakeRelay(scenario).client())
        service = WorkerService(port=0, handlers={"chat": handler or ChatTaskHandler()})
        await service._run(ctx)
        await ctx.chat_logs.drain(5)
        await service._engine.dispose()
    finally:
        await engine.dispose()
    session.expire_all()
    row = await tasks.get(session, task_id)
    stream = await session.get(TaskStream, task_id, populate_existing=True)
    assert row is not None and stream is not None
    return row, stream


def _done(row: Task, stream: TaskStream) -> None:
    final = stream.final_text or ""
    assert (row.status, row.error_code) == ("succeeded", None)
    assert stream.is_complete
    assert ANSWER in final and final.endswith(msg("done_suffix"))
    assert "没有做完" not in final


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (ChatTaskHandler, "_record_final"),
        # 事务中途断开，而且断开的异常被「写对话记录失败不影响对话」那一层吞掉。
        (chat_logs, "_finish"),
        (ChatTaskHandler, "_postprocess_rate_limit"),
        (StreamWriter, "complete"),
    ],
    ids=["before_recording", "while_recording", "after_recording", "before_final_text"],
)
async def test_a_blip_while_settling_still_ends_with_the_full_answer(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
    owner: Any,
    name: str,
) -> None:
    blip.before(monkeypatch, owner, name)
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    assert blip.cuts == 1
    _done(row, stream)
    log = (await db_session.execute(select(ChatLog))).scalar_one()
    assert log.status == "success" and ANSWER in (log.response_content or "")
    # 没有另发一条「没做完」，也没有重复的回复。
    assert (await db_session.scalars(select(OutboxItem))).all() == []


def _lost_reply() -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError("COMMIT", None, ConnectionResetError(), connection_invalidated=True)


def _lose_first_reply(monkeypatch: pytest.MonkeyPatch, *steps: str) -> list[int]:
    """`steps` 各步第一遍都提交成功、但回执丢了（对调用方就是提交时断开）；返回各遍的次序。"""
    real, seen, runs = outage.retry, set[str](), list[int]()

    async def retry(op: Any, *, what: str, wait: float = outage.WAIT_SECONDS) -> Any:
        async def once() -> Any:
            result = await op()
            if what in steps:
                runs.append(2 if what in seen else 1)
                if what not in seen:
                    seen.add(what)
                    raise _lost_reply()
            return result

        return await real(once, what=what, wait=wait)

    monkeypatch.setattr(outage, "retry", retry)
    return runs


async def test_a_result_saved_just_before_the_drop_is_not_taken_for_someone_elses(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """终态、终稿其实写进去了、只是回执没收到：重跑时认得出是自己写的，照常收尾。"""
    runs = _lose_first_reply(monkeypatch, "finalize", "stream_complete")
    blip.restores = False
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    assert runs == [1, 2, 1, 2]
    _done(row, stream)
    assert len((await db_session.scalars(select(ChatLog))).all()) == 1


async def test_a_turn_already_reaped_is_left_alone(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """断库期间被看护收走的：恢复后不改它的终态，也不改写已经告诉用户的话。"""
    real = blip.sleep

    async def reaped(seconds: float) -> None:
        if blip.waits == 0:
            task_id = await db_session.scalar(select(Task.id))
            assert task_id is not None
            await tasks.finish(db_session, task_id, status="failed", error_code="worker_lost")
            await db_session.commit()
        await real(seconds)

    monkeypatch.setattr(outage, "asyncio", SimpleNamespace(sleep=reaped))
    blip.before(monkeypatch, ChatTaskHandler, "_record_final")
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    assert (row.status, row.error_code) == ("failed", "worker_lost")
    assert ANSWER not in (stream.final_text or "")


async def test_a_question_asked_during_the_blip_still_gets_its_card(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blip.before(monkeypatch, ChatTaskHandler, "_open_choice")
    row, stream = await _turn(db_engine, db_session, blip.proxy, "ask_user")
    assert row.status == "succeeded" and stream.is_complete and stream.pending_card
    states = (await db_session.scalars(select(InteractionState))).all()
    assert [state.status for state in states] == ["open"]


async def test_staged_writes_are_still_handed_over_after_the_blip(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """终稿之后才断：这一轮暂存的写操作照样交出去等人确认，不会悄悄丢掉。"""
    handed: list[bool] = []
    real = systems_confirm.release

    async def release(session: AsyncSession, *args: Any, **kwargs: Any) -> bool:
        await blip.cut()
        result = await real(session, *args, **kwargs)
        handed.append(kwargs["send"])
        return result

    monkeypatch.setattr(systems_confirm, "release", release)
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    _done(row, stream)
    assert handed == [True]


@pytest.mark.parametrize("recorded", [False, True], ids=["not_recorded", "recorded"])
async def test_an_outage_beyond_the_limit_says_what_really_happened(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
    recorded: bool,
) -> None:
    """超过上限仍连不上：结果没记上的说明是数据库的问题；已经记成功的照样给完整的终稿。"""
    blip.restores = False
    monkeypatch.setattr(outage, "FAIL_RECORD_SECONDS", 0.0)
    owner: Any = StreamWriter if recorded else ChatTaskHandler
    blip.before(monkeypatch, owner, "complete" if recorded else "_record_final")
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    if recorded:
        _done(row, stream)
    else:
        final, notice = stream.final_text or "", msg("task_db_unavailable", task_id=row.id)
        assert (row.status, row.error_code) == ("failed", outage.ERROR_CODE)
        assert final.endswith(notice)


async def test_an_attachment_that_could_not_be_read_is_explained_after_the_blip(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    runtime_settings: None,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """附件拿不到、没去问模型的那一轮也一样：说明写进去了、只是回执没收到，照样给到用户。"""
    said = "附件没取到"

    async def build(*_args: Any, **_kwargs: Any) -> BuiltContent:
        return BuiltContent([], "", "file", None, None, failed=said, failed_code="media_failed")

    commits = _lose_first_reply(monkeypatch, "content_rejected")
    blip.restores = False
    monkeypatch.setattr(ContentBuilder, "build", build)
    row, stream = await _turn(db_engine, db_session, blip.proxy)
    assert commits == [1, 2]
    assert (row.status, row.error_code) == ("failed", "media_failed")
    assert stream.is_complete and stream.final_text == said


async def test_a_dispatched_task_is_not_created_twice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """调度员的决定已经记下、只是回执没收到：不再建一遍任务，群里照样说交给了谁。"""
    from tests.integration.test_group_dispatch import _dispatch_turn, plan

    commits = _lose_first_reply(monkeypatch, "dispatch")
    monkeypatch.setattr(outage, "_FIRST_DELAY", 0.0)
    item = {"title": "查上周退货率", "assignee": "data_bot", "summary": "查退货率", "brief": "查"}
    _, _, stream, decision, _, _ = await _dispatch_turn(
        db_engine,
        db_session,
        monkeypatch,
        plan(action="create", reason="有人问数据", tasks=[{**item, "track": True}]),
        mode="on",
    )
    assert commits == [1, 2]
    (task,) = (await db_session.scalars(select(WorkTask))).all()
    assert decision.dispatch["codes"] == [task.code]
    assert task.code in stream.final_text


async def test_a_scheduled_run_is_delivered_after_the_blip(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    blip: Blip,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """定时任务跑完、收尾时断库：恢复后照常记成功并推送一次。"""
    from tests.integration.test_cron_handler import claim
    from tests.integration.test_cron_scheduler import job

    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    blip.before(monkeypatch, CronRunHandler, "_finish")
    engine = make_engine(blip.proxy.url)
    try:
        ctx = build_ctx(engine, task, relay_client_factory=lambda _r: FakeRelay("normal").client())
        await CronRunHandler().run(ctx)
    finally:
        await engine.dispose()
    run = (await db_session.scalars(select(CronRun))).one()
    assert run.status == "success" and run.reply == ANSWER
    (item,) = (await db_session.scalars(select(OutboxItem))).all()
    assert ANSWER in item.payload["markdown"]
