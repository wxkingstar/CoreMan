"""开通流程撞上别处正在做的改动：已了结的不被翻案，重复登记只有一条，别处刚改完的以新的为准。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import deprovisioning, lifecycle_runner, provisioning
from coreman.core.db.models import AssistantLifecycle, Bot, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.assistant_helpers import into_assistant, seed_standard
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.lifecycle_helpers import (
    OWNER_PID,
    FakeMessenger,
    FakeNode,
    assistant_app,
    flow_of,
    member,
    message_event,
    pool_relay,
    tick,
)
from tests.integration.test_assistant_provisioning import _clicked, install, offered

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def _opening(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[AssistantLifecycle, FakeMessenger, FakeNode]:
    """开通到一半：记录已经建好，下一步在节点上建目录。"""
    node, _ = install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    await tick(make_session_factory(db_engine), messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and flow.step == "init_workspace"
    # 放掉读事务，后面只看别的连接写下的结果。
    await db_session.commit()
    return flow, messenger, node


async def _stop(session: AsyncSession, flow: AssistantLifecycle) -> None:
    """本人这时要停用：进行中的开通就此取消，换成一条停用流程。"""
    bot = await session.get(Bot, flow.bot_id)
    assert bot is not None
    await deprovisioning.request(session, bot, trigger="owner", actor_id=flow.owner_id)


async def _outcome(session: AsyncSession, flow: AssistantLifecycle) -> tuple[Any, ...]:
    row = await session.get(AssistantLifecycle, flow.id, populate_existing=True)
    assert row is not None
    return row.outcome, row.error_code, row.attempts, row.next_attempt_at


CANCELLED = ("cancelled", "deprovision_requested", 0, None)


@pytest.mark.parametrize("permanent", [True, False])
async def test_a_step_failing_as_the_owner_stops_does_not_reopen_the_cancelled_flow(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    permanent: bool,
) -> None:
    """步骤失败回滚之后、记下失败之前，本人抢先停用：仍算取消，也不再告诉他「开通没有完成」。"""
    flow, _, _ = await _opening(db_engine, db_session, monkeypatch)
    factory = make_session_factory(db_engine)
    async with uncommitted(db_engine) as first:
        await _stop(first, flow)
        told, waited = await meanwhile(
            db_engine,
            first,
            lambda _: lifecycle_runner._settle_failure(
                factory, flow.id, "bot_missing", permanent=permanent, now=utcnow()
            ),
        )
    assert waited and told == []
    assert await _outcome(db_session, flow) == CANCELLED


async def test_pushing_a_flow_back_leaves_one_that_is_being_handled_alone(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兜底推后时这条流程正被别处改着：不等它（这一轮后面还有别人的流程），也不动它；
    等那边了结了再来推，也不把它拉回来。"""
    flow, _, _ = await _opening(db_engine, db_session, monkeypatch)
    factory = make_session_factory(db_engine)
    async with uncommitted(db_engine) as first:
        await _stop(first, flow)
        _, waited = await meanwhile(
            db_engine,
            first,
            lambda _: lifecycle_runner._push_back(factory, flow.id, "KeyError", utcnow()),
        )
    assert not waited
    assert await _outcome(db_session, flow) == CANCELLED
    await db_session.commit()
    await lifecycle_runner._push_back(factory, flow.id, "KeyError", utcnow())
    assert await _outcome(db_session, flow) == CANCELLED


