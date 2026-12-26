"""助理的设置、转录交接、旧目录清理撞上另一处正在写的同一行：后到的看到先提交的结果，不重做、不盖掉。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import keys, retired_dirs, sealed, settings, transcripts
from coreman.core.db.models import AssistantTranscript
from coreman.core.db.session import make_session_factory
from coreman.core.timeutils import utcnow
from tests.fakes.runtime_node import add_node
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.held_back import settle
from tests.integration.lifecycle_helpers import CIPHER, FakeNode, pool_relay
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_assistant_retired_dirs import retired, rows
from tests.integration.test_assistant_transcripts import BLOB, start

pytestmark = pytest.mark.usefixtures("assistant_master")


async def test_a_directory_being_removed_is_left_to_whoever_started(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """换主期间两个看护进程同时清理：正在删的那个不再发一次，也不挡着后面的。"""
    node, arrived, go = FakeNode(), asyncio.Event(), asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        out = await node(*args, **kwargs)
        if len(node.calls) == 1:
            arrived.set()
            await go.wait()
        return out

    monkeypatch.setattr(retired_dirs, "call_agent", slow)
    relay = await pool_relay(db_session)
    await retired(db_session, relay, "/srv/pa/first")
    await retired(db_session, relay, "/srv/pa/second")
    factory, now = make_session_factory(db_engine), utcnow() + timedelta(seconds=1)
    jobs = [asyncio.create_task(retired_dirs.tick(factory, CIPHER, now))]
    try:
        async with asyncio.timeout(15):
            await arrived.wait()
            jobs.append(asyncio.create_task(retired_dirs.tick(factory, CIPHER, now)))
            await settle(db_engine, jobs[1])
            assert jobs[1].done(), "被别人正在删的那一条挡住了"
            go.set()
            counts = await asyncio.gather(*jobs)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    assert [one["assistant_dirs_removed"] for one in counts] == [1, 1]
    paths = sorted(payload["working_dir"] for _, payload in node.calls)
    assert paths == ["/srv/pa/first", "/srv/pa/second"]
    assert await rows(db_session) == []


async def test_first_reads_of_the_settings_at_once_share_one_row(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await seed_assistant(db_session)
    await db_session.commit()

    async def read(session: AsyncSession) -> str:
        return (await settings.get(session, bot.id)).timezone

    async with uncommitted(db_engine) as first:
        (await settings.get(first, bot.id)).timezone = "America/New_York"
        await first.flush()
        found, waited = await alongside(db_engine, first, read)
    assert waited and found == "America/New_York"


async def test_a_chat_cannot_land_in_both_lists_from_two_saves_at_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    await settings.get(db_session, bot.id)
    await db_session.commit()

    async def ignore(session: AsyncSession) -> str | None:
        # 这边在保存之前已经读过一遍设置：核对时要用锁住之后重读的，不能用手里这份。
        before = await settings.get(session, bot.id)
        assert not before.focus_chats_enc
        try:
            await settings.update(session, bot.id, now=utcnow(), ignored_chats=["oc_team"])
        except settings.SettingsError as exc:
            await session.rollback()
            return exc.code
        return None

    async with uncommitted(db_engine) as first:
        await settings.update(first, bot.id, now=utcnow(), focus_chats=["oc_team"])
        refused, _ = await alongside(db_engine, first, ignore)
    assert refused == "chat_in_both_lists"
    async with make_session_factory(db_engine)() as session:
        shown = settings.view(await settings.get(session, bot.id), utcnow())
    assert (shown["focus_chats"], shown["ignored_chats"]) == (["oc_team"], [])


async def test_a_transcript_sent_twice_at_once_is_kept_from_the_first(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """节点没等到回答又交了一次、这次什么都没带：先到的那份不能被清掉。"""
    bot, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    node = await add_node(db_session)
    _, plan = await start(db_session, bot, node.id)
    handed = {"node_id": node.id, "transfer": plan.transfer}
    async with uncommitted(db_engine) as first:
        assert await transcripts.upload(first, **handed, status="ok", data=BLOB) == "stored"
        again, waited = await alongside(
            db_engine,
            first,
            lambda session: transcripts.upload(session, **handed, status="empty", data=b""),
        )
    # 要等先到的有了结果才能说对不上号：先到的万一没存成，这一份还得顶上。
    assert waited and again == "stale"
    _, following = await start(db_session, bot, node.id)
    assert following.restore is True
    got = await transcripts.download(db_session, node_id=node.id, transfer=following.transfer)
    assert got == BLOB


async def test_a_turn_starting_while_the_last_transcript_is_saved_resumes_it(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    node = await add_node(db_session)
    info, plan = await start(db_session, bot, node.id)
    async with uncommitted(db_engine) as first:
        await transcripts.upload(
            first, node_id=node.id, transfer=plan.transfer, status="ok", data=BLOB
        )
        (resumed, following), _ = await alongside(
            db_engine, first, lambda session: start(session, bot, node.id)
        )
    assert resumed.relay_session_id == info.relay_session_id and following.restore is True
    found = list(await db_session.scalars(select(AssistantTranscript.session_id)))
    assert found == [info.relay_session_id]
