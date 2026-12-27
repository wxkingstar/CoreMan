"""盯消息正读到一半（或条目正被装进一轮）时，所有者改了范围、关了消息或停用了助理：
等那边提交再改，两边写的都留着，不把已经不要的捡回来。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import chat_guard, settings, watch
from coreman.core.assistants import watch_inbox as inbox
from coreman.core.assistants.watch_grade import Level
from coreman.core.db.models import AssistantInbox, AssistantWatch
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.integration.held_back import Pause, release, settle, uncommitted
from tests.integration.overlap import alongside
from tests.integration.test_assistant_watch_inbox import item, owned, rows
from tests.integration.watch_helpers import (
    FakeFeishuApi,
    Hit,
    Watched,
    assistant,
    inbox_rows,
    install,
    ms,
    primed,
    tick,
    watch_row,
)

pytestmark = pytest.mark.usefixtures("assistant_master")
LI = {"chat_id": "oc_li", "chat_mode": "p2p"}
TEAM = {"chat_id": "oc_team", "name": "项目群", "chat_mode": "group"}
Change = Callable[[AsyncSession], Awaitable[Any]]


def base_time() -> datetime:
    return utcnow().replace(microsecond=0)


def after(base: datetime, seconds: float) -> datetime:
    return base + timedelta(seconds=seconds)


async def while_reading(
    engine: AsyncEngine, api: FakeFeishuApi, path: str, now: datetime, change: Change
) -> None:
    """一轮轮询停在调用飞书 `path` 时做 `change`；等它停在锁上（或漏了锁、自己做完）再放行。"""
    pause = Pause()

    async def before(hit: Hit) -> None:
        if hit.path == path and not pause.reached.is_set():
            pause.reached.set()
            await pause.go.wait()

    async def second() -> None:
        async with make_session_factory(engine)() as session:
            await change(session)
            await session.commit()

    api.before = before
    polling = asyncio.create_task(tick(make_session_factory(engine), now))
    changing: asyncio.Task[None] | None = None
    try:
        async with asyncio.timeout(15):
            await pause.reached.wait()
            changing = asyncio.create_task(second())
            await settle(engine, changing)
            pause.go.set()
            counts = await polling
            await changing
        assert counts["assistant_watch_polled"] == 1
    finally:
        for job in (polling, changing):
            if job is not None:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        api.before = None


async def boxed(session: AsyncSession, who: Watched) -> set[str]:
    return {str(row.message_id) for row in await inbox_rows(session, who)}


@pytest.mark.parametrize("change", ["unignore", "manage_all"])
async def test_changing_the_scope_during_a_round_keeps_what_that_round_read(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    before: dict[str, Any] = {"ignored_chats": ["oc_team"]}
    then: dict[str, Any] = {"ignored_chats": []}
    if change == "manage_all":
        before = {"chat_scope": "listed", "managed_chats": ["oc_li"]}
        then = {"chat_scope": "all"}
    await settings.update(db_session, who.bot.id, now=base, **before)
    await db_session.commit()
    await primed(db_session, who, base)
    api.chats = [LI, TEAM]
    api.say("oc_li", "om_li", after(base, 10))
    api.say("oc_team", "om_unwanted", after(base, 12))
    moment = after(base, 40)
    await while_reading(
        db_engine,
        api,
        "/im/v1/messages",
        after(base, 30),
        lambda session: settings.update(session, who.bot.id, now=moment, **then),
    )
    assert await boxed(db_session, who) == {"om_li"}
    # 一直盯着的会话从那一轮读到的地方接着读；刚放回来的从改的那一刻读起。
    api.hits.clear()
    api.say("oc_li", "om_li_next", after(base, 50))
    api.say("oc_team", "om_wanted", after(base, 55))
    await tick(make_session_factory(db_engine), after(base, 120))
    assert int(api.read("oc_li")[0].params["start_time"]) == ms(after(base, 10)) // 1000
    assert await boxed(db_session, who) == {"om_li", "om_li_next", "om_wanted"}


@pytest.mark.parametrize(
    ("change", "state"),
    [(watch.forget, "idle"), (watch.stop, "stopped")],
    ids=["forget", "stop"],
)
async def test_turning_the_watch_off_during_its_first_round_leaves_nothing_behind(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Any,
    state: str,
) -> None:
    """第一轮正要记下起点与会话顺序：关掉之后都不能留着，否则以后再开会把中间这段倒进来。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    db_session.add(AssistantWatch(bot_id=who.bot.id, next_poll_at=base))
    await db_session.commit()
    api.chats = [LI]
    await while_reading(
        db_engine, api, "/im/v1/chats", base, lambda session: change(session, who.bot.id)
    )
    row = await watch_row(db_session, who)
    assert (row.state, row.cursor_enc) == (state, {})
    assert not row.head_enc