async def test_a_flow_that_already_ended_is_not_expired_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重发卡片时他已不在开通范围：流程按「不在范围」了结，旧卡片到期不改这个结论与时刻。"""
    install(monkeypatch)
    _, owner, inbound, messenger = await offered(db_engine, db_session)
    factory = make_session_factory(db_engine)
    await db_session.execute(
        update(AssistantLifecycle).values(
            deadline=AssistantLifecycle.deadline - provisioning.OFFER_RESEND - timedelta(minutes=1)
        )
    )
    db_session.add(
        Setting(
            key="assistant_eligibility",
            value={"mode": "listed", "department_ids": [], "user_ids": []},
        )
    )
    await db_session.commit()
    await inbound.accept(message_event())
    await tick(factory, messenger)
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and (flow.outcome, flow.error_code) == ("ineligible", "not_listed")
    ended = flow.finished_at
    later = provisioning.OFFER_TTL.total_seconds() + 1
    assert (await tick(factory, messenger, later=later))["assistant_offers_expired"] == 0
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and (flow.outcome, flow.finished_at) == ("ineligible", ended)


async def test_a_message_sent_just_before_the_card_expires_still_brings_a_new_card(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """卡片到期前一刻他又发来一条，已登记要重发：下一轮先发新卡片，不当成没人理而了结。"""
    install(monkeypatch)
    _, owner, inbound, messenger = await offered(db_engine, db_session)
    await db_session.execute(
        update(AssistantLifecycle).values(deadline=utcnow() - timedelta(seconds=1))
    )
    await db_session.commit()
    await inbound.accept(message_event())
    counts = await tick(make_session_factory(db_engine), messenger)
    assert counts["assistant_offers_expired"] == 0 and len(messenger.cards) == 2
    flow = await flow_of(db_session, owner.id)
    assert flow is not None and (flow.step, flow.finished_at) == ("offered", None)
    assert flow.deadline is not None and flow.deadline > utcnow()


async def test_two_first_messages_at_once_open_one_flow(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连着发来两条，两个网关进程同时登记：后一条照常处理完，只有一条流程、一张开通卡片。"""
    install(monkeypatch)
    app, owner = await assistant_app(db_session), await member(db_session)
    await pool_relay(db_session)
    await db_session.commit()
    app_id, owner_id = app.id, owner.id

    async def message(session: AsyncSession) -> None:
        await provisioning.request_offer(
            session, app_id=app_id, owner_id=owner_id, platform_user_id=OWNER_PID
        )

    async with uncommitted(db_engine) as first:
        await message(first)
        assert await meanwhile(db_engine, first, message) == (None, True)
    messenger = FakeMessenger()
    await tick(make_session_factory(db_engine), messenger)
    assert len(messenger.cards) == 1
    assert await db_session.scalar(select(func.count()).select_from(AssistantLifecycle)) == 1


async def test_the_workspace_is_written_with_the_name_just_saved(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """管理台正在给这条记录改名：等它存好，工作目录里的说明用新名字。"""
    flow, messenger, node = await _opening(db_engine, db_session, monkeypatch)
    async with uncommitted(db_engine) as first:
        await first.execute(update(Bot).where(Bot.id == flow.bot_id).values(name="新名字"))
        _, waited = await meanwhile(
            db_engine, first, lambda _: tick(make_session_factory(db_engine), messenger)
        )
    assert waited
    [(operation, payload)] = node.calls
    assert operation == "workspace-init" and payload["content"].startswith("# 新名字\n")


@pytest.mark.parametrize("deleted", [True, False])
async def test_an_old_record_changed_meanwhile_does_not_fail_the_new_one(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    deleted: bool,
) -> None:
    """占着名字的旧记录正被管理员删除或改资料：等它存好再处理，开通一次走通。"""
    install(monkeypatch)
    owner, messenger = await _clicked(db_engine, db_session)
    owner_id, name = owner.id, f"assistant-{owner.id.hex[:16]}"
    old = await into_assistant(db_session, await seed_standard(db_session), owner)
    old.bot_key, old.enabled, old.assistant_state = name, False, "deprovisioned"
    await db_session.commit()
    old_id: uuid.UUID = old.id
    async with uncommitted(db_engine) as first:
        mine = Bot.id == old_id
        await first.execute(
            delete(Bot).where(mine) if deleted else update(Bot).where(mine).values(name="新名字")
        )
        _, waited = await meanwhile(
            db_engine, first, lambda _: tick(make_session_factory(db_engine), messenger)
        )
    assert waited
    db_session.expire_all()
    flow = await flow_of(db_session, owner_id)
    assert flow is not None
    assert (flow.step, flow.attempts, flow.error_code) == ("init_workspace", 0, None)
    new = await db_session.get(Bot, flow.bot_id)
    assert new is not None and new.id != old_id and new.bot_key == name
    kept = await db_session.get(Bot, old_id)
    if deleted:
        assert kept is None
    else:
        assert kept is not None and kept.name == "新名字" and kept.bot_key != name
