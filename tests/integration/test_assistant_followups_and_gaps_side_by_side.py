"""待跟进与缺口撞上别处正在做的改动：进展都留下，关了的不再被动到，同一个缺口只登记一条。"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import followups, gaps, owner_feedback
from coreman.core.assistants.approvals import service
from coreman.core.db.models import AssistantApproval, AssistantFollowup, AssistantGap, Bot
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.delivery_helpers import ready
from tests.integration.first_writer import meanwhile, uncommitted

pytestmark = pytest.mark.usefixtures("assistant_master")
OLD = datetime(2026, 11, 2, tzinfo=UTC)
TODAY = date(2026, 11, 13)


async def item(session: AsyncSession, bot: Bot, title: str = "回复李四") -> AssistantFollowup:
    """一条未结的待跟进，上次进展在很久以前。"""
    row = await followups.add(session, bot.id, category="promised", title=title)
    await session.execute(
        update(AssistantFollowup).where(AssistantFollowup.id == row.id).values(progress_at=OLD)
    )
    await session.commit()
    return row


async def current(engine: AsyncEngine, bot: Bot, seq: int) -> AssistantFollowup:
    async with make_session_factory(engine)() as session:
        return await followups.get(session, bot.id, seq)


def approval(bot: Bot, **kw: object) -> AssistantApproval:
    return AssistantApproval(
        bot_id=bot.id,
        tool="feishu_im_send_message",
        args_enc={"abstract": "私聊 → 李四", "calls": []},
        args_hash=uuid.uuid4().hex,
        request_hash=uuid.uuid4().hex,
        channel="p2p",
        external_id=f"cm-pa-{uuid.uuid4().hex}",
        expires_at=utcnow() + timedelta(hours=72),
        **kw,
    )


async def turned_down(session: AsyncSession, external_id: str) -> service.Decided:
    """所有者拒绝了这张审批单。"""
    return await service.decide(
        session,
        approval_id="ap-1",
        external_id=external_id,
        status="rejected",
        reason=None,
        decided_at=None,
    )


async def _more_progress(session: AsyncSession, bot: Bot) -> object:
    return await followups.progress(session, bot.id, 1, "报价也到了", today=TODAY, nudged=True)


async def _owner_adds(session: AsyncSession, bot: Bot) -> object:
    return await owner_feedback.supplement(session, bot.id, 1, "报价也到了", today=TODAY)


@pytest.mark.parametrize(
    ("act", "added"),
    [
        (_more_progress, "报价也到了"),
        (_owner_adds, f"{owner_feedback.SUPPLEMENT_PREFIX}报价也到了"),
    ],
    ids=["another_progress", "owner_adds"],
)
async def test_two_progress_notes_written_together_are_both_kept(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    act: Callable[[AsyncSession, Bot], Awaitable[object]],
    added: str,
) -> None:
    """助理记进展时又来了一条进展，或所有者正好补充了一句：两行都在。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    async with uncommitted(db_engine) as first:
        await followups.progress(first, bot.id, 1, "李四回话了", today=TODAY)
        _, waited = await meanwhile(db_engine, first, lambda s: act(s, bot))
    assert waited
    row = await current(db_engine, bot, 1)
    assert row.notes_enc == "[2026-11-13] 李四回话了\n[2026-11-13] " + added


async def test_a_followup_closed_from_two_places_keeps_the_first_outcome(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """所有者说不用办了，助理同时报办完：先到的「不再需要」算数。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    async with uncommitted(db_engine) as first:
        await followups.close(first, bot.id, 1, dropped=True, code="not_needed")
        _, waited = await meanwhile(db_engine, first, lambda s: followups.close(s, bot.id, 1))
    assert waited
    row = await current(db_engine, bot, 1)
    assert (row.status, row.close_code) == ("dropped", "not_needed")


async def test_a_gap_is_not_recorded_for_a_followup_being_closed(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """助理报缺口时那件事正好被关掉：告诉它已经关了，不留下没有事可办的缺口。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)

    async def report(session: AsyncSession) -> str:
        try:
            _, said = await gaps.report(
                session, bot.id, kind="other", key="orders", need="查订单", followup_seqs=[1]
            )
        except followups.FollowupError as exc:
            await session.rollback()
            return exc.code
        return said

    async with uncommitted(db_engine) as first:
        await followups.close(first, bot.id, 1)
        assert await meanwhile(db_engine, first, report) == ("followup_closed", True)
    count = select(func.count()).select_from(AssistantGap).where(AssistantGap.bot_id == bot.id)
    assert await db_session.scalar(count) == 0


