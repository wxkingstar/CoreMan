"""排队卡片上的点击只动该动的任务：群里停下的是自己的那条；等后台做完就真的不去停它。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, tasks
from coreman.core.chat import background_runs, busy_choice
from coreman.core.db.models import BackgroundRun, Bot, OutboxItem, Task
from coreman.core.i18n.messages import msg
from coreman.core.wecom.messages import InboundMessage
from coreman.runtime.gateway_common.inbound import enqueue_inbound
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration.test_background_runs import feishu_bot, make_run
from tests.integration.worker_helpers import build_ctx, seed_bot

GROUP = "oc_chat"


async def _inbound(
    session: AsyncSession,
    bot: Bot,
    user: str,
    *,
    chat: str = GROUP,
    card_message: str = "",
    **kw: Any,
) -> Task:
    """群里的一条消息或一次卡片点击，走网关入站那条路排成任务。"""
    mid = card_message or f"m-{uuid.uuid4()}"
    message = InboundMessage(
        platform=bot.platform,
        bot_id=bot.id,
        chat_type="group",
        chat_id=chat,
        sender={"platform_user_id": user},
        message_id=f"in-{uuid.uuid4()}",
        mentions_bot=True,
        reply_context={"chat_id": chat, "chat_type": "group", "req_id": "r1", "message_id": mid},
        **kw,
    )
    snapshot = SimpleNamespace(id=bot.id, bot_key=bot.bot_key, welcome_message=None)
    task = await enqueue_inbound(session, snapshot, message, lease_generation=1)
    await session.commit()
    assert task is not None
    return task


async def _say(session: AsyncSession, bot: Bot, user: str, text: str, chat: str = GROUP) -> Task:
    return await _inbound(
        session, bot, user, chat=chat, kind="message", parts=[{"type": "text", "text": text}]
    )


async def _click(
    engine: AsyncEngine, session: AsyncSession, bot: Bot, user: str, target: Task, key: str
) -> tuple[str, dict[str, Any]]:
    """点 `target` 那张排队卡；返回结果码和换上的卡片。"""
    action = {"task_id": busy_choice.card_task_id(target.id), "event_key": key}
    task = await _inbound(
        session, bot, user, kind="card_action", card_action=action, card_message="om_busy"
    )
    await instances.register(
        session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    claimed = await tasks.claim(session, lane="fast", instance_id="worker-test")
    await session.commit()
    assert claimed is not None and claimed.id == task.id
    await CardActionHandler().run(build_ctx(engine, claimed))
    done = await _refresh(session, claimed)
    assert done.status == "succeeded" and done.result is not None
    shown = await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert shown is not None
    return str(done.result["card"]), shown.payload["card"]


async def _refresh(session: AsyncSession, task: Task) -> Task:
    row = await session.get(Task, task.id, populate_existing=True)
    assert row is not None
    return row


async def _running(session: AsyncSession, *rows: Task) -> None:
    ids = [row.id for row in rows]
    await session.execute(update(Task).where(Task.id.in_(ids)).values(status="running"))
    await session.commit()


async def test_stopping_in_a_group_leaves_other_peoples_work_running(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    others = await _say(db_session, bot, "zs", "导出全年订单")
    waiting = await _say(db_session, bot, "zs", "再导出退货")
    mine = await _say(db_session, bot, "ls", "查一下库存")
    newer = await _say(db_session, bot, "ls", "改成查上海仓")
    # 同一个群会话：不按人区分的话，前面这几条都算「上一条」。
    assert len({row.session_key for row in (others, waiting, mine, newer)}) == 1
    await _running(db_session, others)

    result, card = await _click(db_engine, db_session, bot, "ls", newer, busy_choice.STOP)
    assert result == "stop" and card["main_title"]["title"] == msg("busy_stopped_title")
    assert (await _refresh(db_session, mine)).cancel_reason == "user_stop"
    for row, status in ((others, "running"), (waiting, "queued")):
        kept = await _refresh(db_session, row)
        assert kept.cancel_requested_at is None and kept.status == status
    # 停掉的只是自己还没开始的那条：不能告诉模型「上一条做到一半被停了」。
    assert not (await _refresh(db_session, newer)).payload.get("stopped_previous")


async def test_adjusting_in_a_group_stops_only_the_clickers_own_turn(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    others = await _say(db_session, bot, "zs", "导出全年订单")
    mine = await _say(db_session, bot, "ls", "查一下库存")
    note = await _say(db_session, bot, "ls", "只要上海仓")
    await _running(db_session, others, mine)

    result, card = await _click(db_engine, db_session, bot, "ls", note, busy_choice.ADJUST)
    assert result == "stop" and card["main_title"]["title"] == msg("busy_adjust_title")
    assert (await _refresh(db_session, mine)).cancel_reason == "user_stop"
    assert (await _refresh(db_session, others)).cancel_requested_at is None
    assert (await _refresh(db_session, note)).payload["stopped_to_adjust"] is True


async def test_adjusting_when_only_someone_else_is_running_stops_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    others = await _say(db_session, bot, "zs", "导出全年订单")
    note = await _say(db_session, bot, "ls", "只要上海仓")
    await _running(db_session, others)

    result, card = await _click(db_engine, db_session, bot, "ls", note, busy_choice.ADJUST)
    # 自己那一轮已经做完：说清楚这条照常处理，不去碰别人的。
    assert result == "late" and card["main_title"]["title"] == msg("busy_prevdone_title")
    assert (await _refresh(db_session, others)).cancel_requested_at is None
    assert not (await _refresh(db_session, note)).payload.get("stopped_to_adjust")


@pytest.mark.parametrize("choice", [busy_choice.STOP, busy_choice.ADJUST])
async def test_stopping_here_leaves_the_same_persons_work_elsewhere_running(
    db_engine: AsyncEngine, db_session: AsyncSession, choice: str
) -> None:
    """同一个人在另一个群里交代的事和这张卡无关。"""
    bot, _, _ = await seed_bot(db_session)
    elsewhere = await _say(db_session, bot, "ls", "整理月报", chat="oc_other")
    mine = await _say(db_session, bot, "ls", "查一下库存")
    newer = await _say(db_session, bot, "ls", "只要上海仓")
    await _running(db_session, elsewhere, mine)

    result, _ = await _click(db_engine, db_session, bot, "ls", newer, choice)
    assert result == "stop"
    assert (await _refresh(db_session, mine)).cancel_reason == "user_stop"
    assert (await _refresh(db_session, elsewhere)).cancel_requested_at is None


async def _held(session: AsyncSession) -> tuple[Bot, BackgroundRun, Task]:
    """别人交代的后台任务还在跑，这条消息排在后面，「等 / 停」的选择卡已经发出去。"""
    bot, relay = await feishu_bot(session)
    run = await make_run(session, bot, relay)
    held = await _say(session, bot, "ou_other", "看一下我的")
    assert held.payload["background_hold"] == str(run.id)
    offer = await session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert offer is not None
    offer.status = "sent"
    offer.payload = {**offer.payload, "_feishu_message_id": "om_busy"}
    await session.commit()
    return bot, run, held


async def _controls(session: AsyncSession) -> list[Task]:
    rows = await session.scalars(select(Task).where(Task.kind == background_runs.CONTROL_KIND))
    return list(rows)


async def test_waiting_for_background_work_does_not_stop_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, run, held = await _held(db_session)
    until = held.run_after
    assert until is not None
    result, card = await _click(db_engine, db_session, bot, "ou_other", held, busy_choice.BG_WAIT)
    assert result == "wait"
    assert card["header"]["title"]["content"] == msg("busy_bg_wait_title")
    await db_session.refresh(run)
    assert run.state == "running" and run.close_requested_at is None
    assert await _controls(db_session) == []
    # 消息照样排着、照样等这一段后台；轮到它时不再问一次。
    waiting = await _refresh(db_session, held)
    assert waiting.status == "queued" and waiting.run_after == until
    assert waiting.payload["background_hold"] == str(run.id)
    assert waiting.payload["busy_wait"] is True


@pytest.mark.parametrize("choice", [busy_choice.BG_WAIT, busy_choice.BG_STOP])
async def test_choosing_after_the_background_work_ended_only_says_so(
    db_engine: AsyncEngine, db_session: AsyncSession, choice: str
) -> None:
    bot, run, held = await _held(db_session)
    assert await background_runs.end(db_session, run, "finished")
    await db_session.commit()

    result, card = await _click(db_engine, db_session, bot, "ou_other", held, choice)
    assert result == "late"
    assert card["header"]["title"]["content"] == msg("busy_bg_done_title")
    assert await _controls(db_session) == []
    assert (await _refresh(db_session, held)).status == "queued"


async def test_choosing_while_the_background_work_is_ending_only_says_so(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """读到消息时它还挂在这段后台上，等拿到那一行时后台已经是终态。"""
    bot, run, held = await _held(db_session)
    run.state = "finished"
    await db_session.commit()
    result, card = await _click(db_engine, db_session, bot, "ou_other", held, busy_choice.BG_WAIT)
    assert result == "late"
    assert card["header"]["title"]["content"] == msg("busy_bg_done_title")
    assert not (await _refresh(db_session, held)).payload.get("busy_wait")
