"""一轮很久没有新动作：主动发一条提醒卡，提问人选继续等或停下。"""

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.chat import liveness, quiet_notice
from coreman.core.db.models import Bot, OutboxItem, Task, TaskStream
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, FakeRelay, _text, _tool
from tests.integration.test_background_push import FAST
from tests.integration.test_busy_choice import _say
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx, seed_bot


class Quick(ChatTaskHandler):
    SILENT_WARN_SECONDS = 0.2


async def _run_silent(
    engine: AsyncEngine, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, task: Task
) -> list[OutboxItem]:
    """跑一轮：开了一条命令就再没有动静，直到自动停止。返回发出的提醒。"""
    monkeypatch.setattr(liveness, "QUIET_NOTIFY_SECONDS", 1)
    monkeypatch.setattr(liveness, "STUCK_SECONDS", 2)
    monkeypatch.setattr(liveness, "STUCK_STOP_SECONDS", 4)
    SCENARIOS["quiet_after_tool"] = lambda: [
        _tool("Bash", "t1", '{"command": "find . -name a"}'),
        _text("不会到这里"),
        FINISH,
        DONE,
    ]
    fake = FakeRelay("quiet_after_tool", chunk_delay=30.0)
    ctx = build_ctx(engine, task, relay_client_factory=lambda _r: fake.client())
    await asyncio.wait_for(Quick(timing=FAST).run(ctx), 20)
    await ctx.chat_logs.drain(5)
    rows = await session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{task.id}:quiet_notice")
    )
    return list(rows)


async def test_a_silent_turn_sends_one_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "找一下脚本")
    [notice] = await _run_silent(db_engine, db_session, monkeypatch, task)
    card = notice.payload["card"]
    assert card["task_id"] == quiet_notice.card_task_id(task.id)
    assert "find . -name a" in card["sub_title_text"]
    assert [b["key"] for b in card["button_list"]] == [quiet_notice.WAIT, quiet_notice.STOP]


async def test_the_last_words_before_a_long_command_are_shown(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """话刚说完就去跑一条长命令：被节流挡下的后半句自己补写，不等下一帧。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "改一下")
    fake = FakeRelay("words_then_command")

    class ThenSilent(list[str]):
        def __iter__(self) -> Iterator[str]:
            for index, frame in enumerate(super().__iter__()):
                fake.chunk_delay = 30.0 if index == 2 else 0.0
                yield frame

    script = ThenSilent(
        [
            _text("收到，从第"),
            _text("二条起改成 B。"),
            _tool("Bash", "t1", '{"command": "sleep 45"}'),
            _text("做完了"),
            FINISH,
            DONE,
        ]
    )
    monkeypatch.setitem(SCENARIOS, "words_then_command", lambda: script)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: fake.client())
    timing = replace(FAST, wecom_background_after=60, pre_warning=60)
    run = asyncio.create_task(ChatTaskHandler(timing=timing).run(ctx))
    try:
        await asyncio.sleep(3)
        stream = await db_session.get(TaskStream, task.id, populate_existing=True)
        assert stream is not None
        assert stream.pending_text.endswith("收到，从第二条起改成 B。")
        assert "sleep 45" in stream.activity["step"]
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def test_turns_nobody_is_waiting_on_get_no_notice(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "告警")
    task.payload = {**task.payload, "origin": "alert"}
    await db_session.commit()
    assert await _run_silent(db_engine, db_session, monkeypatch, task) == []


def test_the_card_names_the_step_and_what_is_waiting() -> None:
    card = quiet_notice.notice_card("feishu", 7, minutes=10, step="运行命令：find *.py", waiting=2)
    text, wait, stop = card["body"]["elements"]
    assert card["header"]["title"]["content"] == "已经 10 分钟没有新进展"
    assert "find &#42;&#46;py" in text["content"] and "2 条消息在等" in text["content"]
    assert wait["behaviors"][0]["value"] == {"task_id": "quiet@7", "event_key": "quiet_wait"}
    assert stop["text"]["content"] == msg("quiet_opt_stop_next")
    # 后面没有排队的消息：按钮不说「处理下一条」。
    alone = quiet_notice.notice_card("feishu", 7, minutes=10, step="", waiting=0)
    assert alone["body"]["elements"][2]["text"]["content"] == msg("quiet_opt_stop")
    assert "在等" not in alone["body"]["elements"][0]["content"]


async def _click(
    engine: AsyncEngine, session: AsyncSession, bot: Bot, target: Task, key: str, user: str = "zs"
) -> dict | None:
    """在提醒卡上点一下，返回换上的卡片。"""
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind="card_action",
        chat_type="single",
        chat_id="zs",
        sender={"platform_user_id": user},
        message_id=f"a-{uuid.uuid4()}",
        card_action={
            "task_id": quiet_notice.card_task_id(target.id),
            "card_type": "button_interaction",
            "event_key": key,
        },
        reply_context={"chat_id": "zs", "chat_type": "single", "req_id": "r1"},
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="fast", instance_id="worker-test")
    await session.commit()
    assert claimed and claimed.id == task.id
    await CardActionHandler().run(build_ctx(engine, claimed))
    item = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"{task.inbound_event_id}:card_update")
    )
    return item.payload["card"] if item else None


async def _running(session: AsyncSession, bot: Bot) -> Task:
    task = await _say(session, bot, "找一下脚本")
    await session.execute(update(Task).where(Task.id == task.id).values(status="running"))
    await session.commit()
    return task


async def test_wait_keeps_the_turn_running(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await _running(db_session, bot)
    card = await _click(db_engine, db_session, bot, task, quiet_notice.WAIT)
    assert card and card["main_title"]["title"] == msg("quiet_wait_title")
    await db_session.refresh(task)
    assert task.cancel_requested_at is None


async def test_stop_moves_on_to_the_next_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await _running(db_session, bot)
    following = await _say(db_session, bot, "再查一下库存")
    # 别人点了不算。
    assert await _click(db_engine, db_session, bot, task, quiet_notice.STOP, user="ls") is None
    await db_session.refresh(task)
    assert task.cancel_requested_at is None

    card = await _click(db_engine, db_session, bot, task, quiet_notice.STOP)
    assert card and card["sub_title_text"] == msg("quiet_stopped_next_desc")
    await db_session.refresh(task)
    await db_session.refresh(following)
    assert task.cancel_reason == "user_stop"
    assert following.cancel_requested_at is None
    assert following.payload["stopped_previous"] is True
    # 停过之后再点：告诉他已经结束。
    late = await _click(db_engine, db_session, bot, task, quiet_notice.WAIT)
    assert late and late["main_title"]["title"] == msg("quiet_late_title")
