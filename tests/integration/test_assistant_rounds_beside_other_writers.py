"""助理的冷启动、口吻页、菜单与每日整理同时被两处推进：后到的看得到先到的结果，不重做、不盖掉。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.assistants import bot_menu, cold_start, compiling, jobs, voice
from coreman.core.assistants.kinds import COLD_START_KIND
from coreman.core.db.models import AssistantJob, AssistantSettings, OutboxItem
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.lifecycle_helpers import CIPHER, FakeMessenger
from tests.integration.lockstep import at_once
from tests.integration.overlap import alongside, uncommitted
from tests.integration.shift_helpers import say, tasks_of, working
from tests.integration.test_assistant_cold_start import started
from tests.integration.test_assistant_cold_start_fallbacks import (
    NOW,
    Outage,
    asked,
    begun,
    row_of,
)
from tests.integration.watch_helpers import FakeFeishuApi, Hit, Watched, assistant, install

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


async def held(session: AsyncSession, bot_id: Any) -> AssistantSettings:
    """先到的那一处：锁住这位助理的设置行。"""
    row = await session.get(AssistantSettings, bot_id, with_for_update=True)
    assert row is not None
    return row


# 冷启动 ----------------------------------------------------------------------------------------


async def test_the_last_answer_given_at_the_deadline_is_not_turned_into_a_timeout(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """满 24 小时的那一刻所有者正提交最后一题：算做完，不算超时；循环不等他，先推进别人。"""
    install(monkeypatch)
    who = await begun(db_session, "a", "hours", minutes_ago=24 * 60 + 1)
    other = await begun(db_session, "b", "people")
    factory = make_session_factory(db_engine)
    async with uncommitted(db_engine) as first:
        row = await held(first, who.bot.id)
        await cold_start.answer(first, who.bot, row, "hours", {"hours": [cold_start.ALWAYS]}, NOW)
        counts, waited = await alongside(
            db_engine, first, lambda _s: cold_start.tick(factory, CIPHER, NOW)
        )
    assert (counts, waited) == ({"asked": 1}, False)
    row = await row_of(db_session, who)
    assert (row.cold_start_outcome, row.cold_start_done_at) == ("completed", NOW)
    assert await asked(db_session, who) == ["done"]
    assert await asked(db_session, other) == ["people"]


async def test_pushing_one_back_does_not_delay_what_another_process_just_advanced(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """这个进程推进时断了库，另一个进程刚把同一位推进到第一题：不能再把他往后推十分钟。"""
    install(monkeypatch)
    who = await begun(db_session, "a", "voice", minutes_ago=2)
    other = await begun(db_session, "b", "people")
    factory = make_session_factory(db_engine)
    # 取名单成功，推进第一位时连不上，随后恢复。
    outage: Any = Outage(factory, after=1, times=1)
    async with uncommitted(db_engine) as first:
        await cold_start.skip(first, who.bot, await held(first, who.bot.id), "voice", NOW)
        counts, waited = await alongside(
            db_engine, first, lambda _s: cold_start.tick(outage, CIPHER, NOW)
        )
    assert (counts, waited) == ({"failed": 1, "asked": 1}, False)
    assert await asked(db_session, who) == [] and await asked(db_session, other) == ["people"]
    # 几秒后的下一轮就问第一题。
    assert await cold_start.tick(factory, CIPHER, NOW + timedelta(seconds=5)) == {"asked": 1}
    assert await asked(db_session, who) == ["people"]


async def test_skipping_just_as_it_times_out_is_answered_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """循环刚判了超时、还没提交，所有者发来「跳过」：结束的话只说一遍。"""
    bot, _ = await started(db_session)
    async with uncommitted(db_engine) as first:
        assert await cold_start.complete(first, bot, await held(first, bot.id), "timeout", utcnow())
        _, waited = await alongside(
            db_engine, first, lambda _s: say(db_engine, db_session, bot, "跳过")
        )
    assert waited
    sent = await db_session.scalars(
        select(OutboxItem.id).where(
            OutboxItem.bot_id == bot.id, OutboxItem.dedupe_key.like("assistant-cold-start:%")
        )
    )
    assert len(list(sent)) == 1
    # 已经定下的结局不被改写。
    row = await db_session.get(AssistantSettings, bot.id, populate_existing=True)
    assert row is not None and row.cold_start_outcome == "timeout"


# 重新生成口吻页 ----------------------------------------------------------------------------------


async def talkative(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[Watched, FakeFeishuApi]:
    """最近自己发过足够多消息的所有者。"""
    api = install(monkeypatch)
    who = await assistant(session)
    api.chats = [{"chat_id": "oc_team", "name": "报价群", "chat_mode": "group"}]
    for n in range(voice.MIN_MESSAGES):
        at = utcnow() - timedelta(minutes=10 + n)
        api.say("oc_team", f"om_{n}", at, sender=who.open_id, text=f"收到，我下午看一下 {n}")
    return who, api


async def regenerate(factory: async_sessionmaker[AsyncSession], who: Watched, now: datetime) -> str:
    """点一次「重新生成」，返回页面据以提示的结果。"""
    try:
        await cold_start.regenerate_voice(factory, CIPHER, who.bot.id, now)
    except cold_start.VoiceError as exc:
        return exc.code
    except ConnectionError:
        return "database_away"
    return "queued"


async def test_regenerating_twice_at_once_reads_and_queues_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, _ = await talkative(db_session, monkeypatch)
    factory, now = make_session_factory(db_engine), utcnow()
    results = await at_once(
        db_engine,
        select(AssistantSettings.bot_id).where(AssistantSettings.bot_id == who.bot.id),
        *(regenerate(factory, who, now + timedelta(milliseconds=n)) for n in range(2)),
    )
    assert results == ["queued", "regenerate_in_progress"]
    assert len(await tasks_of(db_session, who.bot, COLD_START_KIND)) == 1
    # 被挡下的那次没读飞书，不算一次尝试。
    row = await row_of(db_session, who)
    assert len(row.voice_attempts) == 1 and row.voice_regenerating_at is None


async def test_a_failed_regeneration_does_not_clear_the_mark_of_the_next_one(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读得太久、标记已过期，又断了库；收尾清标记时另一个请求正在立新的：新的要留着。"""
    who, api = await talkative(db_session, monkeypatch)
    now = utcnow()
    # 过门槛、读飞书各开一次会话都成功，排任务那次连不上，清标记时恢复了。
    outage: Any = Outage(make_session_factory(db_engine), after=2, times=1)
    async with uncommitted(db_engine) as first:

        async def another_request(_hit: Hit) -> None:
            api.before = None
            await first.execute(
                update(AssistantSettings)
                .where(AssistantSettings.bot_id == who.bot.id)
                .values(voice_regenerating_at=now)
            )

        api.before = another_request
        result, _ = await alongside(
            db_engine,
            first,
            lambda _s: regenerate(outage, who, now - cold_start.REGENERATE_STALE * 2),
        )
    assert result == "database_away"
    assert (await row_of(db_session, who)).voice_regenerating_at == now
    # 那个请求还在读：再点仍被告知正在进行。
    assert await regenerate(make_session_factory(db_engine), who, now) == "regenerate_in_progress"


