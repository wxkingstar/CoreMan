"""摘要与下班整理的循环：换班重叠时不发两份、一位出错不挡别人；整理的窗口接着上次算；

汇报攒满了或内容密钥没了就拒绝。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.assistants import compiling, digest, followups, keys, report_tools, settings
from coreman.core.db.models import AssistantFollowup, AssistantReport, AssistantSettings, Bot
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal.policy import Scope
from coreman.core.timeutils import utcnow
from tests.integration.delivery_helpers import ready
from tests.integration.shift_helpers import working
from tests.integration.test_assistant_compile import after_work, compile_jobs
from tests.integration.test_assistant_digest import AFTERNOON, due_now, handover_scope, sent, texts
from tests.integration.watch_helpers import Watched, assistant

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
Factory = async_sessionmaker[AsyncSession]
Counts = dict[str, int]


class Held:
    """第一个进到这一步的循环做完它、停在提交之前：它的事务和行锁都还开着。"""

    def __init__(self, real: Callable[..., Awaitable[Any]]) -> None:
        self.real = real
        self.reached, self.release = asyncio.Event(), asyncio.Event()

    async def __call__(self, *args: Any) -> Any:
        result = await self.real(*args)
        if not self.reached.is_set():
            self.reached.set()
            await self.release.wait()
        return result


async def settled(factory: Factory, job: asyncio.Task[Any]) -> bool:
    """等到这个循环要么跑完、要么停在别人的锁上；返回是不是跑完了。"""
    async with factory() as probe:
        while not job.done():
            waiting = await probe.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await probe.rollback()
            if waiting:
                return False
            await asyncio.sleep(0.01)
    return True


async def overlap(
    factory: Factory,
    held: Held,
    older: Coroutine[Any, Any, Counts],
    newer: Coroutine[Any, Any, Counts],
) -> tuple[Counts, Counts, bool]:
    """旧进程做到一半、新进程也轮到同一位。返回两边的结果，以及新的有没有等旧的。"""
    first = asyncio.create_task(older)
    await asyncio.wait_for(held.reached.wait(), 10)
    second = asyncio.create_task(newer)
    try:
        done = await asyncio.wait_for(settled(factory, second), 10)
    finally:
        held.release.set()
    return await first, await second, not done


async def test_two_schedulers_overlapping_send_one_digest(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _ = await ready(db_session)
    await followups.add(db_session, bot.id, category="decide", title="选供应商")
    await due_now(db_session, bot, AFTERNOON)
    factory = make_session_factory(db_engine)
    held = Held(digest.send_digest)
    monkeypatch.setattr(digest, "send_digest", held)
    # 两边的时刻差一秒：出站的去重键带着秒数，挡不住第二份。
    first, second, waited = await overlap(
        factory,
        held,
        digest.tick(factory, AFTERNOON),
        digest.tick(factory, AFTERNOON + timedelta(seconds=1)),
    )
    (card,) = await sent(db_session, bot)
    assert "选供应商" in texts(card.payload["card"])
    assert (first["assistant_digests_sent"], second["assistant_digests_sent"]) == (1, 0)
    # 两边确实重叠过：新的那个等过旧的放开这一行。
    assert waited


async def test_two_schedulers_overlapping_compile_the_day_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, prefs = await working(db_session)
    later = await after_work(db_session, bot, prefs)
    factory = make_session_factory(db_engine)
    held = Held(compiling.step)
    monkeypatch.setattr(compiling, "step", held)
    first, second, waited = await overlap(
        factory,
        held,
        compiling.tick(factory, later),
        compiling.tick(factory, later + timedelta(seconds=1)),
    )
    # 正被别处锁着的这一位直接跳过，不停下来等：后面还有别的助理。
    assert (first, second, waited) == ({"queued": 1}, {}, False)
    assert len(await compile_jobs(db_session, bot)) == 1


async def prefs_of(session: AsyncSession, who: Watched) -> AssistantSettings:
    row = await session.get(AssistantSettings, who.bot.id, populate_existing=True)
    assert row is not None
    return row


async def off_shift(session: AsyncSession, who: Watched, worked_on: date) -> None:
    """`worked_on` 那天上过班、有一件事、现在下班了。"""
    prefs = await settings.get(session, who.bot.id)
    prefs.worked_on, prefs.shift_override = worked_on, "off"
    await followups.add(session, who.bot.id, category="remind", title="周五交报价")
    await session.commit()


async def test_one_unreadable_assistant_does_not_stop_the_others(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    pair = [await assistant(db_session, tag) for tag in ("a", "b")]
    # 循环按编号一位一位来：让排在前面的那位出错。
    broken, fine = sorted(pair, key=lambda who: who.bot.id)
    # 数据被写坏：公元元年一月一日的零点换不成 UTC。
    await off_shift(db_session, broken, date.min)
    now = utcnow()
    today = settings.local_today(await prefs_of(db_session, fine), now)
    await off_shift(db_session, fine, today)
    factory = make_session_factory(db_engine)
    assert await compiling.tick(factory, now) == {"failed": 1, "queued": 1}
    assert await compile_jobs(db_session, broken.bot) == []
    assert len(await compile_jobs(db_session, fine.bot)) == 1
    # 出错的那位没有被记成整理过：数据修好之后还会补上。
    assert (await prefs_of(db_session, broken)).compiled_on is None
    (await prefs_of(db_session, broken)).worked_on = today
    await db_session.commit()
    assert await compiling.tick(factory, now) == {"queued": 1}
    assert len(await compile_jobs(db_session, broken.bot)) == 1


async def changed(session: AsyncSession, bot: Bot, title: str, at: datetime) -> str:
    """一条在 `at` 那一刻记下、之后没再动过的待跟进；返回它的编号。"""
    row = await followups.add(session, bot.id, category="remind", title=title)
    await session.execute(
        update(AssistantFollowup)
        .where(AssistantFollowup.id == row.id)
        .values(created_at=at, updated_at=at)
    )
    return followups.label(row.seq)


@pytest.mark.parametrize("already_compiled", [False, True])
async def test_the_next_compile_picks_up_where_the_last_one_ended(
    db_session: AsyncSession, already_compiled: bool
) -> None:
    """昨天没整理成，昨天的事留给今天；整理过的不再重复。"""
    bot, _, prefs = await working(db_session, shift="off")
    now = utcnow()
    midnight = settings.next_midnight(prefs, now) - timedelta(days=1)
    yesterday = await changed(db_session, bot, "昨天的事", midnight - timedelta(hours=3))
    today = await changed(db_session, bot, "今天的事", now)
    prefs.worked_on = settings.local_today(prefs, now)
    prefs.compiled_on = prefs.worked_on - timedelta(days=2)
    # 上一次整理成功的时刻：在昨天那件事之后，或两天之前。
    prefs.compiled_at = midnight - (
        timedelta(hours=1) if already_compiled else timedelta(days=1, hours=5)
    )
    await db_session.commit()
    later = now + timedelta(seconds=1)
    assert await compiling.step(db_session, bot, prefs, later) == "queued"
    await db_session.commit()
    (job,) = await compile_jobs(db_session, bot)
    assert f"{today} · remind · 新增" in job.brief_enc
    assert (yesterday in job.brief_enc) is not already_compiled


async def report(session: AsyncSession, scope: Scope, said: str) -> dict[str, Any]:
    out = await report_tools.dispatch(session, None, scope, "assistant_report", {"text": said})
    await session.commit()
    return out


async def waiting(session: AsyncSession, bot: Bot) -> int:
    """还没发给所有者的汇报条数。"""
    found = await session.scalar(
        select(func.count(AssistantReport.id)).where(
            AssistantReport.bot_id == bot.id, AssistantReport.sent_at.is_(None)
        )
    )
    return int(found or 0)


async def test_unsent_reports_are_capped_until_a_digest_goes_out(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(digest, "MAX_UNSENT", 2)
    bot, owner = await ready(db_session)
    scope = await handover_scope(db_session, bot, owner)
    # 名额按助理各算各的：别人攒满了不影响这一位。
    other = await assistant(db_session, "b")
    db_session.add_all([AssistantReport(bot_id=other.bot.id, text_enc="已对账") for _ in range(2)])
    await db_session.commit()
    for said in ("已回复李四", "已约好周五"):
        assert (await report(db_session, scope, said))["status"] == "recorded"
    refused = await report(db_session, scope, "已归档合同")
    assert refused == {"error": "too_many_reports", "limit": 2}
    assert await waiting(db_session, bot) == 2
    prefs = await settings.get(db_session, bot.id)
    assert await digest.send_digest(db_session, bot, prefs, AFTERNOON)
    await db_session.commit()
    # 发出去的不再占名额。
    assert (await report(db_session, scope, "已归档合同"))["status"] == "recorded"
    assert await waiting(db_session, bot) == 1


async def test_without_the_content_key_a_report_is_refused(db_session: AsyncSession) -> None:
    bot, owner = await ready(db_session)
    scope = await handover_scope(db_session, bot, owner)
    await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    assert (await report(db_session, scope, "已回复李四"))["error"] == "content_locked"
    assert await waiting(db_session, bot) == 0
