"""业务系统查询任务时，写操作报的是什么状态：据此判断数据有没有写进去、要不要重发。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest

from coreman.core.api_tasks import service
from coreman.core.bus import tasks
from coreman.core.db.models import ApiTask, Task
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_batch_writes as batches
from tests.api import test_systems_write_confirm as singles
from tests.api.test_api_task_client_writes import api_turn
from tests.api.test_escalations import Signed
from tests.api.test_systems_write_confirm import (
    approving,
    batch,
    draft,
    press,
    release,
    run_click,
    stage,
    trust,
)

# 现成的 fixture：逐项确认和批量各用一份假业务系统，批量文件存在用例自己的临时目录。
fake, batch_fake, storage = singles.fake, batches.fake, batches.storage

DOCUMENTS = ("POST", "/api/stock/documents")


async def writes_of(client, row_id) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    """业务系统签名查询这条任务，拿到的 `writes`。"""
    client.auth = Signed("intake", "client-secret")
    try:
        got = await client.get(f"/api/infra/tasks/run/{row_id}", params={"user": "reader"})
    finally:
        client.auth = None
    assert got.status_code == 200, got.text
    return got.json()["data"]["writes"]  # type: ignore[no-any-return]


async def next_turn(session, task: Task) -> Task:  # type: ignore[no-untyped-def]
    """同一个 API 任务的下一轮（点完卡接着跑的那种）：同一个会话，载荷照旧指向这条任务。"""
    follow = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=task.bot_id,
            kind="chat",
            payload=dict(task.payload),
            session_key=task.session_key,
            user_id=task.user_id,
            inbound_event_id=task.inbound_event_id,
        ),
    )
    assert follow is not None
    follow.status, follow.claimed_by = "running", task.claimed_by
    await session.commit()
    return follow


def broken(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"code": 500, "message": "database down"})


def cut_off(request: httpx.Request) -> httpx.Response:
    """请求已经发出，等响应时断了：业务系统可能已经做了。"""
    raise httpx.ReadTimeout("no response", request=request)


ITEM = {"system": "stock", "operation": "createDraft"}


@pytest.mark.parametrize(("answer", "status"), [(broken, "failed"), (cut_off, "unknown")])
async def test_a_silent_write_that_did_not_succeed(
    client, app, db_session, fake, answer, status
) -> None:
    _, user, task, row = await api_turn(
        db_session, app, silent=True, allowed_writes=["stock.createDraft"]
    )
    fake.routes[DOCUMENTS] = answer
    await stage(client, app, task, user, draft("SKU-1"))
    assert await writes_of(client, row.id) == [{**ITEM, "status": status, "silent": True}]


def accepted(request: httpx.Request) -> httpx.Response:
    return httpx.Response(202, json={"code": 0, "data": {"changeNo": "C1", "status": "pending"}})


@pytest.mark.parametrize(
    ("answer", "status"), [(accepted, "submitted"), (broken, "failed"), (cut_off, "unknown")]
)
async def test_a_write_the_business_system_approves_itself(
    client, app, db_session, fake, answer, status
) -> None:
    approving(fake)
    _, user, task, row = await api_turn(db_session, app)
    await trust(db_session)
    fake.routes[DOCUMENTS] = answer
    await stage(client, app, task, user, draft("SKU-1"))
    # 收下了也只是交给对方审批，不能说已经写好。
    assert await writes_of(client, row.id) == [{**ITEM, "status": status}]


@pytest.mark.parametrize(("answer", "status"), [(broken, "failed"), (cut_off, "unknown")])
async def test_a_confirmed_write_that_failed_leaves_the_rest_not_run(
    client, app, db_session, db_engine, fake, answer, status
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"))
    assert await release(app, task)
    state = await batch(db_session)
    fake.routes[DOCUMENTS] = answer
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_failed"
    assert await writes_of(client, row_id) == [
        {**ITEM, "status": status},
        {**ITEM, "status": "not_run"},
    ]


async def test_a_confirmed_batch_in_progress_is_reported_item_by_item(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"), draft("SKU-2"), draft("SKU-3"))
    assert await release(app, task)
    state = await batch(db_session)
    seen: list[list[str]] = []

    async def create(request: httpx.Request) -> httpx.Response:
        # 业务系统正在处理这一项时，调用方来查。
        async with app.state.session_factory() as session:
            stored = await session.get(ApiTask, row_id)
            writes = (await service.view(session, stored))["writes"]
        seen.append([w["status"] for w in writes])
        return httpx.Response(200, json={"code": 0, "data": {}})

    fake.routes[DOCUMENTS] = create
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    # 发第 2 项时：第 1 项已写好，第 3 项还没轮到，不是「没有执行」。
    assert len(seen) == 3 and (seen[1][0], seen[1][2]) == ("succeeded", "running")
    assert await writes_of(client, row_id) == [{**ITEM, "status": "succeeded"}] * 3


async def test_writes_of_a_later_turn_are_listed_after_the_earlier_ones(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await stage(client, app, task, user, draft("SKU-1"))
    assert await release(app, task)
    state = await batch(db_session)
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    later = await next_turn(db_session, task)
    await stage(client, app, later, user, draft("SKU-2"), draft("SKU-3"))
    # 每张卡只算自己那一轮提的：第一张 1 项写好了，第二张 2 项还等人点。
    assert await writes_of(client, row_id) == [
        {**ITEM, "status": "succeeded"},
        {**ITEM, "status": "pending_confirm"},
        {**ITEM, "status": "pending_confirm"},
    ]


async def test_a_card_nobody_answered_in_time_is_expired(client, app, db_session, fake) -> None:
    _, user, task, row = await api_turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    state = await batch(db_session)
    # 这一轮还在跑、卡还没发出，等得再久也是「等确认」。
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await writes_of(client, row.id) == [{**ITEM, "status": "pending_confirm"}]
    assert await release(app, task)
    assert await writes_of(client, row.id) == [{**ITEM, "status": "pending_confirm"}]
    # 到点了，清理任务还没轮到它。
    state = await batch(db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await writes_of(client, row.id) == [{**ITEM, "status": "expired"}]
    # 清理任务把卡改成「已过期」、内容还留着可以重新发起：查到的仍是过期。
    assert await confirm.sweep(db_session, utcnow()) == 1
    await db_session.commit()
    kept = await batch(db_session)
    assert kept.status == "expired" and kept.expires_at > utcnow()
    assert await writes_of(client, row.id) == [{**ITEM, "status": "expired"}]


BATCH = {**ITEM, "batch": True}


async def test_a_batch_write_shows_its_overall_status_and_counts(
    client, app, db_session, db_engine, batch_fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    data = batches.lines(batches.row("SKU-1"), batches.row("BAD-2"), batches.row("SKU-3"))
    staged = await batches.submit(client, app, task, user, data)
    assert staged["status"] == "pending_confirmation", staged
    # 确认前没有各项的结果可报。
    assert await writes_of(client, row_id) == [{**BATCH, "status": "pending_confirm"}]
    assert await batches.release(app, task)
    assert await writes_of(client, row_id) == [{**BATCH, "status": "pending_confirm"}]

    state = await batches.state_of(db_session)
    clicked = await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    assert clicked == "systems_batch_started"
    assert await writes_of(client, row_id) == [
        {**BATCH, "status": "confirmed", "items": {"pending": 3}}
    ]
    assert await batches.run_all(db_session, db_engine) == 1
    assert await writes_of(client, row_id) == [
        {**BATCH, "status": "confirmed", "items": {"ok": 2, "http_error": 1}}
    ]
    # 下一轮又提了一批：条数各算各的。
    later = await next_turn(db_session, task)
    again = await batches.submit(client, app, later, user, batches.lines(batches.row("SKU-4")))
    assert again["status"] == "pending_confirmation", again
    assert await writes_of(client, row_id) == [
        {**BATCH, "status": "confirmed", "items": {"ok": 2, "http_error": 1}},
        {**BATCH, "status": "pending_confirm"},
    ]


async def test_a_batch_write_that_was_cancelled_or_expired(
    client, app, db_session, db_engine, batch_fake
) -> None:
    bot, user, task, row = await api_turn(db_session, app)
    row_id = row.id
    await batches.submit(client, app, task, user, batches.lines(batches.row("SKU-1")))
    assert await batches.release(app, task)
    state = await batches.state_of(db_session)
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db_session.commit()
    assert await writes_of(client, row_id) == [{**BATCH, "status": "expired"}]
    state.expires_at = utcnow() + timedelta(minutes=5)
    await db_session.commit()
    clicked = await batches.click(db_session, db_engine, bot, task, state.id, "cancel")
    assert clicked == "systems_batch_cancelled"
    assert await writes_of(client, row_id) == [{**BATCH, "status": "rejected"}]
    assert batch_fake.sent == []
