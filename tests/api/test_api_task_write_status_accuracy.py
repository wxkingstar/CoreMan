"""业务系统查询自己发起的任务时，写操作的状态要和实际发生的一致。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.api_tasks import service
from coreman.core.db.models import ApiTask, BotSystemGrant, InteractionState, User
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_write_confirm as singles
from tests.api.test_api_task_client_writes import api_turn
from tests.api.test_systems_write_confirm import batch, draft, press, release, run_click, stage

fake, batch_fake, storage = singles.fake, batches.fake, batches.storage

DOCUMENTS = ("POST", "/api/stock/documents")
ITEM = {"system": "stock", "operation": "createDraft"}


async def writes_of(app: Any, row_id: uuid.UUID) -> list[dict[str, Any]]:
    async with app.state.session_factory() as session:
        row = await session.get(ApiTask, row_id)
        writes: list[dict[str, Any]] = (await service.view(session, row))["writes"]
        return writes


async def sweep(app: Any, later: timedelta) -> None:
    async with app.state.session_factory() as session:
        await confirm.sweep(session, utcnow() + later)
        await session.commit()


async def the_next_day(app: Any) -> None:
    """定时清理先把已处理的挪到保留期满，保留期满再清一次。"""
    await sweep(app, timedelta(hours=2))
    await sweep(app, timedelta(hours=25))


async def test_a_confirmed_card_refused_on_recheck_is_reported_as_not_run(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    assert await release(app, task)
    state = await batch(db_session)
    await db_session.execute(update(BotSystemGrant).values(allow_write=False))
    await db_session.commit()
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_refused"
    assert singles.posts(fake) == []
    assert await writes_of(app, row_id) == [{**ITEM, "status": "not_run"}] * 2


async def test_a_card_confirmed_without_a_usable_employee_is_reported_as_not_run(
    client, app, db_session, db_engine, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.runtime.worker import systems_write_cards

    async def nobody(*_: Any) -> None:
        return None

    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    monkeypatch.setattr(systems_write_cards, "_context", nobody)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_unavailable"
    assert await writes_of(app, row_id) == [{**ITEM, "status": "not_run"}]


async def test_a_confirmed_batch_refused_on_recheck_is_not_left_pending(
    client, app, db_session, db_engine, batch_fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    data = batches.lines(batches.row("SKU-1"), batches.row("SKU-2"))
    await batches.submit(client, app, task, user, data)
    assert await batches.release(app, task)
    state = await batches.state_of(db_session)
    await db_session.execute(update(BotSystemGrant).values(allow_write=False))
    await db_session.commit()
    clicked = await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    assert clicked == "systems_batch_refused"
    (shown,) = await writes_of(app, row_id)
    assert (shown["status"], shown["items"]) == ("confirmed", {"skipped": 2})


async def test_the_item_being_sent_is_reported_as_running(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    seen: list[str] = []

    async def create(request: httpx.Request) -> httpx.Response:
        seen.extend(write["status"] for write in await writes_of(app, row_id))
        return httpx.Response(200, json={"code": 0, "data": {}})

    fake.routes[DOCUMENTS] = create
    await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    assert seen == ["running"]
    assert await writes_of(app, row_id) == [{**ITEM, "status": "succeeded"}]


async def test_outcomes_are_still_reported_the_next_day_without_the_request(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"), draft("SKU-3"))
    assert await release(app, task)
    state = await batch(db_session)
    answers = [httpx.Response(200, json={"code": 0, "data": {}}), httpx.Response(409, json={})]
    fake.routes[DOCUMENTS] = lambda request: answers.pop(0)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_failed"
    expected = [{**ITEM, "status": s} for s in ("succeeded", "failed", "not_run")]
    assert await writes_of(app, row_id) == expected
    await the_next_day(app)
    assert await writes_of(app, row_id) == expected
    # 请求内容照旧清掉，只留状态；任务记录的保留期过了，状态也清掉。
    async with app.state.session_factory() as session:
        (kept,) = await session.scalars(select(InteractionState))
        assert "enc" not in kept.state
    await sweep(app, timedelta(days=100))
    async with app.state.session_factory() as session:
        assert list(await session.scalars(select(InteractionState))) == []


@pytest.mark.parametrize("answer", ["cancel", "nobody"])
async def test_a_card_nobody_confirmed_is_still_reported_the_next_day(
    client, app, db_session, db_engine, fake, answer: str
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    if answer == "cancel":
        await run_click(db_session, db_engine, await press(db_session, bot, task, state.id, answer))
    await the_next_day(app)
    status = "rejected" if answer == "cancel" else "expired"
    assert await writes_of(app, row_id) == [{**ITEM, "status": status}]
    # 清理之后再点那张旧卡，什么都不会发生。
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "ignored"
    assert singles.posts(fake) == []


async def test_other_turns_keep_nothing_after_the_deadline(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await singles.turn(db_session, app)
    assert isinstance(user, User)
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    await run_click(db_session, db_engine, await press(db_session, bot, task, state.id))
    await the_next_day(app)
    async with app.state.session_factory() as session:
        assert list(await session.scalars(select(InteractionState))) == []
