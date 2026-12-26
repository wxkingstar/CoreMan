"""写操作确认卡：到期清理、发送失败、追加内容和点击撞在一起时，不盖掉先到的那一边。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import InteractionState, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_catalog_member as member
from tests.api.test_system_write_batches_overlapping import deliver, next_turn, sends
from tests.api.test_systems_catalog_member import fake as member_system
from tests.api.test_systems_catalog_member import fresh_caches
from tests.api.test_systems_confirm_settling import file_card
from tests.api.test_systems_write_confirm import (
    batch,
    card_parts,
    draft,
    fake,
    release,
    stage,
    turn,
)
from tests.integration.lockstep import TIMEOUT, at_once
from tests.integration.worker_helpers import seed_bot

# 沿用这几个文件的夹具。
__all__ = ["fake", "fresh_caches", "member_system"]

# 点「重新发起」时被改的那张旧卡。
CLICKED = {"dedupe_key": "click:resend", "chat_id": "oc_private", "message_id": "om_clicked"}


async def staged_cards(
    client: Any, app: Any, db_session: AsyncSession, count: int
) -> list[InteractionState]:
    """同一个会话里连着几条消息，各发出一张确认卡。"""
    _, user, task = await turn(db_session, app)
    turns = [task, *[await next_turn(db_session, task) for _ in range(count - 1)]]
    for number, one in enumerate(turns):
        (out,) = await stage(client, app, one, user, draft(f"SKU-{number}"))
        assert out["status"] == "pending_confirmation", out
        assert await release(app, one)
    await deliver(db_session)
    rows = await db_session.scalars(
        select(InteractionState).where(InteractionState.kind == confirm.KIND)
    )
    by_turn = {row.scope_key: row for row in rows}
    return [by_turn[str(one.id)] for one in turns]


async def sweep(db_engine: AsyncEngine, minutes_after: timedelta) -> int:
    async with make_session_factory(db_engine)() as session:
        handled = await confirm.sweep(session, utcnow() + minutes_after + timedelta(minutes=1))
        await session.commit()
    return handled


async def shown(db_session: AsyncSession) -> list[tuple[str, str]]:
    """(被改的卡片, 改成的内容)，按先后。"""
    rows = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id)
    )
    return [(row.target["message_id"], str(row.payload["card"])) for row in rows]


# ---- 到期清理 ----------------------------------------------------------------------------


async def test_every_expired_card_says_so_and_says_when_it_is_gone(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    first, second = await staged_cards(client, app, db_session, 2)
    cards = [f"om_{item.id}" for item in await sends(db_session)]
    assert len(cards) == 2

    assert await sweep(db_engine, confirm.TTL) == 2
    assert await sweep(db_engine, confirm.TTL) == 0
    expired = await shown(db_session)
    assert sorted(m for m, _ in expired) == sorted(cards)
    assert all("重新发起" in text and "resend:" in text for _, text in expired)

    # 重新发起的那张再过期，也要改成已过期。
    async with make_session_factory(db_engine)() as session:
        state = await session.get(InteractionState, first.id, with_for_update=True)
        assert state is not None
        later = utcnow() + confirm.TTL
        body = {"schema": "2.0", "body": {"elements": []}}
        assert await confirm.resend(session, state, body, later, **CLICKED)
        await session.commit()
    await deliver(db_session)
    again = f"om_{(await sends(db_session))[-1].id}"
    assert again not in cards
    before = len(await shown(db_session))
    assert await sweep(db_engine, confirm.TTL * 2) == 1
    ((message, text),) = (await shown(db_session))[before:]
    assert message == again and "重新发起" in text

    # 保留期满：两张都改成不能再重发，内容清掉。
    before = len(await shown(db_session))
    assert await sweep(db_engine, confirm.KEEP + confirm.TTL) == 2
    gone = (await shown(db_session))[before:]
    assert sorted(m for m, _ in gone) == sorted([again, cards[1]])
    assert all("已经清理" in text and "resend:" not in text for _, text in gone)
    left = await db_session.scalars(
        select(InteractionState.id).where(InteractionState.id.in_([first.id, second.id]))
    )
    assert left.all() == []


@pytest.mark.usefixtures("fresh_caches", "member_system")
async def test_a_members_expired_card_is_updated_once_however_often_it_is_swept(
    app: Any, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """成员自己的确认卡不能重发，保留期内每次清理都会再看到它。"""
    _, _, _, access = await member.setup(db_session)
    async with member.agent(app, access) as mine:
        for sku in ("SKU-1", "SKU-2"):
            body = {"sku": sku, "quantity": 3}
            args = {"system": "stock", "operation_id": "createDraft", "body": body}
            out = await member.call(mine, "systems_call", args)
            assert out["confirmation_id"]
    await deliver(db_session)
    for _ in range(3):
        assert await sweep(db_engine, confirm.TTL) == 2
    cards = [f"om_{item.id}" for item in await sends(db_session)]
    expired = await shown(db_session)
    assert sorted(m for m, _ in expired) == sorted(cards) and len(cards) == 2
    assert all("已过期" in text for _, text in expired)


async def test_a_card_being_answered_is_left_alone_and_does_not_hold_up_the_others(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    answered, other = await staged_cards(client, app, db_session, 2)
    async with make_session_factory(db_engine)() as click:
        state = await click.get(InteractionState, answered.id, with_for_update=True)
        assert state is not None
        state.status = "submitted"
        await click.flush()
        # 到期前一刻点了确认、还没提交：清理不等它，先处理别的。
        async with asyncio.timeout(TIMEOUT):
            assert await sweep(db_engine, confirm.TTL) == 1
        await click.commit()

    rows = [
        await db_session.get(InteractionState, one.id, populate_existing=True)
        for one in (answered, other)
    ]
    assert [row and row.status for row in rows] == ["submitted", "expired"]
    ((_, text),) = await shown(db_session)
    assert "已过期" in text


# ---- 卡片没发出去 --------------------------------------------------------------------------


async def refused(db_session: AsyncSession) -> None:
    """飞书拒收了所有还没发出的消息。"""
    await db_session.execute(
        update(OutboxItem)
        .where(OutboxItem.kind == "send", OutboxItem.status == "pending")
        .values(status="failed", last_error="Feishu -2: message too large")
    )
    await db_session.commit()


async def report(db_engine: AsyncEngine) -> int:
    async with make_session_factory(db_engine)() as session:
        handled = await confirm.undelivered(session, utcnow())
        await session.commit()
    return handled


async def notices(db_session: AsyncSession) -> list[str]:
    rows = await sends(db_session, OutboxItem.status == "pending")
    return [str(row.payload) for row in rows]


async def test_each_card_that_never_arrived_is_reported_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    await staged_cards(client, app, db_session, 2)
    await db_session.execute(
        update(OutboxItem).where(OutboxItem.kind == "send").values(status="pending")
    )
    await refused(db_session)
    assert [await report(db_engine), await report(db_engine)] == [2, 0]
    told = await notices(db_session)
    assert len(told) == 2 and all("没有执行" in text for text in told)


async def test_each_file_card_that_never_arrived_is_reported_once(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    now = utcnow() + timedelta(hours=1)
    for _ in range(2):
        await file_card(db_session, bot.id, now, status="open")
    await db_session.execute(update(OutboxItem).values(status="pending"))
    await refused(db_session)
    assert [await report(db_engine), await report(db_engine)] == [2, 0]
    told = await notices(db_session)
    assert len(told) == 2 and all("上传卡发送失败" in text for text in told)


async def test_a_card_sent_again_meanwhile_is_not_voided(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    (card,) = await staged_cards(client, app, db_session, 1)
    await db_session.execute(
        update(OutboxItem)
        .where(OutboxItem.kind == "send")
        .values(status="failed", last_error="Feishu -2: message too large")
    )
    card.status = "expired"
    await db_session.commit()

    async def resend() -> bool:
        async with make_session_factory(db_engine)() as session:
            state = await session.get(InteractionState, card.id, with_for_update=True)
            assert state is not None
            body = {"schema": "2.0", "body": {"elements": []}}
            sent = await confirm.resend(session, state, body, utcnow(), **CLICKED)
            await session.commit()
            return sent

    row = select(InteractionState.id).where(InteractionState.id == card.id)
    assert await at_once(db_engine, row, resend(), report(db_engine)) == [True, 0]
    # 新卡还能确认，也没有告诉他「以后也不会执行」。
    state = await batch(db_session)
    assert state.status == "open" and not state.state.get("undelivered")
    assert not any("不会执行" in text for text in await notices(db_session))


# ---- 收尾发卡时还有一项正在提交 ------------------------------------------------------------


@pytest.mark.parametrize("staged_first", [True, False], ids=["staged-first", "card-first"])
async def test_what_the_card_shows_is_what_the_agent_was_told(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    staged_first: bool,
) -> None:
    _, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    state = await batch(db_session)
    calls = [stage(client, app, task, user, draft("SKU-2")), release(app, task)]
    row = select(InteractionState.id).where(InteractionState.id == state.id)
    done = await at_once(db_engine, row, *(calls if staged_first else reversed(calls)))
    (late,), sent = done if staged_first else reversed(done)

    assert sent is True
    (item,) = await sends(db_session)
    _, panel = card_parts(item.payload["card"])
    kept = await batch(db_session)
    items = confirm.unseal(app.state.cipher, task.id, kept.state)
    assert kept.state["sent"] and "SKU-1" in str(panel)
    if staged_first:
        # 告诉 AI 员工「等确认」的那一项，卡片上要有，确认后也会执行。
        assert late["status"] == "pending_confirmation"
        assert "SKU-2" in str(panel) and len(items) == 2
    else:
        # 卡已经发出：晚到的不能悄悄加进去。
        assert late["error"] == "confirmation_closed"
        assert "SKU-2" not in str(panel) and len(items) == 1
