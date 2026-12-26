"""工作进程没了之后的善后：每个在等的人都有交代，一件收不好不拖累别的，要求安静的不出声。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import service as api_tasks
from coreman.core.bus import streams, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import Bot, OutboxItem, Task, TaskStream
from coreman.core.i18n.messages import msg
from coreman.core.systems_catalog import confirm, proxy
from coreman.core.work_tasks import recover
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api import test_systems_write_confirm as writes
from tests.api.test_systems_write_confirm import fake  # noqa: F401 （夹具）
from tests.integration import test_api_task_clients as api_cases
from tests.integration.test_api_tasks import _claim
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _outbox(session: AsyncSession, kind: str = "send") -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem)
        .where(OutboxItem.kind == kind)
        .order_by(OutboxItem.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _chat(session: AsyncSession, bot: Bot, chat_id: str) -> Task:
    task = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="chat",
            payload={"message": {"chat_id": chat_id, "chat_type": "single"}},
            session_key=chat_id,
        ),
    )
    assert task is not None
    return task


async def _stream(session: AsyncSession, task: Task, **values: Any) -> TaskStream:
    return await streams.create(
        session,
        **{
            "task_id": task.id,
            "bot_id": task.bot_id,
            "platform": "wecom",
            "stream_id": f"s{task.id}",
            "reply_context": {"chat_id": "chat-stream"},
            "lease_generation": 1,
            "running_since": datetime.now(UTC),
            **values,
        },
    )


async def _worker_gone(session: AsyncSession, *lost: Task) -> datetime:
    """手里有这几件的工作进程没了：心跳停在五分钟前。"""
    now = datetime.now(UTC)
    for task in lost:
        if task.status == "queued":
            task.status = "claimed"
        task.claimed_at = task.heartbeat_at = now - timedelta(minutes=5)
    await session.commit()
    return now


# ---- 任务做完了、结尾没推出去 ---------------------------------------------------


@pytest.mark.parametrize(
    ("how", "chat"),
    [
        # 流改成了主动发消息：网关不会再去改原消息。
        ({"delivery_mode": "proactive"}, "chat-stream"),
        # 流上没记会话：回退到任务来的那个会话。
        ({"delivery_mode": "proactive", "reply_context": {}}, "chat-message"),
        # 还能改原消息的：由网关把结尾推上去，不另发一条。
        ({}, None),
    ],
)
async def test_a_finished_answer_that_can_no_longer_be_streamed_is_sent_as_a_message(
    db_session: AsyncSession, how: dict[str, Any], chat: str | None
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await _chat(db_session, bot, "chat-message")
    stream = await _stream(db_session, task, **how)
    await streams.update(db_session, task.id, pending_text="查好了，一共 3 单")
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    later = datetime.now(UTC) + timedelta(seconds=90)
    assert await reaper.recover_terminal_streams(db_session, later) == 1
    await db_session.commit()
    await db_session.refresh(stream)
    assert stream.is_complete and stream.final_text == "查好了，一共 3 单"
    sent = [(i.target, i.payload["markdown"], i.bot_id) for i in await _outbox(db_session)]
    expected = [({"chat_id": chat}, "查好了，一共 3 单", bot.id)] if chat else []
    assert sent == expected
    # 再巡检一次：不重复发。
    assert await reaper.recover_terminal_streams(db_session, later) == 0
    await db_session.commit()
    assert len(await _outbox(db_session)) == len(expected)


async def test_every_unfinished_ending_of_one_employee_is_sent(db_session: AsyncSession) -> None:
    """同一位员工有两件都停在结尾：两个会话各收到自己的那份，不会只发出一条。"""
    bot, _, _ = await seed_bot(db_session)
    for number in (1, 2):
        task = await _chat(db_session, bot, f"chat-{number}")
        await _stream(
            db_session,
            task,
            delivery_mode="proactive",
            reply_context={"chat_id": f"chat-{number}"},
        )
        await streams.update(db_session, task.id, pending_text=f"答复 {number}")
        await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    later = datetime.now(UTC) + timedelta(seconds=90)
    assert await reaper.recover_terminal_streams(db_session, later) == 2
    await db_session.commit()
    assert [(i.target["chat_id"], i.payload["markdown"]) for i in await _outbox(db_session)] == [
        ("chat-1", "答复 1"),
        ("chat-2", "答复 2"),
    ]


async def test_an_ending_already_marked_as_pushed_is_sent_again_as_a_message(
    db_session: AsyncSession,
) -> None:
    """网关记过「结尾推过了」就不会再碰这条流：补上的结尾只能另发一条。"""
    bot, _, _ = await seed_bot(db_session)
    task = await _chat(db_session, bot, "chat-message")
    stream = await _stream(db_session, task)
    stream.finish_pushed_at = datetime.now(UTC)
    await tasks.finish(db_session, task.id, status="failed", error_code="x")
    await db_session.commit()
    later = datetime.now(UTC) + timedelta(seconds=90)
    assert await reaper.recover_terminal_streams(db_session, later) == 1
    await db_session.commit()
    (item,) = await _outbox(db_session)
    assert item.target == {"chat_id": "chat-stream"}
    # 没写出过正文、任务也没成功：说明中断了，不是一条空消息。
    assert item.payload["markdown"] == msg("stream_recovered") + "\n\n" + msg("stream_interrupted")


# ---- 一批里有一件收不好 ---------------------------------------------------------


async def test_one_task_that_cannot_be_settled_does_not_hold_up_the_batch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    first = await _chat(db_session, bot, "chat-1")
    second = await _chat(db_session, bot, "chat-2")
    ids = (first.id, second.id)
    real = recover.lost

    async def bad_row(session: AsyncSession, turn: Task, **kwargs: Any) -> None:
        if turn.id == ids[0]:
            # 数据异常：库里报错，这个事务里后面的语句本来都会跟着失败。
            await session.execute(text("select 1 / 0"))
        await real(session, turn, **kwargs)

    monkeypatch.setattr(recover, "lost", bad_row)
    now = await _worker_gone(db_session, first, second)
    assert await reaper.reap_lost_tasks(db_session, now) == 2
    await db_session.commit()
    for task_id in ids:
        row = await db_session.get(Task, task_id, populate_existing=True)
        assert row is not None and (row.status, row.error_code) == ("failed", "worker_lost")
    assert [item.target for item in await _outbox(db_session)] == [
        {"chat_id": "chat-1"},
        {"chat_id": "chat-2"},
    ]


@pytest.mark.parametrize(
    "cause",
    [
        asyncpg.DeadlockDetectedError("deadlock detected"),
        asyncpg.AdminShutdownError("terminating connection"),
    ],
)
async def test_a_database_problem_leaves_the_whole_batch_for_the_next_round(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, cause: Exception
) -> None:
    """库断了、死锁了不是这一件的问题：整批退回，下一轮原样再收，不能漏掉任务的后续安排。"""
    bot, _, _ = await seed_bot(db_session)
    task = await _chat(db_session, bot, "chat-1")
    task_id = task.id
    real = recover.lost

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        raise DBAPIError("update", {}, cause)

    monkeypatch.setattr(recover, "lost", unavailable)
    now = await _worker_gone(db_session, task)
    with pytest.raises(DBAPIError):
        await reaper.reap_lost_tasks(db_session, now)
    await db_session.rollback()
    row = await db_session.get(Task, task_id, populate_existing=True)
    assert row is not None and row.status == "claimed"
    assert await _outbox(db_session) == []
    monkeypatch.setattr(recover, "lost", real)
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    assert len(await _outbox(db_session)) == 1


# ---- 执行确认卡执行到一半 --------------------------------------------------------


async def test_a_confirmation_cut_short_tells_what_was_done_and_what_is_unknown(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """点了执行，写到第二项时工作进程没了：卡片逐项写明，第一项不会被当成没做而重复提交。"""
    bot, user, task = await writes.turn(db_session, app)
    drafts = [writes.draft(f"SKU-{n}") for n in (1, 2, 3)]
    await writes.stage(client, app, task, user, *drafts)
    await writes.release(app, task)
    state = await writes.batch(db_session)
    send, calls = proxy.send, []

    async def dies_on_the_second(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise writes.WorkerDied
        return await send(*args, **kwargs)

    monkeypatch.setattr(proxy, "send", dies_on_the_second)
    pressed = await writes.press(db_session, bot, task, state.id)
    with pytest.raises(writes.WorkerDied):
        await CardActionHandler().run(build_ctx(db_engine, pressed))

    now = await _worker_gone(db_session, pressed)
    # 巡检在自己的会话里跑：确认卡的状态要从库里读，不能是这边开着时的旧对象。
    async with app.state.session_factory() as session:
        assert await reaper.reap_lost_tasks(session, now) == 1
        await session.commit()
    card = await writes.last_update(db_session)
    assert "执行中途被打断" in card
    assert [card.count(mark) for mark in ("✅", "❓", "⏸")] == [1, 1, 1]
    # 员工续接的那一轮也知道每一项到了哪一步。
    (follow,) = await writes.resumed(db_session)
    note = follow.payload[confirm.RESULT_KEY]
    assert "1. stock.createDraft：成功" in note and "2. stock.createDraft：结果未知" in note
    assert writes.posts(fake) == ["/api/stock/documents"]


# ---- 静默执行的业务系统任务 -------------------------------------------------------


@pytest.mark.parametrize("opened", [True, False])
async def test_a_lost_silent_task_is_only_visible_to_the_system_that_asked(
    db_session: AsyncSession, opened: bool
) -> None:
    """要求安静的任务断了：成员私聊里什么都没有，业务系统查得到失败。

    `opened`：断在开轮之前，还是开了轮、流已经改成主动发消息之后。
    """
    _, _, client = await api_cases._silent_setup(db_session)
    row, _ = await api_cases._create(
        db_session, client, silent=True, allowed_writes=["profile_admin.saveDraft"]
    )
    task = await _claim(db_session)
    if opened:
        await _stream(db_session, task, platform="feishu", delivery_mode="proactive")
    now = await _worker_gone(db_session, task)
    assert await reaper.reap_lost_tasks(db_session, now) == 1
    await db_session.commit()
    assert await _outbox(db_session) == []
    view = await api_tasks.view(db_session, row)
    assert (view["status"], view["error_code"]) == ("failed", "worker_lost")