@pytest.mark.parametrize(
    ("change", "code"),
    [(watch.forget, "messages_off"), (watch.stop, "stopped")],
    ids=["forget", "stop"],
)
async def test_what_the_last_round_collected_is_dropped_when_the_watch_goes_off(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Any,
    code: str,
) -> None:
    """关掉时那一轮还没入箱：等它提交之后再作废，它刚收进来的那条也不会再交给助理。"""
    api = install(monkeypatch)
    who = await assistant(db_session)
    base = base_time()
    await primed(db_session, who, base)
    api.chats = [LI]
    api.say("oc_li", "om_last", after(base, 10))
    await while_reading(
        db_engine,
        api,
        "/im/v1/messages",
        after(base, 30),
        lambda session: change(session, who.bot.id),
    )
    found = [
        (row.message_id, row.status, row.void_code) for row in await inbox_rows(db_session, who)
    ]
    assert found == [("om_last", "void", code)]


async def test_two_schedulers_enrolling_at_once_give_each_assistant_one_row(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch)
    first, second = await assistant(db_session, "a"), await assistant(db_session, "b")
    now = base_time()
    factory = make_session_factory(db_engine)
    async with uncommitted(db_engine) as gate:
        # 另一个 scheduler 刚登记了第一位，还没提交。
        gate.add(AssistantWatch(bot_id=first.bot.id, next_poll_at=after(now, 3600)))
        await gate.flush()
        [counts] = await release(db_engine, gate, asyncio.create_task(tick(factory, now)))
    assert not isinstance(counts, BaseException), counts
    assert await db_session.scalar(select(func.count()).select_from(AssistantWatch)) == 2
    assert (await watch_row(db_session, first)).next_poll_at == after(now, 3600)
    assert (await watch_row(db_session, second)).state == "idle"


UNTIL = timedelta(minutes=10)


async def _hold(session: AsyncSession, bot_id: uuid.UUID) -> int:
    return await inbox.hold_chat(session, bot_id, "oc_li", utcnow() + UNTIL)


async def _void_messages(session: AsyncSession, bot_id: uuid.UUID) -> int:
    return await inbox.void_messages(session, bot_id, "messages_off")


async def _void_unmanaged(session: AsyncSession, bot_id: uuid.UUID) -> int:
    row = await settings.get(session, bot_id)
    row.chat_scope = "listed"
    return await inbox.void_unmanaged(session, bot_id, chat_guard.rules_of(row))


@pytest.mark.parametrize("taken", ["in_flight", "delivered"])
@pytest.mark.parametrize(
    "act", [_hold, _void_messages, _void_unmanaged], ids=["hold", "off", "unmanaged"]
)
async def test_an_item_being_taken_into_a_turn_is_left_to_that_turn(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    act: Callable[[AsyncSession, uuid.UUID], Awaitable[int]],
    taken: str,
) -> None:
    bot_id = await owned(db_session)
    await settings.get(db_session, bot_id)
    for mid in ("om_taken", "om_waiting"):
        await inbox.add(
            db_session, bot_id, item(mid), Level.IMMEDIATE, owner_open_id="ou", hold_until=None
        )
    await db_session.commit()
    values = {"delivered_task_id": 7} if taken == "in_flight" else {"status": "delivered"}
    async with uncommitted(db_engine) as gate:
        await gate.execute(
            update(AssistantInbox).where(AssistantInbox.message_id == "om_taken").values(**values)
        )
        changed, waited = await alongside(db_engine, gate, lambda session: act(session, bot_id))
    assert waited and changed == 1
    first, second = await rows(db_session, bot_id)
    expected = "pending" if taken == "in_flight" else "delivered"
    assert (first.status, first.void_code, first.level, first.hold_until) == (
        expected,
        None,
        "immediate",
        None,
    )
    assert (second.level if act is _hold else second.status) == ("hold" if act is _hold else "void")


@pytest.mark.parametrize(
    ("act", "touched"),
    [
        (_hold, {"message"}),
        (_void_messages, {"message", "owner_said"}),
        (_void_unmanaged, {"message", "owner_said", "approval_todo"}),
    ],
    ids=["hold", "off", "unmanaged"],
)
async def test_only_the_right_kinds_of_this_assistant_are_touched(
    db_session: AsyncSession,
    act: Callable[[AsyncSession, uuid.UUID], Awaitable[int]],
    touched: set[str],
) -> None:
    """两位助理在同一个会话里都有没交回的条目；没有会话的提醒不归任何会话管，一直留着。"""
    mine, other = await owned(db_session), await owned(db_session)
    for bot_id in (mine, other):
        await settings.get(db_session, bot_id)
        for kind in ("message", "owner_said", "approval_todo"):
            await inbox.add(
                db_session,
                bot_id,
                item(f"om_{kind}"),
                Level.IMMEDIATE,
                owner_open_id="ou",
                hold_until=None,
                kind=kind,
            )
        db_session.add(AssistantInbox(bot_id=bot_id, kind="reminder", level="immediate"))
    await db_session.commit()
    assert await act(db_session, mine) == len(touched)
    await db_session.commit()

    async def changed(bot_id: uuid.UUID) -> set[str]:
        found = await rows(db_session, bot_id)
        return {row.kind for row in found if (row.status, row.level) != ("pending", "immediate")}

    assert await changed(mine) == touched
    assert await changed(other) == set()