async def test_declining_a_gap_that_was_just_solved_is_refused(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """缺口刚开通，所有者同时点了「不开」：告诉他已经解决，缺口仍算解决。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    await gaps.report(
        db_session, bot.id, kind="cloud_product", key="slb", need="改白名单", followup_seqs=[1]
    )
    await db_session.commit()

    async def decline(session: AsyncSession) -> str:
        try:
            return (await gaps.decline(session, bot.id, 1)).status
        except gaps.GapError as exc:
            await session.rollback()
            return exc.code

    async with uncommitted(db_engine) as first:
        assert len(await gaps.resolve(first, bot.id, "cloud_product", {"slb": 1})) == 1
        assert await meanwhile(db_engine, first, decline) == ("gap_resolved", True)
    found = await db_session.execute(
        select(AssistantGap.status, AssistantGap.declined_at).where(AssistantGap.bot_id == bot.id)
    )
    assert found.tuples().all() == [("resolved", None)]


async def _gap_declined(session: AsyncSession, bot: Bot) -> Callable[[AsyncSession], Awaitable]:
    await gaps.report(
        session, bot.id, kind="cloud_product", key="slb", need="改白名单", followup_seqs=[1]
    )
    await session.execute(
        update(AssistantFollowup).where(AssistantFollowup.bot_id == bot.id).values(progress_at=OLD)
    )
    return lambda s: gaps.decline(s, bot.id, 1)


async def _approval_decided(session: AsyncSession, bot: Bot) -> Callable[[AsyncSession], Awaitable]:
    row = approval(bot, followup_id=(await followups.get(session, bot.id, 1)).id)
    session.add(row)
    external_id = row.external_id
    return lambda s: turned_down(s, external_id)


@pytest.mark.parametrize("prepare", [_gap_declined, _approval_decided])
async def test_news_arriving_as_a_followup_is_closed_leaves_the_closed_one_alone(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    prepare: Callable[[AsyncSession, Bot], Awaitable[Callable[[AsyncSession], Awaitable]]],
) -> None:
    """缺口不开了、审批单有了决定时，那件事正好被关掉：不再算它有新进展。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    news = await prepare(db_session, bot)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        closed = await followups.close(first, bot.id, 1)
        closed_at = closed.updated_at
        _, waited = await meanwhile(db_engine, first, news)
    assert waited
    row = await current(db_engine, bot, 1)
    assert (row.status, row.progress_at, row.updated_at) == ("done", OLD, closed_at)


async def test_a_snoozed_followup_closed_on_its_day_does_not_come_back(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """推后的那件事到了回看日，所有者刚好把它办完：不能又冒出来。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    await followups.snooze(db_session, bot.id, 1, TODAY, today=TODAY - timedelta(days=1))
    await db_session.commit()

    async def due(session: AsyncSession) -> list[int]:
        return [row.seq for row in await followups.due(session, bot.id, TODAY)]

    async with uncommitted(db_engine) as first:
        await followups.close(first, bot.id, 1)
        listed, waited = await meanwhile(db_engine, first, due)
    assert waited and listed == []
    assert (await current(db_engine, bot, 1)).status == "done"


async def test_linking_an_approval_while_it_is_being_decided(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """合单正在落决定，助理同时把其中一项改挂到另一项所在的那件事：两边都办成，不互相卡住。"""
    bot, _ = await ready(db_session)
    kept, moved = await item(db_session, bot), await item(db_session, bot, "发报价")
    batch = uuid.uuid4()
    rows = [approval(bot, followup_id=x.id, batch_id=batch) for x in (kept, moved)]
    db_session.add_all(rows)
    await db_session.commit()
    ids, external_id, kept_id = [r.id for r in rows], rows[0].external_id, kept.id

    async with uncommitted(db_engine) as first:
        # 决定先锁住单上的各项，再刷新它们所挂的事。
        await first.execute(
            select(AssistantApproval.id).where(AssistantApproval.id.in_(ids)).with_for_update()
        )
        _, waited = await meanwhile(
            db_engine,
            first,
            lambda s: followups.link_approval(s, bot.id, 1, ids[1]),
            finish=lambda s: turned_down(s, external_id),
        )
    assert waited
    db_session.expire_all()
    found = [await db_session.get(AssistantApproval, x) for x in ids]
    assert [(r.status, r.followup_id) for r in found if r] == [("rejected", kept_id)] * 2


@pytest.mark.parametrize(
    ("key", "outcome", "labels"),
    [
        ("orders", "updated", {"orders": "G001"}),
        ("stock", "created", {"orders": "G001", "stock": "G002"}),
    ],
)
async def test_gaps_reported_together_get_one_record_each(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    key: str,
    outcome: str,
    labels: dict[str, str],
) -> None:
    """同一个缺口两处同时报只有一条，后到的并进去；不同的缺口各有各的编号。"""
    bot, _ = await ready(db_session)
    await item(db_session, bot)
    await item(db_session, bot, "查库存")

    async def report(session: AsyncSession, name: str, seq: int) -> str:
        _, said = await gaps.report(
            session,
            bot.id,
            kind="business_system",
            key=name,
            need=f"查 {name}",
            followup_seqs=[seq],
        )
        return said

    async with uncommitted(db_engine) as first:
        assert await report(first, "orders", 1) == "created"
        said, waited = await meanwhile(db_engine, first, lambda s: report(s, key, 2))
    assert waited and said == outcome
    found = await db_session.execute(
        select(AssistantGap.key, AssistantGap.seq).where(AssistantGap.bot_id == bot.id)
    )
    assert {k: gaps.label(seq) for k, seq in found.tuples()} == labels
    holders = await db_session.scalars(
        select(AssistantFollowup.gap_id)
        .where(AssistantFollowup.bot_id == bot.id)
        .execution_options(populate_existing=True)
    )
    assert len(set(holders)) == len(labels)
