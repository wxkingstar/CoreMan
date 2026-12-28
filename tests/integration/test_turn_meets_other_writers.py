"""一轮对话正要动某一行时，别的操作（停止、撤回、收尸、又一条答复）恰好先占住了它。

先后由数据库的锁定死：先来的拿着锁不提交，确认这一轮停在这把锁上，再放开先来的。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import (
    Bot,
    ChatLog,
    HumanCollaboration,
    InboundEvent,
    OutboxItem,
    Task,
)
from coreman.core.db.session import make_session_factory
from coreman.core.i18n.messages import msg
from coreman.runtime.scheduler.reaper import reap_lost_tasks
from tests.fakes.fake_relay import FakeRelay
from tests.integration import test_human_collaboration as asks
from tests.integration.lockstep import at_once
from tests.integration.test_busy_merge import _age, _claim, _done, _row, _say, _sent
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_steering import (
    SteerRelay,
    _cards,
    _seed,
    _start,
    _tell,
    fast,  # noqa: F401 不等真实的轮询间隔
)
from tests.integration.worker_helpers import seed_bot

TIMEOUT = 15


async def _stuck_behind(engine: AsyncEngine, holder: AsyncSession, turn: asyncio.Task[Any]) -> None:
    """等到有连接停在 `holder` 的锁上；这一轮先跑完了说明它没等，直接失败。"""
    pid = await holder.scalar(text("SELECT pg_backend_pid()"))
    async with asyncio.timeout(TIMEOUT), make_session_factory(engine)() as probe:
        while not await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND :pid = ANY(pg_blocking_pids(pid))"
            ),
            {"pid": pid},
        ):
            await probe.rollback()
            assert not turn.done(), "没等先来的做完就过去了"
            await asyncio.sleep(0.01)


async def _after(engine: AsyncEngine, first: AsyncSession, turn: asyncio.Task[Any]) -> None:
    """`first` 做完了还没提交：`turn` 要等它提交，再接着跑完。"""
    try:
        await _stuck_behind(engine, first, turn)
        await first.commit()
        await asyncio.wait_for(turn, TIMEOUT)
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


def _go(call: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    return asyncio.create_task(call)


# ---- 排队的、中途补的消息 -----------------------------------------------------


async def test_a_message_withdrawn_while_the_batch_is_collected_is_left_out(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    await _say(db_session, bot, "现在什么进展")
    dropped = await _say(db_session, bot, "推荐码也删除")
    await _say(db_session, bot, "做完告诉我")
    await _done(db_session, first)
    head = await _claim(db_session)
    assert head is not None
    relay = FakeRelay("normal")

    async with make_session_factory(db_engine)() as clicking:
        # 他点了「放弃这条」，还没写完。
        await tasks.finish(clicking, dropped.id, status="cancelled", error_code="user_dropped")
        await _after(db_engine, clicking, _go(run(db_engine, head, relay)))

    sent = _sent(relay)
    assert "现在什么进展" in sent and "做完告诉我" in sent
    assert "推荐码也删除" not in sent
    row = await _row(db_session, dropped)
    assert (row.error_code, row.result) == ("user_dropped", None)


async def test_a_wait_chosen_just_as_the_turn_is_claimed_is_not_asked_again(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """排了很久的一条刚被认领，他点的「等它做完」正写进来：照着做，不再问还要不要做。"""
    bot, _, _ = await seed_bot(db_session)
    first = await _say(db_session, bot, "先做这个")
    waiting = await _say(db_session, bot, "现在什么进展")
    await _age(db_session, waiting, 25)
    await _done(db_session, first)
    offered = [card.id for card in await _cards(db_session)]
    relay = FakeRelay("normal")

    async with make_session_factory(db_engine)() as clicking:
        # 点击先读到它还在排队，随后它才被认领。
        mine = await clicking.get(Task, waiting.id)
        assert mine is not None and mine.status == "queued"
        head = await _claim(db_session)
        assert head is not None and head.id == waiting.id
        mine.payload = {**mine.payload, "busy_wait": True}
        await clicking.flush()
        await _after(db_engine, clicking, _go(run(db_engine, head, relay)))

    assert "现在什么进展" in _sent(relay)
    assert (await _row(db_session, waiting)).status == "succeeded"
    assert [card.id for card in await _cards(db_session)] == offered


async def test_a_note_withdrawn_as_the_model_reads_it_does_not_join_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _seed(db_session)
    relay = SteerRelay(wait=99)
    head, turn = await _start(db_engine, db_session, relay, bot)
    note = await _tell(db_engine, db_session, bot, "只看本月的")
    await asyncio.wait_for(relay.steered.wait(), TIMEOUT)

    async with make_session_factory(db_engine)() as clicking:
        await tasks.finish(clicking, note.id, status="cancelled", error_code="user_dropped")
        relay.release.set()
        await _after(db_engine, clicking, turn)

    row = await _row(db_session, note)
    assert (row.error_code, row.result) == ("user_dropped", None)
    # 这一轮断了重做时也不会再带上它，进度里不说「已读到」。
    assert not (await _row(db_session, head)).payload.get("merged")
    stream = await stream_of(db_session, head.id)
    assert msg("steered_line", text="只看本月的") not in stream.thinking_md


async def test_a_joined_note_keeps_what_a_tool_call_just_recorded_on_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """这一轮的工具调用（在接口进程里）和补的话同时往这一轮上记：两样都要在。"""
    bot = await _seed(db_session)
    relay = SteerRelay(wait=99)
    head, turn = await _start(db_engine, db_session, relay, bot)
    await _tell(db_engine, db_session, bot, "只看本月的")
    await asyncio.wait_for(relay.steered.wait(), TIMEOUT)

    async with make_session_factory(db_engine)() as tool:
        mine = await tool.get(Task, head.id, with_for_update=True)
        assert mine is not None
        mine.payload = {**mine.payload, "collaboration_budget": {"search": 3}}
        await tool.flush()
        relay.release.set()
        await _after(db_engine, tool, turn)

    payload = (await _row(db_session, head)).payload
    assert payload["collaboration_budget"] == {"search": 3}
    assert [m["text"] for m in payload["merged"]] == ["只看本月的"]


# ---- 开轮 ---------------------------------------------------------------------


async def test_a_turn_already_written_off_is_not_sent_to_the_model(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """开轮等员工那一行时心跳断了、被当成掉线收走：等它收完就不再开，对话记录只有一条。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    relay = FakeRelay("normal")
    factory = make_session_factory(db_engine)

    async def start() -> None:
        # 开不了轮按出错抛给工作进程的主循环，由它收尾。
        with contextlib.suppress(ValueError):
            await run(db_engine, task, relay)

    async with factory() as admin, factory() as reaper:
        await admin.scalar(select(Bot).where(Bot.id == bot.id).with_for_update(key_share=True))
        turn = _go(start())
        try:
            await _stuck_behind(db_engine, admin, turn)
            late = datetime.now(UTC) + timedelta(minutes=5)
            assert await reap_lost_tasks(reaper, late, chat_logs_factory=factory) == 1
            await admin.commit()
        except BaseException:
            turn.cancel()
            raise
        await _after(db_engine, reaper, turn)

    assert relay.requests == []
    row = await _row(db_session, task)
    assert (row.status, row.error_code) == ("failed", "worker_lost")
    logs = await db_session.scalars(select(ChatLog.status).where(ChatLog.task_id == task.id))
    assert len(logs.all()) == 1


