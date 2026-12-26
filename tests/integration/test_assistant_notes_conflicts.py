"""知识库同时被两边写：后到的一方看到先提交的结果，不互相覆盖；平台记打回意见时遇到冲突会重试。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import feedback, notes
from coreman.core.assistants.approvals import service
from coreman.core.db.models import AssistantApproval, Bot
from coreman.core.db.session import make_session_factory
from tests.integration.approval_helpers import assistant_turn
from tests.integration.assistant_helpers import raw
from tests.integration.test_assistant_approval_followup_link import _approval
from tests.integration.test_assistant_notes import COUNT, assistant
from tests.integration.test_assistant_notes_tools import call
from tests.integration.test_assistant_undecryptable import _corrupt

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
PATH = "人/李四.md"
Work = Callable[[AsyncSession], Awaitable[Any]]


async def _stopped_on_a_lock(engine: AsyncEngine, job: asyncio.Task[Any]) -> None:
    """等到后到的那一方停在数据库的锁上；没停就结束了说明两边根本没有排队。"""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with make_session_factory(engine)() as probe:
        while not await probe.scalar(waiting):
            await probe.rollback()
            assert not job.done(), "后到的一方没有等先到的提交"
            await asyncio.sleep(0.01)


async def overlapped(engine: AsyncEngine, first: Work, second: Work) -> Any:
    """`first` 写完还没提交时 `second` 开始写；`first` 提交后返回 `second` 的结果（已提交）。

    `second` 被知识库拒绝时返回那个错误。
    """
    factory = make_session_factory(engine)

    async def late() -> Any:
        async with factory() as session:
            try:
                out = await second(session)
            except notes.NotesError as exc:
                return exc
            await session.commit()
            return out

    async with asyncio.timeout(15), factory() as early:
        await first(early)
        job = asyncio.create_task(late())
        try:
            await _stopped_on_a_lock(engine, job)
            await early.commit()
            return await job
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)


async def body_of(session: AsyncSession, bot: Bot, path: str = PATH) -> str:
    page = await notes.read(session, bot.id, path)
    assert page is not None
    return page.body


def writing(bot: Bot, body: str, *, path: str = PATH, version: int = 0) -> Work:
    return lambda session: notes.write(
        session, bot.id, path, body=body, summary="", version=version
    )


async def test_two_writes_of_the_same_version_do_not_overwrite_each_other(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    await writing(bot, "原来的内容")(db_session)
    await db_session.commit()
    late = await overlapped(
        db_engine, writing(bot, "所有者改的", version=1), writing(bot, "助理改的", version=1)
    )
    assert isinstance(late, notes.NotesError)
    assert late.payload() == {"error": "version_conflict", "current_version": 2}
    page = await notes.read(db_session, bot.id, PATH)
    assert page is not None and (page.body, page.version) == ("所有者改的", 2)


async def test_two_new_pages_at_the_same_path_leave_the_first_one(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    late = await overlapped(db_engine, writing(bot, "先建的"), writing(bot, "后建的"))
    assert isinstance(late, notes.NotesError)
    assert late.payload() == {"error": "page_exists", "current_version": 1}
    assert await body_of(db_session, bot) == "先建的"


async def test_the_page_limit_holds_when_two_pages_are_added_together(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notes, "MAX_PAGES", 1)
    bot, _ = await assistant(db_session)
    late = await overlapped(
        db_engine, writing(bot, "甲", path="a.md"), writing(bot, "乙", path="b.md")
    )
    assert isinstance(late, notes.NotesError) and late.code == "too_many_pages"
    assert await raw(db_session, COUNT, bot=bot.id) == 1


async def test_two_edits_of_different_places_are_both_kept(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    await writing(bot, "电话：旧\n地址：旧址")(db_session)
    await db_session.commit()
    late = await overlapped(
        db_engine,
        lambda session: notes.edit(session, bot.id, PATH, old="电话：旧", new="电话：新"),
        lambda session: notes.edit(session, bot.id, PATH, old="地址：旧址", new="地址：新址"),
    )
    assert isinstance(late, notes.Entry) and late.version == 3
    assert await body_of(db_session, bot) == "电话：新\n地址：新址"


async def test_a_rename_also_fixes_links_in_a_page_written_at_the_same_time(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _ = await assistant(db_session)
    await writing(bot, "采购")(db_session)
    await db_session.commit()
    late = await overlapped(
        db_engine,
        writing(bot, "负责人 [[李四]]", path="项目.md"),
        lambda session: notes.rename(session, bot.id, PATH, "人/老李.md"),
    )
    assert not isinstance(late, notes.NotesError)
    entry, relinked = late
    assert (entry.path, relinked) == ("人/老李.md", ["项目.md"])
    assert await body_of(db_session, bot, "项目.md") == "负责人 [[老李]]"


async def test_a_page_pinned_at_the_same_time_is_not_deleted_without_the_owner(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """所有者不在场的那一轮不能删置顶页：它动手时这一页正被置顶，也算。"""
    bot, _ = await assistant(db_session)
    await writing(bot, "每次都要看的规矩")(db_session)
    await db_session.commit()
    late = await overlapped(
        db_engine,
        lambda session: notes.write(
            session, bot.id, PATH, body="每次都要看的规矩", summary="", version=1, pinned=True
        ),
        lambda session: notes.delete(session, bot.id, PATH, owner_present=False),
    )
    assert isinstance(late, notes.NotesError) and late.code == "pin_requires_owner"
    page = await notes.read(db_session, bot.id, PATH)
    assert page is not None and page.pinned


async def test_links_of_a_shared_page_name_give_candidates(db_session: AsyncSession) -> None:
    _, _, owner = await assistant_turn(db_session)
    await call(db_session, owner, "notes_write", path="人/李四.md", body="同事", summary="")
    await call(db_session, owner, "notes_write", path="客户/李四.md", body="客户", summary="")
    await call(
        db_session, owner, "notes_write", path="项目.md", body="找 [[客户/李四]]", summary=""
    )
    # 两页都叫这个名字：让助理挑，不替它认定是哪一页。
    for name in ("[[李四]]", "李四"):
        out = await call(db_session, owner, "notes_links", path=name)
        assert out == {"error": "ambiguous_name", "candidates": ["人/李四.md", "客户/李四.md"]}
    # 写全路径就是那一页。
    out = await call(db_session, owner, "notes_links", path="[[客户/李四]]")
    assert (out["path"], out["linked_from"]) == ("客户/李四.md", ["项目.md"])
    out = await call(db_session, owner, "notes_links", path="人/李四.md")
    assert (out["path"], out["linked_from"]) == ("人/李四.md", [])


def _opinions(body: str) -> list[str]:
    return [entry.split("意见：")[1].strip() for entry in feedback.split(body)[1]]


async def _edited(session: AsyncSession, bot_id: uuid.UUID) -> None:
    await notes.edit(session, bot_id, feedback.PATH, old="第一条", new="第一条（改过）")


async def _created(session: AsyncSession, bot_id: uuid.UUID) -> None:
    await feedback.record(session, bot_id, what="群聊 → 项目群", reason="同时记的")


async def _deleted(session: AsyncSession, bot_id: uuid.UUID) -> None:
    await notes.edit(session, bot_id, feedback.PATH, old="第一条", new="马上就删")
    assert await notes.delete(session, bot_id, feedback.PATH)


@pytest.mark.parametrize(
    ("meanwhile", "expected"),
    [
        (_edited, ["新意见", "第一条（改过）"]),
        (_created, ["新意见", "同时记的"]),
        (_deleted, ["新意见"]),
    ],
    ids=["edited", "created", "deleted"],
)
async def test_feedback_is_recorded_once_on_top_of_a_change_made_meanwhile(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    meanwhile: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
    expected: list[str],
) -> None:
    """所有者打回稿子的同时意见页正被改动：按改动后的样子重来，两边的字都在。"""
    bot, _ = await assistant(db_session)
    if meanwhile is not _created:
        assert await feedback.record(db_session, bot.id, what="私聊 → 李四", reason="第一条")
        await db_session.commit()
    recorded = await overlapped(
        db_engine,
        lambda session: meanwhile(session, bot.id),
        lambda session: feedback.record(session, bot.id, what="私聊 → 王五", reason="新意见"),
    )
    assert recorded is True
    page = await notes.read(db_session, bot.id, feedback.PATH)
    assert page is not None and page.pinned
    assert _opinions(page.body) == expected


async def _rejected(session: AsyncSession, row: AssistantApproval) -> None:
    await service.decide(
        session,
        approval_id="ap-1",
        external_id=row.external_id,
        status="rejected",
        reason="太硬，改客气点",
        decided_at=None,
    )
    await session.commit()


async def _pending(session: AsyncSession, bot: Bot) -> AssistantApproval:
    row = _approval(bot.id, approval_id="ap-1")
    session.add(row)
    await session.commit()
    return row


async def test_a_rejection_stands_when_the_opinion_cannot_be_written(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """数据库出错写不了意见页：只丢这条意见，拒绝本身照样生效。"""
    bot, _, _ = await assistant_turn(db_session)
    row = await _pending(db_session, bot)
    factory = make_session_factory(db_engine)
    async with factory() as busy, factory() as session:
        # 别处占着这位助理知识库的写锁不放，这边等不到：数据库报锁超时。
        await notes.write(busy, bot.id, "a.md", body="占着", summary="")
        await session.execute(text("SET LOCAL lock_timeout = '50ms'"))
        await _rejected(session, row)
        await busy.commit()
    await db_session.refresh(row)
    assert (row.status, row.reason_enc) == ("rejected", "太硬，改客气点")
    assert await notes.read(db_session, bot.id, feedback.PATH) is None


async def test_a_rejection_stands_when_the_opinion_page_cannot_be_read(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """意见页的密文坏了：同样只丢这条意见。"""
    bot, _, _ = await assistant_turn(db_session)
    assert await feedback.record(db_session, bot.id, what="私聊 → 李四", reason="第一条")
    row = await _pending(db_session, bot)
    token = str(await raw(db_session, "SELECT body_enc FROM assistant_pages"))
    broken = _corrupt(token)
    await db_session.execute(text("UPDATE assistant_pages SET body_enc = :t"), {"t": broken})
    await db_session.commit()
    async with make_session_factory(db_engine)() as session:
        await _rejected(session, row)
    await db_session.refresh(row)
    assert (row.status, row.reason_enc) == ("rejected", "太硬，改客气点")
    assert await raw(db_session, "SELECT body_enc FROM assistant_pages") == broken
