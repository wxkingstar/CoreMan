"""批量写操作：两批同时在一个会话里各说各的结果；两个进程碰同一批时以先到的为准。"""

from __future__ import annotations

import asyncio
import copy
import uuid
from typing import Any

import pytest
from sqlalchemy import inspect, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import InboundEvent, InteractionState, OutboxItem, Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import batch, uploads
from coreman.core.systems_catalog.context import BUDGET_KEY
from coreman.runtime.worker.systems_batch_cards import SystemsBatchRunHandler
from tests.api import test_batch_alert as alert
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_test_env_writes as test_env
from tests.api.conftest import login_as
from tests.api.test_cards_answered_at_the_same_moment import press_batch
from tests.api.test_confirm_card_double_clicks import run_click
from tests.api.test_systems_batch_writes import fake, small_trial, storage
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_proxy_upload import upload
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.worker_helpers import build_ctx

# 沿用这几个文件的夹具；storage 是自动生效的。
__all__ = ["fake", "small_trial", "storage"]


def copied(row: Any, *drop: str) -> dict[str, Any]:
    keys = {c.key for c in inspect(row).mapper.column_attrs} - {"id", *drop}
    return {key: getattr(row, key) for key in keys}


async def next_turn(db_session: AsyncSession, task: Task) -> Task:
    """同一个人在同一个会话里又发来一条消息。"""
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    another = InboundEvent(**{**copied(event), "platform_msg_id": f"om_in_{uuid.uuid4().hex}"})
    db_session.add(another)
    await db_session.flush()
    payload = {key: value for key, value in task.payload.items() if key != BUDGET_KEY}
    fresh = {"inbound_event_id": another.id, "payload": payload}
    row = Task(**{**copied(task, "dedupe_key"), **fresh})
    db_session.add(row)
    await db_session.commit()
    return row


async def deliver(db_session: AsyncSession) -> None:
    """飞书收下了所有发出的消息，每条各有编号。"""
    rows = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
    for item in rows:
        item.status = "sent"
        item.payload = {**item.payload, "_feishu_message_id": f"om_{item.id}"}
    await db_session.commit()


async def sends(db_session: AsyncSession, *key: Any) -> list[OutboxItem]:
    stmt = select(OutboxItem).where(OutboxItem.kind == "send", *key).order_by(OutboxItem.id)
    return list(await db_session.scalars(stmt))


async def click(
    db_session: AsyncSession, db_engine: AsyncEngine, bot: Any, task: Task, card: str, verb: str
) -> str:
    """点 `card` 这一张：会话里不止一张时，点的和执行的要是同一张。"""
    state = await db_session.scalar(
        select(InteractionState).where(InteractionState.scope_key == str(task.id))
    )
    assert state is not None
    pressed = await press_batch(db_session, bot, task, state, verb)
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    assert event is not None
    payload = copy.deepcopy(event.payload)
    payload["raw"]["event"]["context"]["open_message_id"] = card
    event.payload, event.reply_context = payload, {**event.reply_context, "message_id": card}
    await deliver(db_session)
    return await run_click(db_engine, pressed)


async def titles(db_session: AsyncSession, message_id: str) -> list[str]:
    """这张卡片先后被改成了什么标题。"""
    rows = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [
        r.payload["card"]["header"]["title"]["content"]
        for r in rows
        if r.target["message_id"] == message_id
    ]


async def staged_batches(
    client: Any, app: Any, db_session: AsyncSession, *sizes: int
) -> tuple[Any, list[Task]]:
    """同一个会话里一人连着发几条消息，每条提交一批。"""
    bot, user, task = await batches.turn(db_session, app)
    turns = [task]
    for _ in sizes[1:]:
        turns.append(await next_turn(db_session, task))
    for number, (one, size) in enumerate(zip(turns, sizes, strict=True)):
        rows = [batches.row(f"T{number}-{i}") for i in range(size)]
        answer = await batches.submit(client, app, one, user, batches.lines(*rows))
        assert answer["status"] == "pending_confirmation", answer
    return bot, turns


async def test_two_batches_in_one_chat_each_tell_their_own_story(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    small_trial: None,  # noqa: F811
) -> None:
    await login_as(client, db_session, role="platform_admin")
    assert (await alert.save(client)).status_code == 200
    bot, turns = await staged_batches(client, app, db_session, 11, 11)
    for task in turns:
        assert await batches.release(app, task)
    cards = [f"om_{card.id}" for card in await sends(db_session)]
    assert len(cards) == 2

    for task, card in zip(turns, cards, strict=True):
        done = await click(db_session, db_engine, bot, task, card, "confirm")
        assert done == "systems_batch_started"
    assert len(await alert.alerts(db_session)) == 2
    await batches.run_all(db_session, db_engine)
    trial = "已试跑 5 项，等你确认"
    assert [(await titles(db_session, card))[-1] for card in cards] == [trial, trial]

    for verb in (batch.STOP, batch.CONTINUE):
        for task, card in zip(turns, cards, strict=True):
            await click(db_session, db_engine, bot, task, card, verb)
        await batches.run_all(db_session, db_engine)
    # 先停下、再继续做完：每次结束都改卡片，也都把结果交回提交它的那条消息。
    for card in cards:
        shown = await titles(db_session, card)
        assert [t for t in shown if t in (trial, "没有全部完成", "已完成")] == [
            trial,
            "没有全部完成",
            "已完成",
        ], shown
    follow = [t.inbound_event_id for t in await batches.resumed(db_session)]
    assert sorted(follow) == sorted([t.inbound_event_id for t in turns] * 2)
    assert len(await alert.alerts(db_session)) == 2