# ---- 向同事求助 ---------------------------------------------------------------


async def _asked(session: AsyncSession, engine: AsyncEngine) -> tuple[Bot, HumanCollaboration]:
    """群里已经问了同事，在等他引用回复。"""
    bot, origin, helper, _, task = await asks.setup(session)
    row = await asks.register(session, task, origin, helper)
    await asks.handoff(session, engine, task, row)
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    return bot, row


async def _reply(session: AsyncSession, bot: Bot, said: str) -> Task:
    return await asks.inbound_task(
        session,
        bot,
        said,
        sender="expert-id",
        chat_type="group",
        chat_id="group",
        parent="om_ask",
    )


async def _continuing(
    session: AsyncSession, engine: AsyncEngine
) -> tuple[Bot, HumanCollaboration, Task]:
    """同事答完了，接着做的那一轮已被认领、还没开跑。"""
    bot, row = await _asked(session, engine)
    await run(engine, await _reply(session, bot, "口径=在库-锁定"), FakeRelay("normal"))
    await session.refresh(row)
    turn = await _claim(session)
    assert turn is not None and turn.id == row.resume_task_id
    return bot, row, turn


async def _stop(session: AsyncSession, bot: Bot) -> None:
    """提问人发了停止。"""
    assert await human.stop_for(session, bot.id, "group", "asker-id") == 1


