"""写操作确认卡过期、重新发起、批量暂停之后继续：能不能再发、保留到什么时候、什么时候再停。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import InteractionState, OutboxItem
from coreman.core.systems_catalog import batch as batches
from coreman.core.systems_catalog import confirm
from coreman.core.timeutils import utcnow
from tests.api import test_systems_batch_writes as batch_writes
from tests.api import test_systems_catalog_member as member_writes
from tests.api.test_systems_batch_writes import (
    fake as batch_system,  # noqa: F401 批量写操作的假业务系统
)
from tests.api.test_systems_batch_writes import (
    small_trial,  # noqa: F401
    storage,  # noqa: F401 批量明细写到临时目录
)
from tests.api.test_systems_catalog_member import (
    fake as member_system,  # noqa: F401 成员目录的假业务系统
)
from tests.api.test_systems_catalog_member import fresh_caches  # noqa: F401
from tests.api.test_systems_write_confirm import (
    batch,
    draft,
    last_update,
    posts,
    press,
    release,
    run_click,
    stage,
    turn,
)
from tests.api.test_systems_write_confirm import (
    fake as write_system,  # noqa: F401 单项写操作的假业务系统
)
from tests.fakes.business_system import FakeBusinessSystem


async def _delivered(session: AsyncSession) -> int:
    """确认卡都送到了飞书；返回一共发过几张。"""
    cards = list(await session.scalars(select(OutboxItem).where(OutboxItem.kind == "send")))
    for number, card in enumerate(cards):
        card.status = "sent"
        card.payload = {**card.payload, "_feishu_message_id": f"om_card_{number}"}
    await session.commit()
    return len(cards)


async def _latest_card(session: AsyncSession) -> dict[str, Any]:
    """卡片最后一次被改成的样子。"""
    item = await session.scalar(
        select(OutboxItem).where(OutboxItem.kind == "card_update").order_by(OutboxItem.id.desc())
    )
    assert item is not None
    return item.payload["card"]  # type: ignore[no-any-return]


async def _sweep(app: Any, now: datetime) -> int:
    async with app.state.session_factory() as session:
        handled = await confirm.sweep(session, now)
        await session.commit()
    return handled


# ---- 成员本机 Agent 的确认卡 ----


async def test_an_expired_member_card_sends_the_member_back_to_the_agent(
    app: Any,
    db_session: AsyncSession,
    member_system: FakeBusinessSystem,  # noqa: F811
) -> None:
    """卡是成员自己电脑上的 Agent 提交的：过期后没有「重新发起」，让他回到那边重新提交。"""
    bot, _, _, access = await member_writes.setup(db_session)
    write = {
        "system": "stock",
        "operation_id": "createDraft",
        "body": {"sku": "SKU-9", "quantity": 1},
    }
    async with member_writes.agent(app, access) as client:
        staged = await member_writes.call(client, "systems_call", write)
        assert staged["status"] == "pending_confirmation"
        confirmation = staged["confirmation_id"]
        assert await _delivered(db_session) == 1
        state = await db_session.get(InteractionState, uuid.UUID(confirmation))
        assert state is not None
        state.expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()

        assert await _sweep(app, utcnow()) == 1
        card = await _latest_card(db_session)
        assert "请回到发起的地方重新提交" in str(card) and "重新发起" not in str(card)
        assert member_writes._buttons(card) == []
        await db_session.refresh(state)
        for verb in ("confirm", confirm.RESEND):
            answered = await member_writes.click(app, db_session, bot, confirmation, verb)
            assert answered == "ignored"
        result = await member_writes.call(
            client, "systems_call_result", {"confirmation_id": confirmation}
        )
        assert result["status"] == "expired"
    assert await _delivered(db_session) == 1 and posts(member_system) == []


# ---- 重新发起 ----


async def test_a_card_still_waiting_is_not_sent_again(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    write_system: FakeBusinessSystem,  # noqa: F811
) -> None:
    """卡还有效：不会同时出现两张都能点的确认卡，手里这张照常能确认。"""
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    early = await press(db_session, bot, task, state.id, confirm.RESEND)
    assert await run_click(db_session, db_engine, early) == "ignored"
    # 各种确认卡（写操作、云资源、批量、个人助理）共用这一步：它自己也不给还有效的卡重发。
    async with app.state.session_factory() as session:
        waiting = await session.get(InteractionState, state.id)
        again = await confirm.resend(
            session, waiting, {}, utcnow(), dedupe_key="again", chat_id="oc_private", message_id="m"
        )
        await session.commit()
    assert again is False and await _delivered(db_session) == 1
    pressed = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, pressed) == "systems_write_done"
    assert posts(write_system) == ["/api/stock/documents"]


async def test_sending_again_does_not_extend_how_long_the_content_is_kept(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    write_system: FakeBusinessSystem,  # noqa: F811
) -> None:
    """暂存的内容从第一次发卡起只留 24 小时：快到期时重发一张，也不会因此再留一天。"""
    bot, user, task = await turn(db_session, app)
    await stage(client, app, task, user, draft("SKU-1"))
    await release(app, task)
    state = await batch(db_session)
    now = utcnow()
    first = now - timedelta(hours=23, minutes=50)
    state.state = {**state.state, "first_sent_at": first.isoformat()}
    state.expires_at = now - timedelta(seconds=1)
    await db_session.commit()
    resend = await press(db_session, bot, task, state.id, confirm.RESEND)
    assert await run_click(db_session, db_engine, resend) == "systems_write_resent"
    assert await _delivered(db_session) == 2
    assert confirm.keep_until(await batch(db_session)) == first + timedelta(hours=24)

    # 新卡也过期时，第一次发卡已经满 24 小时：内容清掉，不能再重发。
    assert await _sweep(app, utcnow() + timedelta(minutes=61)) == 1
    assert "不能再重新发起" in await last_update(db_session)
    assert batch_writes.buttons(await _latest_card(db_session)) == {}
    left = select(InteractionState.id).where(InteractionState.kind == confirm.KIND)
    assert await db_session.scalar(left) is None


# ---- 批量写操作：连续失败暂停后继续 ----


@pytest.mark.usefixtures("small_trial")
async def test_failures_before_carrying_on_do_not_pause_the_batch_again(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    batch_system: FakeBusinessSystem,  # noqa: F811
) -> None:
    """连续失败 10 项暂停、点了继续：从继续那一刻重新数，又连续失败满 10 项才再停。"""
    trial = [f"S{i}" for i in range(5)]
    skus = [
        *trial,
        *(f"DOWN-A{i}" for i in range(10)),
        *(f"DOWN-B{i}" for i in range(3)),
        "T1",
        *(f"DOWN-C{i}" for i in range(10)),
        "T2",
    ]
    bot, task, state = await batch_writes.confirmed(client, app, db_session, db_engine, *skus)

    async def carry_on() -> list[str]:
        await batch_writes.click(db_session, db_engine, bot, task, state.id, batches.GO)
        await batch_writes.run_all(db_session, db_engine)
        return await batch_writes.statuses(db_session)

    # 先试跑 5 项，确认没问题后继续，直到第一次连续失败 10 项。
    await batch_writes.run_all(db_session, db_engine)
    assert await carry_on() == ["ok"] * 5 + ["http_error"] * 10 + ["pending"] * 15
    # 继续之后先失败 3 项，不停；之后又连续失败 10 项才再停一次。
    expected = ["ok"] * 5 + ["http_error"] * 13 + ["ok"] + ["http_error"] * 10
    assert await carry_on() == [*expected, "pending"]
    paused = (await batch_writes.updates(db_session))[-1]
    assert paused["header"]["title"]["content"] == "连续 10 项没有成功，已暂停"
    assert await carry_on() == [*expected, "ok"]
