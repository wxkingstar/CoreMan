"""换到另一种底座之后的第一轮：开轮之前写接续摘要。部署没配摘要模型时，开轮与以前完全一样。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import sessions
from coreman.core.db.models import Bot, ChatLog, ChatSession
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.handoff_helpers import (
    SUMMARY,
    StubSummarizer,
    fresh_breaker,  # noqa: F401  fixture
)
from tests.integration.test_chat_handler import chat_task, seed_bot
from tests.integration.worker_helpers import build_ctx

QUESTIONS = ("第一问", "第二问", "第三问", "第四问")


async def run(  # type: ignore[no-untyped-def]
    engine: AsyncEngine, task, relay: FakeRelay, summarizer: Any = None
):
    """跑一轮；`summarizer` 是部署配置的摘要模型（默认没配）。"""
    ctx = build_ctx(
        engine,
        task,
        relay_client_factory=lambda _r: relay.client(),
        **({"handoff_summarizer": summarizer} if summarizer is not None else {}),
    )
    await asyncio.wait_for(ChatTaskHandler().run(ctx), 30)
    await ctx.chat_logs.drain(5)
    return ctx


async def session_row(db_session: AsyncSession, bot: Bot, key: str = "zs") -> ChatSession:
    row = await db_session.get(ChatSession, (bot.id, key), populate_existing=True)
    assert row is not None
    return row


async def from_another_backend(
    db_engine: AsyncEngine, db_session: AsyncSession, **bot: Any
) -> tuple[Bot, FakeRelay, uuid.UUID]:
    """员工聊过四轮，然后从另一种底座换到了现在这一种：原生会话带不过来，会话键换了新的 relay
    会话、等着首轮的文字续接。返回（员工，假 relay，被留在身后的那个 relay 会话）。"""
    seeded, _, _ = await seed_bot(db_session, **bot)
    fake = FakeRelay("normal")
    for question in QUESTIONS:
        await run(db_engine, await chat_task(db_session, seeded, question), fake)
    row = await session_row(db_session, seeded)
    behind = row.relay_session_id
    # 那四轮当作是在另一种底座上聊的：换运行时把它记进沿革，换到现在的底座。
    row.backend = "codex"
    await sessions.carry_over(db_session, seeded.id, backend="claude", keep=set())
    await db_session.commit()
    row = await session_row(db_session, seeded)
    assert sessions.handoff_target(row) == behind
    return seeded, fake, behind


async def test_first_turn_on_another_backend_gets_its_summary_written_before_it_opens(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, fake, behind = await from_another_backend(db_engine, db_session)
    asked_at: list[tuple[int, str]] = []

    class Probing(StubSummarizer):
        async def summarize(self, transcript: str) -> str | None:
            # 等摘要的时候：这一轮还没派给运行时；没有人占着员工的行（另一条连接能立即锁住它）。
            async with db_engine.connect() as other:
                await other.execute(
                    text("SELECT 1 FROM bots WHERE id = :id FOR UPDATE NOWAIT"), {"id": bot.id}
                )
                await other.rollback()
            asked_at.append((len(fake.requests), transcript))
            return await super().summarize(transcript)

    stub = Probing()
    fake.scenario = "error_finish"
    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)

    ((sent_before, transcript),) = asked_at
    assert sent_before == len(QUESTIONS) and "第一问" in transcript and "第四问" in transcript
    # 这一轮没成功：摘要留在会话上，下一轮直接用，不再问摘要模型。
    row = await session_row(db_session, bot)
    assert row.handoff_summary == SUMMARY and row.handoff_summary_for == behind
    fake.scenario = "normal"
    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)
    assert len(stub.transcripts) == 1
    # 首轮成功：和续接记号一起清掉；之后的轮次不再查、不再问。
    row = await session_row(db_session, bot)
    assert (row.inherited_from, row.handoff_summary, row.handoff_summary_for) == (None, None, None)
    await run(db_engine, await chat_task(db_session, bot, "第六问"), fake, stub)
    assert len(stub.transcripts) == 1


@pytest.mark.parametrize("case", ["hang", "error", "raises_outside"])
async def test_turn_still_runs_when_the_summary_cannot_be_written(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """摘要接口一直不回、报错，或这一步自己出了意外：这一轮照常开、照常回复。"""
    from coreman.core.chat import handoff

    bot, fake, _ = await from_another_backend(db_engine, db_session)
    monkeypatch.setattr(handoff, "TIMEOUT_SECONDS", 0.05)
    stub = StubSummarizer(hang=True) if case == "hang" else StubSummarizer(error=OSError("x"))
    if case == "raises_outside":

        async def broken(*_args: Any, **_kwargs: Any) -> str:
            raise RuntimeError("boom")

        monkeypatch.setattr(handoff, "ensure", broken)
    task = await chat_task(db_session, bot, "第五问")

    await run(db_engine, task, fake, stub)

    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.status == "success"
    assert len(fake.requests) == len(QUESTIONS) + 1


async def test_without_a_summary_model_the_step_touches_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """部署没配摘要模型（默认）：开轮前这一步不查库、不调用任何东西。"""
    from coreman.core.chat import handoff

    bot, fake, _ = await from_another_backend(db_engine, db_session)
    called: list[object] = []

    async def spy(*args: Any, **_kwargs: Any) -> str:
        called.append(args)
        return "none"

    monkeypatch.setattr(handoff, "ensure", spy)

    def no_database() -> Any:
        raise AssertionError("开轮前这一步不该碰数据库")

    ctx: Any = SimpleNamespace(
        handoff_summarizer=None,
        session_factory=no_database,
        settings_store=_Settings(called),
        task=SimpleNamespace(payload={}),
        log=SimpleNamespace(info=called.append, warning=called.append),
        cancel_event=asyncio.Event(),
    )
    await ChatTaskHandler()._prepare_handoff(ctx, SimpleNamespace(bot=bot, session_key="zs"))
    assert called == []
    # 整轮跑下来同样不调用它，发出的 SQL 也和把这一步整个去掉时一样多。
    with_step = await _statements(db_engine, await chat_task(db_session, bot, "第五问"), fake)
    assert called == []
    await _move_again(db_session, bot)

    async def skipped(*_args: Any) -> None:
        return None

    with monkeypatch.context() as patched:
        patched.setattr(ChatTaskHandler, "_prepare_handoff", skipped)
        without_step = await _statements(
            db_engine, await chat_task(db_session, bot, "第六问"), fake
        )
    assert with_step == without_step > 0
    # 对照：配了摘要模型，这一步才会读会话有效期、去看这个会话。
    ctx.handoff_summarizer = StubSummarizer()
    await ChatTaskHandler()._prepare_handoff(ctx, SimpleNamespace(bot=bot, session_key="zs"))
    assert called[0] == "session_ttl_hours" and len(called) == 2


async def _statements(  # type: ignore[no-untyped-def]
    engine: AsyncEngine, task, relay: FakeRelay
) -> int:
    """跑一轮（不配摘要模型），数这一轮在库上执行了多少条 SQL。"""
    seen: list[str] = []

    def count(*args: Any) -> None:
        seen.append(args[2])

    event.listen(engine.sync_engine, "before_cursor_execute", count)
    try:
        await run(engine, task, relay)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count)
    return len(seen)


async def _move_again(db_session: AsyncSession, bot: Bot) -> None:
    """再换一次底座：会话键又换了新的 relay 会话、等着首轮的文字续接。"""
    row = await session_row(db_session, bot)
    row.backend = "codex"
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()
    assert sessions.handoff_target(await session_row(db_session, bot)) is not None


class _Settings:
    """只认会话有效期的假设置：记下读了哪一项。"""

    def __init__(self, seen: list[Any] | None = None) -> None:
        self.seen = seen if seen is not None else []

    async def get(self, key: str, default: Any = None) -> Any:
        self.seen.append(key)
        return 48


def _handlers() -> list[type]:
    """对话流水线的全部任务处理器（`ChatTaskHandler` 和它的各级子类；模块清单同 worker 入口）。"""
    import importlib

    for name in (
        "approval_resume",
        "assistant_approvals",
        "assistant_bot_help",
        "assistant_cold_start",
        "assistant_handover",
        "assistant_jobs",
        "choice_submit",
        "credential_resume",
        "platform_turn",
    ):
        importlib.import_module(f"coreman.runtime.worker.{name}")
    found: list[type] = []
    pending: list[type] = [ChatTaskHandler]
    while pending:
        current = pending.pop()
        # 别的用例文件里为测试临时定义的子类不算。
        if current.__module__.startswith("coreman."):
            found.append(current)
        pending.extend(current.__subclasses__())
    return found


async def test_only_turns_that_carry_by_session_key_wait_for_a_summary(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """哪些轮次会在开轮前等摘要：按会话键续接的；自己指定 relay 会话的入口、个人助理、旁听
    插话、调度回合、协作的续接都不等。"""
    from coreman.core.chat import handoff
    from coreman.runtime.worker.chat.opening import OpenStage

    bot, _, _ = await seed_bot(db_session)
    called: list[tuple[str, int]] = []

    async def spy(*_args: Any, **kwargs: Any) -> str:
        called.append((kwargs["session_key"], kwargs["ttl_hours"]))
        return "none"

    monkeypatch.setattr(handoff, "ensure", spy)

    async def waits(handler: type, payload: dict[str, Any], bot_row: Any = bot) -> bool:
        called.clear()
        ctx: Any = SimpleNamespace(
            handoff_summarizer=StubSummarizer(),
            session_factory=None,
            settings_store=_Settings(),
            task=SimpleNamespace(payload=payload),
            log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
            cancel_event=asyncio.Event(),
        )
        await handler()._prepare_handoff(ctx, SimpleNamespace(bot=bot_row, session_key="zs"))
        return called == [("zs", 48)]

    handlers = _handlers()
    own_session = {h for h in handlers if h._session_info is not OpenStage._session_info}
    # 这份名单变了（新加了一种自己指定 relay 会话的入口）要回来看这条用例。
    assert {h.__name__ for h in own_session} == {
        "ChoiceSubmitHandler",
        "CredentialResumeHandler",
        "ApprovalResumeHandler",
        "AssistantHandoverHandler",
        "AssistantBotHelpHandler",
        "AssistantSubtaskHandler",
    }
    for handler in handlers:
        assert await waits(handler, {}) is (handler not in own_session), handler.__name__
    assert await waits(ChatTaskHandler, {"continue_after_limit": 1})
    assert await waits(ChatTaskHandler, {"api_task_id": "t1"})
    assert not await waits(ChatTaskHandler, {"origin": "observe"})
    assert not await waits(ChatTaskHandler, {"origin": "dispatch"})
    assert not await waits(ChatTaskHandler, {"collaboration_phase": "resume"})
    assistant = SimpleNamespace(id=bot.id, kind="assistant")
    assert not await waits(ChatTaskHandler, {}, assistant)


@pytest.mark.parametrize("reason", ["user_stop", "superseded"])
async def test_stop_or_newer_message_while_waiting_ends_the_turn_cleanly(
    db_engine: AsyncEngine, db_session: AsyncSession, reason: str
) -> None:
    """等摘要的时候用户停了这一轮、或来了新消息：这一轮按开轮前取消干净地结束、不再开流；
    摘要在后台照常写完，留给下一轮。"""
    from coreman.runtime.worker.chat.opening import HANDOFF_WRITES

    bot, fake, behind = await from_another_backend(db_engine, db_session)
    asked, release = asyncio.Event(), asyncio.Event()

    class Blocking(StubSummarizer):
        async def summarize(self, transcript: str) -> str | None:
            asked.set()
            await release.wait()
            return await super().summarize(transcript)

    task = await chat_task(db_session, bot, "第五问")
    ctx = build_ctx(
        db_engine,
        task,
        relay_client_factory=lambda _r: fake.client(),
        handoff_summarizer=Blocking(),
    )
    runner = asyncio.create_task(ChatTaskHandler().run(ctx))
    await asyncio.wait_for(asked.wait(), 10)
    assert await tasks.request_cancel(db_session, task.id, reason) is True
    await db_session.commit()
    await ctx.heartbeat()

    # 不等摘要接口：这一轮立即结束，也不当成处理器崩溃往外抛。
    await asyncio.wait_for(runner, 5)
    await ctx.chat_logs.drain(5)
    row = await tasks.get(db_session, task.id)
    assert row is not None and (row.status, row.error_code) == ("cancelled", reason)
    assert len(fake.requests) == len(QUESTIONS)
    assert len(HANDOFF_WRITES) == 1

    release.set()
    await asyncio.wait_for(asyncio.gather(*HANDOFF_WRITES), 10)
    session = await session_row(db_session, bot)
    assert session.handoff_summary == SUMMARY and session.handoff_summary_for == behind


# ---- 首轮带什么：有摘要带「摘要 + 最后三轮原文」，没有就照旧带原文 ----


async def test_first_turn_gets_the_summary_and_the_last_three_turns_instead_of_the_raw_carry(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.chat.session_carry import HANDOFF_HEADER, HANDOFF_SAME_PLACE, HEADER
    from tests.integration.worker_helpers import turn_block

    bot, fake, behind = await from_another_backend(db_engine, db_session)
    stub = StubSummarizer()
    fake.scenario = "error_finish"
    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)
    fake.scenario = "normal"
    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)

    # 首轮没成功，下一轮带的还是同一份。
    for body in fake.requests[4:6]:
        block = turn_block(body)
        assert body["session_id"] != str(behind)
        assert HANDOFF_HEADER in block and HEADER not in block
        assert f"<handoff_summary>\n{SUMMARY}\n</handoff_summary>" in block
        # 原文只有最后三轮；更早的只在摘要里。
        assert "第一问" not in block
        assert block.index("</handoff_summary>") < block.index("第二问") < block.index("第四问")
        assert block.index("第四问") < block.index(HANDOFF_SAME_PLACE)
        assert block.count("<previous_conversation>") == 1
    await run(db_engine, await chat_task(db_session, bot, "第六问"), fake, stub)
    assert "上下文续接" not in turn_block(fake.requests[6])


@pytest.mark.parametrize("case", ["off", "hang", "refused"])
async def test_first_turn_without_a_summary_carries_exactly_what_it_did_before(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """没配摘要模型（默认）、摘要接口一直不回、回的不是摘要：首轮带的那一段和以前一字不差。"""
    from coreman.core.chat import handoff
    from coreman.core.chat.session_carry import carried_context
    from tests.integration.worker_helpers import turn_block

    bot, fake, behind = await from_another_backend(db_engine, db_session)
    expected = await carried_context(
        db_session, bot_id=bot.id, session_key="zs", relay_session_ids=[behind]
    )
    assert expected is not None and all(question in expected for question in QUESTIONS)
    monkeypatch.setattr(handoff, "TIMEOUT_SECONDS", 0.05)
    stub = {
        "off": None,
        "hang": StubSummarizer(hang=True),
        "refused": StubSummarizer("抱歉，我无法处理这个请求。"),
    }[case]

    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)

    block = turn_block(fake.requests[4])
    assert expected in block and "handoff_summary" not in block
    row = await session_row(db_session, bot)
    assert (row.inherited_from, row.handoff_summary, row.handoff_summary_for) == (None, None, None)


@pytest.mark.parametrize("case", ["earlier_switch", "turned_off"])
async def test_summary_left_on_the_session_is_not_used_when_it_should_not_be(
    db_engine: AsyncEngine, db_session: AsyncSession, case: str
) -> None:
    """会话上留着为更早一次切换写的摘要（那次的首轮没成功，之后又换了一次）：不用它。部署把摘要
    模型的配置去掉之后，之前写好还没用上的摘要也不再用：首轮照旧带原文。"""
    from tests.integration.worker_helpers import turn_block

    bot, fake, behind = await from_another_backend(db_engine, db_session)
    row = await session_row(db_session, bot)
    row.handoff_summary = "留在会话上的摘要"
    row.handoff_summary_for = uuid.uuid4() if case == "earlier_switch" else behind
    await db_session.commit()
    # 为更早一次切换写的：配着摘要模型也不用（这一次的写不成，带原文）。
    stub = StubSummarizer(None) if case == "earlier_switch" else None

    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)

    block = turn_block(fake.requests[4])
    assert "留在会话上的摘要" not in block and "第一问" in block


async def test_session_resumed_natively_keeps_the_raw_text_as_the_driver_fallback(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """原生会话带过去了的会话：不写摘要，交给驱动备用的仍是对话原文。"""
    from tests.integration.worker_helpers import turn_block

    bot, _, _ = await seed_bot(db_session)
    fake = FakeRelay("normal")
    for question in QUESTIONS:
        await run(db_engine, await chat_task(db_session, bot, question), fake)
    row = await session_row(db_session, bot)
    sid = row.relay_session_id
    await sessions.carry_over(db_session, bot.id, backend="claude", keep={sid})
    await db_session.commit()
    stub = StubSummarizer()

    await run(db_engine, await chat_task(db_session, bot, "第五问"), fake, stub)

    body = fake.requests[4]
    assert stub.transcripts == [] and body["session_id"] == str(sid)
    assert "第一问" in body["resume_fallback"] and "handoff_summary" not in body["resume_fallback"]
    assert "上下文续接" not in turn_block(body)


async def test_a_turn_that_comes_while_the_summary_is_still_being_written_shares_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上一轮等摘要时被停掉、摘要还在后台写：同一个会话键的下一轮等那一份（同样最多等
    TIMEOUT_SECONDS、同样能被停掉），不再向摘要接口问第二次。"""
    from coreman.core.chat import handoff
    from coreman.runtime.worker.chat.opening import HANDOFF_WRITES

    calls: list[str] = []
    asked, release = asyncio.Event(), asyncio.Event()

    async def slow(*_args: Any, **kwargs: Any) -> str:
        calls.append(kwargs["session_key"])
        asked.set()
        await release.wait()
        return "written"

    monkeypatch.setattr(handoff, "ensure", slow)
    bot = SimpleNamespace(id=uuid.uuid4(), kind="standard")

    def ctx() -> Any:
        return SimpleNamespace(
            handoff_summarizer=StubSummarizer(),
            session_factory=None,
            settings_store=_Settings(),
            task=SimpleNamespace(payload={}),
            log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
            cancel_event=asyncio.Event(),
            cancel_reason="user_stop",
        )

    def prepare(context: Any, key: str = "zs") -> asyncio.Task[None]:
        intake = SimpleNamespace(bot=bot, session_key=key)
        return asyncio.create_task(ChatTaskHandler()._prepare_handoff(context, intake))

    first = ctx()
    waiting = prepare(first)
    await asyncio.wait_for(asked.wait(), 5)
    first.cancel_event.set()
    await asyncio.wait_for(waiting, 5)
    # 第二轮：等的是还在写的那一份。
    second = ctx()
    joined = prepare(second)
    other_key = prepare(ctx(), "ls")
    for _ in range(20):
        await asyncio.sleep(0)
    assert calls == ["zs", "ls"] and not joined.done()
    # 等的时候照样能被停掉。
    second.cancel_event.set()
    await asyncio.wait_for(joined, 5)
    # 等的上限：还在写的那一份一直不完，下一轮最多等 TIMEOUT_SECONDS。
    monkeypatch.setattr(handoff, "TIMEOUT_SECONDS", 0.05)
    await asyncio.wait_for(prepare(ctx()), 5)
    assert calls == ["zs", "ls"]
    release.set()
    await asyncio.wait_for(asyncio.gather(*HANDOFF_WRITES, other_key), 5)
    # 写完了：之后的一轮重新走一遍（ensure 自己看会话上记没记过）。
    await asyncio.wait_for(prepare(ctx()), 5)
    assert calls == ["zs", "ls", "zs"]
