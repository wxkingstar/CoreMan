"""批量写执行到一半时别处也在改它（点停止、巡检另排了一段）：两边都算数，任务和消息都不重复。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import InteractionState, Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import batch
from tests.api import test_systems_batch_writes as batches
from tests.api.test_systems_batch_writes import fake, storage
from tests.integration.first_writer import meanwhile, uncommitted

# 沿用批量写用例的夹具。
__all__ = ["fake", "storage"]


async def another_turn(db_session: AsyncSession, task: Task) -> Task:
    """同一个人在同一个会话里的下一轮。"""
    new = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=task.bot_id,
            kind=task.kind,
            user_id=task.user_id,
            session_key=task.session_key,
            inbound_event_id=task.inbound_event_id,
            payload={k: v for k, v in task.payload.items() if k != "systems_catalog"},
            dedupe_key=f"turn:{uuid.uuid4()}",
        ),
    )
    assert new is not None
    new.status = "running"
    await db_session.commit()
    return new


async def staged(
    client: Any, app: Any, db_session: AsyncSession, task: Task, user: Any, *skus: str
) -> InteractionState:
    """这一轮交上来、已经发出确认卡的一批。"""
    out = await batches.submit(
        client, app, task, user, batches.lines(*(batches.row(sku) for sku in skus))
    )
    assert out["status"] == "pending_confirmation", out
    assert await batches.release(app, task)
    states = await db_session.scalars(
        select(InteractionState).where(InteractionState.kind == batch.KIND)
    )
    return next(s for s in states if s.state["origin_task_id"] == task.id)


async def reread(db_session: AsyncSession, state: InteractionState) -> dict[str, Any]:
    await db_session.refresh(state)
    return state.state


@pytest.mark.parametrize("step", ["progress", "next_chunk"])
async def test_a_stop_pressed_while_a_stretch_reports_is_not_lost(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    monkeypatch.setattr(batch, "PROGRESS_MIN_SECONDS", 0)
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B", "C")

    async def report(session: AsyncSession) -> None:
        mine = await session.get(InteractionState, state.id)
        assert mine is not None
        if step == "progress":
            await batch.progress(session, mine, chunk=1, done=1)
        else:
            assert await batch.next_chunk(session, mine, chunk=1)

    async with uncommitted(db_engine) as first:
        held = await first.get(InteractionState, state.id, with_for_update=True)
        assert held is not None
        assert await batch.admin_stop(first, app.state.cipher, held, by_asker=True)
        await first.flush()
        await meanwhile(db_engine, first, report)
    after = await reread(db_session, state)
    # 进度照样往前走，停止也还在。
    assert after[batch.STOP] is True
    assert after["progress_n"] == 1 if step == "progress" else after["chunk"] == 2
    await batches.run_all(db_session, db_engine)
    assert await batches.statuses(db_session) == ["skipped"] * 3
    assert fake.sent == []


@pytest.mark.parametrize("step", ["pause", "progress", "next_chunk"])
async def test_a_stretch_replaced_meanwhile_leaves_the_batch_alone(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    monkeypatch.setattr(batch, "PROGRESS_MIN_SECONDS", 0)
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B")
    await db_session.execute(
        update(Task).where(Task.kind == batch.RUN_KIND).values(status="failed")
    )
    await db_session.commit()

    async def report(session: AsyncSession) -> bool | None:
        mine = await session.get(InteractionState, state.id)
        assert mine is not None
        if step == "pause":
            return await batch.pause(session, app.state.cipher, mine, batch.PAUSE_FAILURES, chunk=1)
        if step == "next_chunk":
            return await batch.next_chunk(session, mine, chunk=1)
        await batch.progress(session, mine, chunk=1, done=1)
        return None

    async with uncommitted(db_engine) as first:
        # 巡检当它丢了、另排了一段，正要提交；其实它还活着，刚好走到这一步。
        with monkeypatch.context() as patched:
            patched.setattr(first, "commit", first.flush)
            assert await batch.revive(first, batch.utcnow()) == 1
        done, _ = await meanwhile(db_engine, first, report)
    assert not done
    after = await reread(db_session, state)
    assert after["chunk"] == 2 and "paused" not in after and "progress_n" not in after
    assert await batches.notices(db_session) == []
    await batches.run_all(db_session, db_engine)
    assert [item["sku"] for item in fake.sent] == ["A", "B"]


async def test_a_pause_waits_for_someone_reading_the_card(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, "A", "B")

    async def pause(session: AsyncSession) -> bool:
        mine = await session.get(InteractionState, state.id)
        assert mine is not None
        return await batch.pause(session, app.state.cipher, mine, batch.PAUSE_FAILURES, chunk=1)

    async with uncommitted(db_engine) as first:
        # 有人点了张旧卡片：锁住看了一眼，什么也没改。暂停等它一下，不能就此算了。
        await first.get(InteractionState, state.id, with_for_update=True)
        paused, waited = await meanwhile(db_engine, first, pause)
    assert (paused, waited) == (True, True)
    assert (await reread(db_session, state))["paused"]["reason"] == batch.PAUSE_FAILURES
    assert len(await batches.notices(db_session)) == 1


async def test_each_stretch_is_queued_once_per_batch(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    _, user, task = await batches.turn(db_session, app)
    later = await another_turn(db_session, task)
    for origin, skus in ((task, ("A", "B")), (later, ("C", "D"))):
        state = await staged(client, app, db_session, origin, user, *skus)
        for _ in range(2):
            async with make_session_factory(db_engine)() as session:
                mine = await session.get(InteractionState, state.id, with_for_update=True)
                assert mine is not None
                await batch.start(session, mine)
                await session.commit()
        queued = await db_session.scalars(
            select(Task).where(Task.kind == batch.RUN_KIND, Task.status == "queued")
        )
        mine_only = [t for t in queued if t.payload["batch_id"] == str(state.id)]
        assert [t.payload["chunk"] for t in mine_only] == [1]
    await batches.run_all(db_session, db_engine)
    assert sorted(item["sku"] for item in fake.sent) == ["A", "B", "C", "D"]


async def test_every_batch_shows_each_step_of_its_own_progress(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(batch, "PROGRESS_MIN_SECONDS", 0)
    bot, user, task = await batches.turn(db_session, app)
    later = await another_turn(db_session, task)
    for origin, skus in ((task, ("A", "B", "C")), (later, ("D", "E", "F"))):
        state = await staged(client, app, db_session, origin, user, *skus)
        before = len(await batches.updates(db_session))
        clicked = await batches.click(db_session, db_engine, bot, origin, state.id, "confirm")
        assert clicked == "systems_batch_started"
        await batches.run_all(db_session, db_engine)
        shown = [batches.text_of(c) for c in (await batches.updates(db_session))[before:]]
        for step in ("已处理 1 / 3", "已处理 2 / 3"):
            assert sum(step in text for text in shown) == 1


async def test_a_batch_notice_goes_out_once_per_batch_and_occasion(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    fake: Any,  # noqa: F811
) -> None:
    _, user, task = await batches.turn(db_session, app)
    later = await another_turn(db_session, task)
    for origin, sku in ((task, "A"), (later, "B")):
        state = await staged(client, app, db_session, origin, user, sku)
        for tag in ("paused:1", "paused:1", "finished:0", "finished:0"):
            await batch.notify(db_session, state, tag, f"{sku} {tag}")
        await db_session.commit()
    assert await batches.notices(db_session) == [
        "A paused:1",
        "A finished:0",
        "B paused:1",
        "B finished:0",
    ]


async def test_a_stop_pressed_during_the_failure_that_would_pause_the_batch_ends_it(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连续失败到该暂停的那一项还在发，发起人点了停止：当场收尾，不再问他要不要继续。"""
    skus = [f"DOWN{n}" for n in range(batch.FAIL_STREAK)] + ["A", "B"]
    _, _, state = await batches.confirmed(client, app, db_session, db_engine, *skus)
    send, sent = batch.proxy.send, 0

    async def sending(*args: Any, **kwargs: Any) -> Any:
        nonlocal sent
        sent += 1
        if sent == batch.FAIL_STREAK:
            async with make_session_factory(db_engine)() as session:
                row = await session.get(InteractionState, state.id, with_for_update=True)
                assert row is not None
                assert await batch.admin_stop(session, app.state.cipher, row, by_asker=True)
                await session.commit()
        return await send(*args, **kwargs)

    monkeypatch.setattr(batch.proxy, "send", sending)
    await batches.run_all(db_session, db_engine)

    assert (
        await batches.statuses(db_session) == ["http_error"] * batch.FAIL_STREAK + ["skipped"] * 2
    )
    # 最后一张卡说明是按他的要求停的，不留暂停卡，也不发「请选择继续或停止」。
    card = (await batches.updates(db_session))[-1]
    assert "按发起人的要求停止" in batches.text_of(card)
    assert batch.STOP not in batches.buttons(card).values()
    assert not any("已暂停" in text for text in await batches.notices(db_session))
    # AI 员工那边接着说明，不再一直等着。
    follow = await db_session.scalar(
        select(Task).where(Task.dedupe_key == f"systems-write:{state.id}:resume")
    )
    assert follow is not None