async def _state(session: AsyncSession, row: HumanCollaboration) -> tuple[str, str | None]:
    await session.refresh(row)
    return row.status, row.error


async def test_a_reply_arriving_as_the_ask_is_stopped_does_not_restart_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, row = await _asked(db_session, db_engine)
    reply = await _reply(db_session, bot, "口径=在库-锁定")
    async with make_session_factory(db_engine)() as stopping:
        await _stop(stopping, bot)
        await _after(db_engine, stopping, _go(run(db_engine, reply, FakeRelay("normal"))))

    assert await _state(db_session, row) == ("cancelled", "发起人已停止")
    assert row.resume_task_id is None
    assert "已结束" in str(await asks.final_text(db_session, reply.id))
    assert await _claim(db_session) is None


async def test_two_replies_at_once_count_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, row = await _asked(db_session, db_engine)
    replies = [await _reply(db_session, bot, said) for said in ("口径=在库-锁定", "补充一句")]
    await at_once(
        db_engine,
        select(HumanCollaboration.id).where(HumanCollaboration.id == row.id),
        *(run(db_engine, reply, FakeRelay("normal")) for reply in replies),
    )

    assert (await _state(db_session, row))[0] == "resuming"
    assert row.response == "口径=在库-锁定"
    first, second = [str(await asks.final_text(db_session, r.id)) for r in replies]
    assert "已转交" in first and "无需重复" in second
    event = await db_session.get(InboundEvent, row.reply_event_id)
    assert event is not None and event.id == replies[0].inbound_event_id


async def test_a_continuation_stopped_before_it_starts_is_not_run(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, row, turn = await _continuing(db_session, db_engine)
    relay = FakeRelay("normal")
    async with make_session_factory(db_engine)() as stopping:
        await _stop(stopping, bot)
        await _after(db_engine, stopping, _go(run(db_engine, turn, relay)))

    assert relay.requests == []
    assert await _state(db_session, row) == ("cancelled", "发起人已停止")
    done = await _row(db_session, turn)
    assert (done.status, done.error_code) == ("cancelled", "collaboration_inactive")
    # 停止那边已经回过话：没开过的这一轮不再另说一遍。
    assert await asks.final_text(db_session, turn.id) is None


async def test_a_continuation_stopped_as_it_finishes_stays_stopped(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """续跑刚写完，提问人的停止先到一步：这次求助记成已停止，不记成办完了。"""
    bot, row, turn = await _continuing(db_session, db_engine)
    relay = SteerRelay(wait=99)
    running = _go(run(db_engine, turn, relay))
    try:
        await asyncio.wait_for(relay.streaming.wait(), TIMEOUT)
        async with make_session_factory(db_engine)() as stopping:
            await _stop(stopping, bot)
            relay.release.set()
            await _after(db_engine, stopping, running)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    assert await _state(db_session, row) == ("cancelled", "发起人已停止")
    assert (await _row(db_session, turn)).status == "cancelled"


async def test_a_colleague_removed_as_the_turn_hands_off_is_not_asked(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """登记了求助的一轮正要收尾，管理员把这位同事移出名单：不再去打扰他。"""
    _, origin, helper, partner, task = await asks.setup(db_session)
    row = await asks.register(db_session, task, origin, helper)
    async with make_session_factory(db_engine)() as admin:
        await human.cancel_partner(admin, partner, "该同事已不在协作名单中")
        await admin.flush()
        await _after(db_engine, admin, _go(run(db_engine, task, FakeRelay("normal"))))

    await db_session.refresh(row)
    assert (row.status, row.error) == ("cancelled", "该同事已不在协作名单中")
    asked = await db_session.scalar(
        select(OutboxItem.id).where(OutboxItem.dedupe_key == f"human-collaboration:{row.id}:ask")
    )
    assert asked is None
    # 没有转告，回复里也不能说已经问了。
    stream = await stream_of(db_session, task.id)
    assert "库存专家" not in (stream.final_text or "")
