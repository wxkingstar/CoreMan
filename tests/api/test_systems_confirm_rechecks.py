"""业务系统写操作点确认那一刻和执行途中的复查：不能再执行的停下，群里确认的按确认人执行。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from coreman.core.db.models import (
    BotSystemGrant,
    InboundEvent,
    SystemCall,
    Task,
    User,
)
from coreman.core.systems_catalog import batch, confirm
from tests.api import test_api_task_client_group_writes as group_writes
from tests.api import test_systems_batch_writes as batches
from tests.api.test_systems_batch_writes import (
    click,
    lines,
    resumed,
    row,
    run_all,
    run_next,
    state_of,
    statuses,
    submit,
    text_of,
    updates,
)
from tests.api.test_systems_batch_writes import release as release_batch
from tests.api.test_systems_work_writes import BLIND, _card, _fail, _sweep, _work
from tests.api.test_systems_write_confirm import (
    batch as staged_writes,
)
from tests.api.test_systems_write_confirm import (
    draft,
    last_update,
    press,
    release,
    run_click,
    stage,
    turn,
)

fake = batches.fake
storage = batches.storage
group_members = group_writes.group_members


async def _press_batch(
    db_session: Any, db_engine: Any, bot: Any, origin: Task, verb: str = "confirm", **who: str
) -> str:
    """群里的人点整批那张卡。"""
    state = await state_of(db_session)
    pressed = await press(db_session, bot, origin, state.id, verb, chat_type="group", **who)
    action = {**pressed.payload["card_action"], "event_key": batch.CARD_EVENT}
    pressed.payload = {**pressed.payload, "card_action": action}
    event = await db_session.get(InboundEvent, pressed.inbound_event_id)
    raw = json.loads(json.dumps(event.payload))
    raw["raw"]["event"]["action"]["value"] = action
    event.payload = raw
    await db_session.commit()
    return await run_click(db_session, db_engine, pressed)


async def _run_tasks(db_session: Any) -> list[Task]:
    return list(await db_session.scalars(select(Task).where(Task.kind == batch.RUN_KIND)))


# ---- 整批：点确认时 ------------------------------------------------------------------------


async def test_a_batch_that_lost_its_write_permission_is_refused_as_a_whole(
    client, app, db_session, db_engine, fake
) -> None:
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("A"), row("B")))
    await release_batch(app, task)
    await db_session.execute(update(BotSystemGrant).values(allow_write=False))
    await db_session.commit()
    state = await state_of(db_session)
    assert (
        await click(db_session, db_engine, bot, task, state.id, "confirm")
        == "systems_batch_refused"
    )
    # 一段都没排：不是先说「正在执行」、过一会儿才说停了。
    assert await _run_tasks(db_session) == [] and fake.sent == []
    assert await statuses(db_session) == ["skipped", "skipped"]
    shown = text_of((await updates(db_session))[-1])
    assert "已不能执行（" in shown and "没有该系统的写入权限" in shown and "整批都没有执行" in shown
    (follow,) = await resumed(db_session)
    told = follow.payload[confirm.RESULT_KEY]
    assert "没有该系统的写入权限" in told and "整批都没有执行，不要自行重试" in told


@pytest.mark.parametrize("why", ["revoked", "employee_disabled"])
async def test_the_group_card_of_a_refused_batch_keeps_the_reason_out_of_the_group(
    client, app, db_session, db_engine, fake, why
) -> None:
    """调度员代发到任务群的摘要卡：原因可能带着请求的内容，群里只说没执行，原因交给员工。"""
    bot, lead, user, task, _, _ = await _work(db_session, app)
    await submit(client, app, task, user, lines(row("A"), row("B")))
    await release_batch(app, task)
    if why == "revoked":
        await db_session.execute(update(BotSystemGrant).values(allow_write=False))
        reason = "没有该系统的写入权限"
    else:
        # 发卡的调度员还在，准备这一批的员工被停用了：不能再用它的授权去写。
        bot.enabled = False
        reason = "无法以你的身份调用业务系统"
    await db_session.commit()
    assert await _press_batch(db_session, db_engine, lead, task) == "systems_batch_refused"
    assert await _run_tasks(db_session) == [] and fake.sent == []
    assert text_of((await updates(db_session))[-1]) == "已不能执行，整批都没有执行。"
    (follow,) = await resumed(db_session)
    assert reason in follow.payload[confirm.RESULT_KEY]


async def test_a_batch_confirmed_in_the_group_runs_as_whoever_confirmed(
    client, app, db_session, db_engine, fake, group_members, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    bot, svc, clicker, late, task, _ = await group_writes.group_turn(db_session, app)
    clicker_id = clicker.id
    out = await submit(client, app, task, svc, lines(row("A"), row("B"), row("C")))
    assert out["status"] == "pending_confirmation", out
    await release_batch(app, task)
    he: dict[str, str] = {"user_id": "clicker", "open_id": "ou_clicker"}
    assert await _press_batch(db_session, db_engine, bot, task, **he) == "systems_batch_started"
    assert await run_next(db_session, db_engine) and await run_next(db_session, db_engine)

    # 这一批已经是他的：别的群成员停不了，他自己停得了。
    other = {"user_id": "late", "open_id": "ou_late"}
    assert await _press_batch(db_session, db_engine, bot, task, batch.STOP, **other) == "ignored"
    assert (
        await _press_batch(db_session, db_engine, bot, task, batch.STOP, **he)
        == "systems_batch_stopping"
    )
    await run_all(db_session, db_engine)
    assert await statuses(db_session) == ["ok", "ok", "skipped"]

    # 每一段都以他的身份写进业务系统，平台的调用记录也是他，不是服务账号。
    wrote = [r for r in fake.requests if r.method == "POST"]
    assert [fake.subject(r) for r in wrote] == ["clicker", "clicker"]
    calls = await db_session.scalars(
        select(SystemCall.user_id).where(SystemCall.outcome == "confirmed_ok")
    )
    assert list(calls) == [clicker_id, clicker_id]


async def test_a_group_member_without_the_permission_cannot_start_the_batch(
    client, app, db_session, db_engine, fake, group_members
) -> None:
    """服务账号能写、点确认的人不能写：按他的权限复查，当场拒绝，不借服务账号的权限。"""
    bot, svc, _, _, task, _ = await group_writes.group_turn(db_session, app)
    await submit(client, app, task, svc, lines(row("A"), row("B")))
    await release_batch(app, task)

    def permissions(request: httpx.Request) -> httpx.Response:
        mine = ["stock:doc:read"] if fake.subject(request) == "clicker" else ["*"]
        return httpx.Response(200, json={"code": 0, "data": {"permissions": mine}})

    fake.routes[("GET", "/api/stock/me")] = permissions
    he = {"user_id": "clicker", "open_id": "ou_clicker"}
    assert await _press_batch(db_session, db_engine, bot, task, **he) == "systems_batch_refused"
    assert await _run_tasks(db_session) == [] and fake.sent == []


# ---- 整批：执行途中 ------------------------------------------------------------------------


async def test_disabling_the_asker_midway_stops_the_rest_of_the_batch(
    client, app, db_session, db_engine, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(batch, "CHUNK_ITEMS", 1)
    bot, user, task = await turn(db_session, app)
    await submit(client, app, task, user, lines(row("A"), row("B"), row("C")))
    await release_batch(app, task)
    state = await state_of(db_session)
    await click(db_session, db_engine, bot, task, state.id, "confirm")
    assert await run_next(db_session, db_engine)
    await db_session.execute(update(User).where(User.id == user.id).values(status="disabled"))
    await db_session.commit()
    await run_all(db_session, db_engine)
    assert [s["sku"] for s in fake.sent] == ["A"]
    assert await statuses(db_session) == ["ok", "skipped", "skipped"]
    final = text_of((await updates(db_session))[-1])
    assert "中途停下" in final and "提问人的账号已停用" in final


# ---- 逐条：点确认时 ------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["employee_disabled", "no_identity"])
async def test_writes_are_not_sent_once_the_employee_or_the_asker_no_longer_counts(
    client, app, db_session, db_engine, fake, why
) -> None:
    bot, lead, user, task, _, _ = await _work(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    # 群里没送到，改由调度员私聊发：点卡时外层只看发卡的调度员在不在。
    await _fail(db_session, await _card(db_session), BLIND)
    assert await _sweep(app) == 1
    if why == "employee_disabled":
        bot.enabled = False
    else:
        # 邮箱没了，签不出以他本人为主体的业务令牌。
        user.email = None
    await db_session.commit()
    state = await staged_writes(db_session)
    pressed = await press(db_session, lead, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_unavailable"
    assert not [r for r in fake.requests if r.method == "POST"]
    assert await last_update(db_session) == "无法以你的身份调用业务系统，没有执行。"
    (follow,) = await resumed(db_session)
    assert "都没有执行" in follow.payload[confirm.RESULT_KEY]
    # 这张卡用掉了：员工恢复后再点，也不会把旧内容发出去。
    bot.enabled, user.email = True, "reader@example.test"
    await db_session.commit()
    again = await press(db_session, lead, task, state.id)
    assert await run_click(db_session, db_engine, again) == "expired"
    assert not [r for r in fake.requests if r.method == "POST"]
