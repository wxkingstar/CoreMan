"""整批写操作：哪些回合不能提交，以及没开跑的批次在管理台显示成什么。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select

from coreman.core.assistants.kinds import BOT_HELP_KIND
from coreman.core.db.models import (
    BotSystemGrant,
    InteractionState,
    OutboxItem,
    SystemBatchItem,
    SystemCall,
    Task,
)
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_batch_writes as writes
from tests.api.conftest import login_as
from tests.api.test_api_task_client_writes import api_turn
from tests.api.test_systems_catalog import bearer
from tests.api.test_systems_proxy_upload import IMAGES, form_op, upload
from tests.api.test_systems_write_confirm import turn
from tests.integration.assistant_helpers import into_assistant

# 复用批量写操作用例的假业务系统与临时存储。
fake = writes.fake
storage = writes.storage
lines, row, submit, release = writes.lines, writes.row, writes.submit, writes.release
click, state_of, statuses, run_next = (
    writes.click,
    writes.state_of,
    writes.statuses,
    writes.run_next,
)

URL = "/api/admin/system-batches"


# 不能提交 ----------------------------------------------------------------------------------------


async def _no_write_grant(app: Any, session: Any) -> tuple[Any, Task]:
    _, user, task = await turn(session, app, write=False)
    return user, task


async def _not_listed_by_the_caller(app: Any, session: Any) -> tuple[Any, Task]:
    _, user, task, _ = await api_turn(session, app, allowed_writes=["stock.cancelDocument"])
    return user, task


async def _silent_task(app: Any, session: Any) -> tuple[Any, Task]:
    _, user, task, _ = await api_turn(
        session, app, silent=True, allowed_writes=["stock.createDraft"]
    )
    return user, task


async def _personal_assistant(app: Any, session: Any) -> tuple[Any, Task]:
    bot, user, task = await turn(session, app)
    await into_assistant(session, bot, user)
    return user, task


async def _approved_beforehand(app: Any, session: Any) -> tuple[Any, Task]:
    # 所有者在审批里批准过、由个人助理调度来的一轮：没有人在飞书里点卡。
    _, user, task = await turn(session, app)
    task.kind = BOT_HELP_KIND
    task.payload = {**task.payload, "allow_write": True}
    await session.commit()
    return user, task


@pytest.mark.parametrize(
    ("prepare", "error", "recorded"),
    [
        (_no_write_grant, "write_not_allowed", ["denied"]),
        (_not_listed_by_the_caller, "write_not_allowed_by_caller", ["not_allowed"]),
        (_silent_task, "batch_unavailable", ["denied"]),
        (_personal_assistant, "batch_unavailable", []),
        (_approved_beforehand, "confirmation_unavailable", ["denied"]),
    ],
    ids=["no-write-grant", "caller-list", "silent", "assistant", "approved-beforehand"],
)
async def test_turns_that_cannot_submit_a_batch_stage_nothing(
    client,
    app,
    db_session,
    fake,
    prepare: Callable[[Any, Any], Awaitable[tuple[Any, Task]]],
    error: str,
    recorded: list[str],
) -> None:
    user, task = await prepare(app, db_session)
    out = await submit(client, app, task, user, lines(row("SKU-1"), row("SKU-2")))
    assert out["error"] == error and out["message"], out
    await _nothing_staged(app, db_session, task)
    assert fake.sent == []
    # 管理台的调用记录里看得到被拒的这一次。
    assert list(await db_session.scalars(select(SystemCall.outcome))) == recorded


async def test_operations_that_take_files_are_not_submitted_as_a_batch(
    client, app, db_session, fake
) -> None:
    fake.spec["paths"]["/api/stock/images"] = {"post": form_op("uploadImages", IMAGES, "write")}
    _, user, task = await turn(db_session, app)
    image = await upload(
        client, bearer(app, task, user), b"\x89PNG\r\n\x1a\n", "a.png", "image/png"
    )
    data = lines({"body": {"files": [{"upload_id": image.json()["upload_id"]}]}})
    out = await submit(client, app, task, user, data, operation_id="uploadImages")
    assert out["error"] == "batch_files_unsupported", out
    await _nothing_staged(app, db_session, task)
    # 同一轮里不带文件的写操作照样能整批提交。
    allowed = await submit(client, app, task, user, lines(row("SKU-1")))
    assert allowed["status"] == "pending_confirmation", allowed


async def _nothing_staged(app: Any, session: Any, task: Task) -> None:
    assert list(await session.scalars(select(InteractionState.id))) == []
    assert list(await session.scalars(select(SystemBatchItem.seq))) == []
    assert not await release(app, task)
    assert list(await session.scalars(select(OutboxItem.id))) == []


# 管理台显示 --------------------------------------------------------------------------------------


async def _waiting(app: Any, session: Any, engine: Any, bot: Any, task: Task) -> None:
    pass


async def _cancelled(app: Any, session: Any, engine: Any, bot: Any, task: Task) -> None:
    state = await state_of(session)
    assert await click(session, engine, bot, task, state.id, "cancel") == "systems_batch_cancelled"


async def _expired(app: Any, session: Any, engine: Any, bot: Any, task: Task) -> None:
    async with app.state.session_factory() as own:
        await confirm.sweep(own, utcnow() + confirm.TTL + timedelta(minutes=1))
        await own.commit()


async def _refused_on_confirm(app: Any, session: Any, engine: Any, bot: Any, task: Task) -> None:
    grant = await session.get(BotSystemGrant, (bot.id, "stock"))
    grant.allow_write = False
    await session.commit()
    state = await state_of(session)
    assert await click(session, engine, bot, task, state.id, "confirm") == "systems_batch_refused"


@pytest.mark.parametrize(
    ("settle", "phase"),
    [
        (_waiting, "awaiting"),
        (_cancelled, "cancelled"),
        (_expired, "expired"),
        (_refused_on_confirm, "not_started"),
    ],
    ids=["awaiting", "cancelled", "expired", "not-started"],
)
async def test_a_batch_that_never_ran_is_not_shown_as_running(
    client, app, db_session, db_engine, fake, settle, phase
) -> None:
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("SKU-1"), row("SKU-2")))
    assert await release(app, task)
    await settle(app, db_session, db_engine, bot, task)
    state = await state_of(db_session)
    before = (state.status, dict(state.state))

    await login_as(client, db_session, role="platform_admin")
    (item,) = (await client.get(URL)).json()["data"]["items"]
    assert (item["id"], item["phase"]) == (str(state.id), phase)
    # 点了确认又被拒的整批跳过，不再算待执行。
    refused = phase == "not_started"
    assert item["pending"] == (0 if refused else 2)
    assert item["started_at"] is None and item["finished_at"] is None
    # 没有在跑的东西可停。
    stopped = await client.post(f"{URL}/{state.id}/stop")
    assert stopped.status_code == 409, stopped.text
    after = await state_of(db_session)
    assert (after.status, dict(after.state)) == before
    assert await statuses(db_session) == ["skipped" if refused else "pending"] * 2
    assert not await run_next(db_session, db_engine) and fake.sent == []