async def test_two_batches_without_a_detail_file_are_both_reported(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unavailable(*args: Any, **kwargs: Any) -> None:
        return None

    _, turns = await staged_batches(client, app, db_session, 1, 2)
    monkeypatch.setattr(batch, "_csv_link", unavailable)
    for _ in range(2):  # 收尾重做一遍也不再说一次
        for task in turns:
            assert not await batches.release(app, task)
    told = [str(item.payload["card"]) for item in await sends(db_session)]
    assert ["这批 1 项" in told[0], "这批 2 项" in told[1], len(told)] == [True, True, 2]


# ---- 一段执行被判失联、其实还活着 ----------------------------------------------------------


async def lost_run(db_session: AsyncSession) -> Task:
    """平台以为这一段执行没了，它其实还在跑。"""
    run = await db_session.scalar(select(Task).where(Task.kind == batch.RUN_KIND))
    assert run is not None
    await db_session.execute(update(Task).where(Task.id == run.id).values(status="failed"))
    await db_session.commit()
    return run


def row_of(state: InteractionState) -> Any:
    return select(InteractionState.id).where(InteractionState.id == state.id)


async def test_a_stretch_already_replaced_cannot_write_off_the_rest(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B")
    await lost_run(db_session)
    factory = make_session_factory(db_engine)

    async def replace() -> int:
        async with factory() as session:
            return await batch.revive(session, batch.utcnow())

    async def halt() -> str | None:
        async with factory() as session:
            mine = await session.get(InteractionState, state.id)
            assert mine is not None
            note = await batch.finish(session, app.state.cipher, mine, "拿不到令牌", chunk=1)
            await session.commit()
            return note

    # 另排的一段先接手，原来那一段随后才说「做不下去了」。
    assert await at_once(db_engine, row_of(state), replace(), halt()) == [1, None]
    await batches.run_all(db_session, db_engine)
    assert await batches.statuses(db_session) == ["ok", "ok"]
    assert [item["sku"] for item in fake.sent] == ["A", "B"]


async def test_a_batch_that_just_ended_is_not_started_again(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B")
    run = await lost_run(db_session)
    factory = make_session_factory(db_engine)

    async def replace() -> int:
        async with factory() as session:
            return await batch.revive(session, batch.utcnow())

    # 原来那一段先收尾，补排的检查随后才拿到这一批。
    stretch = SystemsBatchRunHandler().run(build_ctx(db_engine, run))
    assert await at_once(db_engine, row_of(state), stretch, replace()) == [None, 0]
    ended = await batches.state_of(db_session)
    assert batch.phase(ended) == "finished"
    assert not await batches.run_next(db_session, db_engine)


# ---- 一轮只提交一批 ----------------------------------------------------------------------


async def test_a_turn_submitting_twice_at_once_keeps_one_batch(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务里写测试系统，不发确认卡：并行提交两批时只收一批，另一批说明原因。"""
    _, _, user, task, _, _ = await test_env._work(db_session, app)
    await test_env._env(db_session)
    auth = bearer(app, task, user)
    # 目录先取好：撞在一起的只有提交这一步。
    about = {"system": "stock", "operation_id": "createDraft"}
    assert "error" not in await call(client, auth, "systems_describe", about)
    asked = []
    for sku in ("A", "B"):
        file = batches.lines(batches.row(sku))
        sent = await upload(client, auth, file, "items.jsonl", "application/x-ndjson")
        asked.append(
            {
                **about,
                "batch": {"upload_id": sent.json()["upload_id"]},
                "note": {"title": "批量建草稿单"},
            }
        )

    submit, read = batch.submit, uploads.read
    arrived: list[str] = []
    both_in, reading, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def together(*args: Any) -> Any:
        """两次调用都已计过次数、进到提交这一步，才放第一个往下走，第二个紧随其后。"""
        arrived.append("in")
        if len(arrived) == 1:
            await both_in.wait()
        else:
            both_in.set()
            await reading.wait()
        return await submit(*args)

    async def slow_storage(*args: Any) -> bytes:
        """第一份文件读得慢：它已经查过本轮没有别的批，还没存下来。"""
        if not reading.is_set():
            reading.set()
            await go.wait()
        return await read(*args)

    monkeypatch.setattr(uploads, "read", slow_storage)
    monkeypatch.setattr(batch, "submit", together)
    running = [asyncio.create_task(call(client, auth, "systems_call", asked[0]))]
    try:
        async with asyncio.timeout(TIMEOUT):
            while not arrived:
                assert not running[0].done()
                await asyncio.sleep(0.01)
            running.append(asyncio.create_task(call(client, auth, "systems_call", asked[1])))
            await reading.wait()
            await waiting_on_locks(db_engine, running[1:])
            go.set()
            first, second = await asyncio.gather(*running)
    finally:
        for one in running:
            one.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    assert first["status"] == "queued"
    assert second["error"] == "batch_exists" and "交回你" in second["message"]
    await batches.release(app, task)
    await batches.run_all(db_session, db_engine)
    assert [item["sku"] for item in fake.sent] == ["A"]
