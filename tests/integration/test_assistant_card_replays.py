"""个人助理的停用命令与两张确认卡：同一件事重跑一遍不多出一份，换一次就各有各的结果。"""

from __future__ import annotations

import time
from collections import Counter
from dataclasses import replace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import sealed
from coreman.core.assistants.approvals import batch, tower
from coreman.core.db.models import InboundEvent, InteractionState, OutboxItem, Task
from coreman.core.feishu_personal.policy import Scope
from coreman.runtime.worker import assistant_stop
from coreman.runtime.worker.card_actions import CardActionHandler
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_relay import FakeRelay
from tests.integration.approval_helpers import CFG, reply
from tests.integration.lifecycle_helpers import active_assistant
from tests.integration.lifecycle_helpers import install as install_lifecycle
from tests.integration.test_assistant_stop_command import click as click_stop
from tests.integration.test_assistant_stop_command import stop_card
from tests.integration.test_assistant_write_batches import (
    away_again,
    press,
    release,
    second_reply,
    stage,
    staged_and_sent,
)
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def outcome(
    session: AsyncSession, engine: AsyncEngine, task: Task, *, times: int = 2
) -> list[object]:
    """同一次点击处理 `times` 遍（上一个进程处理完、还没来得及报完成就没了），返回各遍的结局。"""
    seen: list[object] = []
    for _ in range(times):
        row = await session.get(Task, task.id, populate_existing=True)
        assert row is not None
        row.status, row.finished_at = "running", None
        await session.commit()
        await CardActionHandler().run(build_ctx(engine, row))
        done = await session.get(Task, task.id, populate_existing=True)
        assert done is not None and done.result is not None
        seen.append(done.result["card"])
    return seen


async def updates(session: AsyncSession) -> list[OutboxItem]:
    rows = list(
        await session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
        )
    )
    await sealed.open_rows(session, rows)
    return rows


# 停用命令 ----------------------------------------------------------------------------------------


async def test_each_stop_command_gets_exactly_one_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_lifecycle(monkeypatch)
    bot, _, _ = await active_assistant(db_session)
    asked = []
    for _ in range(2):
        task = await chat_task(
            db_session,
            bot,
            "停用助理",
            sender="owner_pid",
            chat_type="single",
            chat_id="oc_private",
        )
        asked.append(task.id)
        for _ in range(2):  # 同一条命令处理两遍
            row = await db_session.get(Task, task.id, populate_existing=True)
            assert row is not None
            row.status, row.finished_at = "running", None
            await db_session.commit()
            relay = FakeRelay("normal")
            await ChatTaskHandler().run(
                build_ctx(db_engine, row, relay_client_factory=lambda _r, r=relay: r.client())
            )
    cards = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.kind == "send").order_by(OutboxItem.id)
        )
    )
    await sealed.open_rows(db_session, cards)
    # 过期后再发一次命令要能拿到新卡；同一条命令只有一张。
    assert [card.payload["card"]["task_id"] for card in cards] == [f"personal:{i}" for i in asked]


@pytest.mark.parametrize("expired", [False, True])
async def test_each_click_on_the_stop_card_is_answered_exactly_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    install_lifecycle(monkeypatch)
    bot, _, _ = await active_assistant(db_session)
    _, _, sent = await stop_card(db_engine, db_session, bot)
    if expired:
        later = time.time() + assistant_stop.TTL_SECONDS + 5
        monkeypatch.setattr(assistant_stop.time, "time", lambda: later)
    result = "assistant_stop_expired" if expired else "assistant_stopping"
    for answered in (1, 2):
        pressed = await click_stop(db_session, bot, sent)
        assert await outcome(db_session, db_engine, pressed) == [result, result]
        rows = await updates(db_session)
        assert len(rows) == answered
        assert rows[-1].target == {"chat_id": "oc_private", "message_id": "om_stop_card"}
        assert ("已过期" if expired else "正在停用") in str(rows[-1].payload)


# 写操作确认卡 ---------------------------------------------------------------------------------


async def another_batch(
    session: AsyncSession, engine: AsyncEngine, scope: Scope, first: InteractionState
) -> tuple[Scope, InteractionState]:
    """同一位助理、同一个私聊里另一轮的写操作，也发了确认卡。"""
    _, _, other = await away_again(session, scope)
    event = await session.get(InboundEvent, scope.task.inbound_event_id)
    assert event is not None
    other = replace(other, event=event)
    await stage(session, other, {**reply(), "uuid": "v1"}, {**second_reply(), "uuid": "v2"})
    assert await release(engine, other) == batch.CARD
    state = await session.scalar(
        select(InteractionState)
        .where(InteractionState.kind == batch.KIND, InteractionState.id != first.id)
        .execution_options(populate_existing=True)
    )
    assert state is not None
    return other, state


@pytest.mark.parametrize(
    ("verb", "result", "said"),
    [
        ("confirm", "assistant_write_done", "已在确认卡上确认"),
        ("cancel", "assistant_write_cancelled", "取消了这批飞书操作"),
    ],
)
async def test_every_batch_reports_back_once_however_often_its_click_is_handled(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    result: str,
    said: str,
) -> None:
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)
    bot, scope, state, feishu, _ = await staged_and_sent(db_session, db_engine, monkeypatch)
    turns = [scope.task.id]
    pressed = await press(db_session, bot, scope.task, state.id, verb)
    assert await outcome(db_session, db_engine, pressed) == [result, "expired"]
    other, waiting = await another_batch(db_session, db_engine, scope, state)
    turns.append(other.task.id)
    pressed = await press(db_session, bot, other.task, waiting.id, verb)
    assert await outcome(db_session, db_engine, pressed) == [result, "expired"]

    written = ["u1", "u2", "v1", "v2"] if verb == "confirm" else []
    assert [body["uuid"] for _, _, body in feishu.writes] == written
    # 两批各接着跑一轮，各把自己那张卡改掉。
    tasks_ = list(
        await db_session.scalars(
            select(Task).where(Task.kind == "chat", Task.id.not_in(turns)).order_by(Task.id)
        )
    )
    await sealed.open_rows(db_session, tasks_)
    notes = [task.payload[batch.RESULT_KEY] for task in tasks_]
    assert len(notes) == 2 and all(said in note for note in notes)
    changed = Counter(row.target["message_id"] for row in await updates(db_session))
    assert len(changed) == 2 and set(changed.values()) == {1}
