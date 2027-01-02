"""换运行时期间的反馈：谁在等就告诉谁、换得久说进展、停止照常生效、卡片点击说清楚什么时候处理。"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import switch_relay
from coreman.core.bus import instances, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import background_runs, busy_choice, stream_stop, switch_notice
from coreman.core.db.models import Bot, OutboxItem, Task, User
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_feishu.channel import card_toast
from coreman.runtime.gateway_feishu.reply_buttons import admit
from coreman.runtime.worker import switch_watch
from coreman.runtime.worker.commands import CommandHandler
from coreman.runtime.worker.relay_switch import RelaySwitchHandler
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import build_ctx, seed_bot


def _now() -> datetime:
    return datetime.now(UTC)


async def _bot(session: AsyncSession, *, migrating: bool = True, phase: str | None = None) -> Bot:
    bot, _, _ = await seed_bot(session, model="claude-sonnet-5-6")
    bot.platform = "feishu"
    if migrating:
        bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
        bot.workspace_phase = phase
    await session.commit()
    return bot


async def _receive(
    session: AsyncSession, bot: Bot, *, chat: str = "oc_1", **fields: Any
) -> tuple[Any, Task | None]:
    mid = f"om_{uuid.uuid4().hex}"
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        kind=fields.pop("kind", "message"),
        chat_type="single",
        chat_id=chat,
        sender={"platform_user_id": "zs"},
        message_id=mid,
        reply_context={"chat_id": chat, "chat_type": "single", "message_id": mid},
        **fields,
    )
    outcome = await admit(session, bot, message, lease_generation=1)  # type: ignore[arg-type]
    await session.commit()
    task = await session.scalar(select(Task).order_by(Task.id.desc()).limit(1))
    return outcome, task


async def _say(session: AsyncSession, bot: Bot, text: str, *, chat: str = "oc_1") -> Task:
    _, task = await _receive(session, bot, chat=chat, parts=[{"type": "text", "text": text}])
    assert task is not None
    return task


async def _click(session: AsyncSession, bot: Bot, **action: Any) -> tuple[Any, Task]:
    outcome, task = await _receive(session, bot, kind="card_action", card_action=action)
    assert task is not None and task.kind == "card_action"
    return outcome, task


async def _notices(session: AsyncSession) -> list[OutboxItem]:
    return list(
        await session.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.startswith("migrating:"))
            .order_by(OutboxItem.id)
            .execution_options(populate_existing=True)
        )
    )


async def _claim(session: AsyncSession, lane: str) -> Task | None:
    await instances.register(session, instance_id="w", service="worker", version="t", capacity=8)
    task = await tasks.claim(session, lane=lane, instance_id="w")
    await session.commit()
    return task


async def _age(session: AsyncSession, by: timedelta) -> None:
    await session.execute(
        update(OutboxItem)
        .where(OutboxItem.dedupe_key.startswith("migrating:"))
        .values(created_at=_now() - by)
    )
    await session.commit()


async def test_a_message_queued_before_the_switch_is_told_once(db_session: AsyncSession) -> None:
    bot = await _bot(db_session, migrating=False)
    task = await _say(db_session, bot, "导出订单")
    await switch_notice.tell_waiting(db_session, bot.id, since=_now())
    assert await _notices(db_session) == []  # 还没开始换，不说
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    bot.workspace_phase = "等待进行中的任务结束（对话 1 个；发起人：张三（私聊））"
    await db_session.commit()
    for _ in range(2):
        await switch_notice.tell_waiting(db_session, bot.id, since=_now())
        await db_session.commit()
    (notice,) = await _notices(db_session)
    assert notice.payload == {
        "text": msg("switch_in_progress_stage", stage=msg("switch_stage_drain")),
        "_reply": True,
    }
    assert "张三" not in notice.payload["text"]  # 进度里的发起人不说给别人
    assert notice.target["chat_id"] == "oc_1"
    assert task.status == "queued"


async def test_the_gateway_notice_is_not_repeated_by_the_switch_job(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    await _say(db_session, bot, "在吗")
    await switch_notice.tell_waiting(db_session, bot.id, since=_now())
    await db_session.commit()
    assert len(await _notices(db_session)) == 1


async def test_a_long_switch_reports_progress_at_each_mark_once(db_session: AsyncSession) -> None:
    bot = await _bot(db_session, phase="准备目标工作文件：传输 120/900 MB")
    await _say(db_session, bot, "在吗")
    await _age(db_session, timedelta(minutes=4))
    for _ in range(2):
        await switch_notice.tell_waiting(db_session, bot.id, since=_now() - timedelta(minutes=5))
        await db_session.commit()
    first, update_ = await _notices(db_session)
    assert update_.payload["text"] == msg("switch_still", m=5, stage=msg("switch_stage_files"))
    await _age(db_session, timedelta(minutes=11))
    await switch_notice.tell_waiting(db_session, bot.id, since=_now() - timedelta(minutes=12))
    await db_session.commit()
    assert len(await _notices(db_session)) == 3


async def test_asking_again_a_minute_later_is_answered_again(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    await _say(db_session, bot, "在吗")
    await _say(db_session, bot, "人呢")
    assert len(await _notices(db_session)) == 1
    await _age(db_session, timedelta(seconds=90))
    await _say(db_session, bot, "还在吗")
    assert len(await _notices(db_session)) == 2


@pytest.mark.parametrize(
    "extra",
    [
        {"work_task_id": 1},
        {"api_client": "x"},
        {"origin": "dispatch"},
        {"topic_hold": True},
        {"quota_wait_told": True},
        {"continue_after_limit": 1},
    ],
)
async def test_turns_nobody_is_waiting_on_or_told_elsewhere_get_no_opening(
    db_session: AsyncSession, extra: dict[str, Any]
) -> None:
    bot = await _bot(db_session, migrating=False)
    task = await _say(db_session, bot, "在吗")
    task.payload = {**task.payload, **extra}
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    await db_session.commit()
    await switch_notice.tell_waiting(db_session, bot.id, since=_now())
    await db_session.commit()
    assert await _notices(db_session) == []


async def test_stop_works_during_a_switch_and_drops_his_queued_message(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session, migrating=False)
    running = await _say(db_session, bot, "跑个长任务")
    claimed = await _claim(db_session, "normal")
    assert claimed is not None and claimed.id == running.id
    bot.workspace_state, bot.workspace_operation_id = "migrating", uuid.uuid4()
    await db_session.commit()
    queued = await _say(db_session, bot, "再补一句")
    other = await _say(db_session, bot, "别的会话", chat="oc_2")
    assert await _claim(db_session, "normal") is None
    stop = await _say(db_session, bot, "/stop")
    assert stop.kind == "command"
    command = await _claim(db_session, "fast")
    assert command is not None and command.id == stop.id
    await CommandHandler().run(build_ctx(db_engine, command))
    for task in (running, queued, other):
        await db_session.refresh(task)
    assert running.cancel_requested_at is not None
    assert (queued.status, queued.error_code) == ("cancelled", "user_stop")
    assert other.status == "queued"


async def test_stop_outside_a_switch_leaves_queued_messages_alone(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot = await _bot(db_session, migrating=False)
    queued = await _say(db_session, bot, "排着的")
    await _say(db_session, bot, "/stop")
    command = await _claim(db_session, "fast")
    assert command is not None
    await CommandHandler().run(build_ctx(db_engine, command))
    await db_session.refresh(queued)
    assert queued.status == "queued"


async def test_reset_waits_for_the_switch_and_says_so(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    task = await _say(db_session, bot, "/new")
    assert task.kind == "command" and task.payload["command"] == "reset"
    assert await _claim(db_session, "fast") is None
    assert len(await _notices(db_session)) == 1


@pytest.mark.parametrize(
    "card_id",
    [
        stream_stop.card_task_id(1),
        busy_choice.card_task_id(1),
        background_runs.card_task_id(1),
        "quiet@1",
    ],
)
async def test_stop_buttons_are_handled_during_a_switch(
    db_session: AsyncSession, card_id: str
) -> None:
    bot = await _bot(db_session)
    outcome, task = await _click(db_session, bot, task_id=card_id, event_key="x")
    assert outcome != "switch_held"
    claimed = await _claim(db_session, "fast")
    assert claimed is not None and claimed.id == task.id


async def test_other_buttons_say_they_wait_for_the_switch(db_session: AsyncSession) -> None:
    bot = await _bot(db_session)
    outcome, task = await _click(db_session, bot, task_id="auth@1", event_key="personal_authorize")
    assert outcome == "switch_held"
    assert card_toast(outcome)["content"] == msg("switch_held_toast")
    assert await _claim(db_session, "fast") is None
    bot.workspace_state = "ready"
    await db_session.commit()
    claimed = await _claim(db_session, "fast")
    assert claimed is not None and claimed.id == task.id
    outcome, _ = await _click(db_session, bot, task_id="auth@1", event_key="personal_authorize")
    assert outcome == "authorize_link"


async def test_wecom_clicks_get_a_message_because_there_is_no_toast(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session)
    bot.platform = "wecom"
    await db_session.commit()
    await _click(db_session, bot, task_id="auth@1", event_key="personal_authorize")
    (notice,) = await _notices(db_session)
    assert notice.payload == {"markdown": msg("switch_in_progress")}


async def test_stopping_still_waits_while_the_workspace_is_being_initialized(
    db_session: AsyncSession,
) -> None:
    bot = await _bot(db_session, migrating=False)
    bot.workspace_state = "initializing"
    await db_session.commit()
    await _say(db_session, bot, "/stop")
    assert await _claim(db_session, "fast") is None


@pytest.mark.parametrize("fails", [False, True])
async def test_the_switch_job_tells_waiting_people_and_stops_afterwards(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    monkeypatch.setattr(switch_watch, "POLL_SECONDS", 0.05)
    bot = await _bot(db_session, migrating=False)
    target = await add_node_relay(db_session, name="target")
    await _say(db_session, bot, "导出订单")
    user = await db_session.get(User, bot.created_by)
    assert user is not None

    async def prepare(session, row, target_row, cipher, **kw):  # type: ignore[no-untyped-def]
        row.workspace_state, row.workspace_operation_id = "migrating", uuid.uuid4()
        await session.commit()
        await asyncio.sleep(0.5)
        if fails:
            raise RuntimeError("boom")
        return "transferred", True, set()

    monkeypatch.setattr(switch_relay, "prepare_switch", prepare)
    job = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind="relay_switch",
            payload={
                "origin": "admin",
                "user_id": str(user.id),
                "target_relay_server_id": str(target.id),
            },
        ),
    )
    assert job is not None
    job.status = "claimed"
    await db_session.commit()
    run = RelaySwitchHandler().run(build_ctx(db_engine, job))
    if fails:
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(run, 10)
    else:
        await asyncio.wait_for(run, 10)
    assert len(await _notices(db_session)) == 1
    assert not [t for t in asyncio.all_tasks() if "_watch" in repr(t.get_coro())]