async def test_a_failed_regeneration_clears_its_own_mark_even_if_the_row_is_busy(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """断库没排上，清标记时别处正改着这位助理的别的设置：等它改完再清，所有者马上能再点一次。"""
    who, api = await talkative(db_session, monkeypatch)
    now = utcnow()
    outage: Any = Outage(make_session_factory(db_engine), after=2, times=1)
    async with uncommitted(db_engine) as first:

        async def another_change(_hit: Hit) -> None:
            api.before = None
            await first.execute(
                update(AssistantSettings)
                .where(AssistantSettings.bot_id == who.bot.id)
                .values(bot_menu_retry_at=now)
            )

        api.before = another_change
        result, _ = await alongside(db_engine, first, lambda _s: regenerate(outage, who, now))
    assert result == "database_away"
    assert (await row_of(db_session, who)).bot_menu_retry_at == now
    assert await regenerate(make_session_factory(db_engine), who, now) == "queued"


# 菜单与每日整理 ----------------------------------------------------------------------------------


async def sync(session: AsyncSession, messenger: FakeMessenger, who: Watched) -> bool:
    # 同一个会话里早先读过这一行也一样：拿到锁之后要按最新的内容判断。
    seen = await session.get(AssistantSettings, who.bot.id)
    assert seen is not None
    return await bot_menu.sync_bot(
        session, messenger, who.bot.id, public_base_url="https://example.com"
    )


async def test_two_menu_syncs_overlapping_push_the_menu_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    who, messenger = await assistant(db_session), FakeMessenger()
    async with uncommitted(db_engine) as first:
        assert await sync(first, messenger, who)
        again, _ = await alongside(db_engine, first, lambda s: sync(s, messenger, who))
    assert again is False
    assert [(op, uid) for op, uid, _ in messenger.menus] == [("set", who.pid)]


async def test_a_menu_sync_during_a_pause_pushes_the_paused_menu(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """所有者正在暂停助理、还没提交：菜单要按暂停之后的样子下发，不能还带着「上下班」。"""
    who, messenger = await assistant(db_session), FakeMessenger()
    async with uncommitted(db_engine) as first:
        (await held(first, who.bot.id)).paused_at = utcnow()
        await first.flush()
        pushed, _ = await alongside(db_engine, first, lambda s: sync(s, messenger, who))
    assert pushed is True
    ((_, _, items),) = messenger.menus
    assert [item["name"] for item in items or []] == ["看板", "设置"]


@pytest.mark.parametrize("newest_first", [True, False])
async def test_overlapping_compiles_leave_the_window_at_the_newest(
    db_engine: AsyncEngine, db_session: AsyncSession, newest_first: bool
) -> None:
    """昨天那次整理拖到今天才收尾，正撞上今天这次：谁先谁后窗口都停在今天，活动不会再整理一遍。"""
    bot, _, prefs = await working(db_session)
    now = utcnow()
    done = []
    for at in (now - timedelta(minutes=5), now - timedelta(days=1)):
        row = await jobs.spawn(
            db_session, bot, title="整理", brief="整理", origin="system", report=False, now=now
        )
        row.status, row.created_at = "done", at
        done.append(row.id)
        await db_session.commit()
    if not newest_first:
        done.reverse()

    async def settle(session: AsyncSession, job_id: Any) -> bool:
        row = await session.get(AssistantJob, job_id)
        assert row is not None
        return await compiling.settle(session, row)

    async with uncommitted(db_engine) as first:
        assert await settle(first, done[0])
        moved, _ = await alongside(db_engine, first, lambda s: settle(s, done[1]))
    await db_session.refresh(prefs)
    assert (moved, prefs.compiled_at) == (not newest_first, now - timedelta(minutes=5))
