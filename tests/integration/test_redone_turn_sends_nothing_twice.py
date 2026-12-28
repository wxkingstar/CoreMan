"""一轮断了重做、或同一个标记来了两遍：主动发出的消息每件事只有一份，别的事各有各的。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import tasks
from coreman.core.db.models import OutboxItem, Task, TaskStream
from coreman.core.i18n.messages import msg
from coreman.runtime.worker.chat import steering
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes.fake_media import FakeMedia
from tests.fakes.fake_relay import FakeRelay, _text
from tests.integration.test_background_runs import feishu_task
from tests.integration.test_busy_merge import _age, _claim, _done, _row, _say
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_chat_handler_media import KEY, PNG, run_with_media
from tests.integration.test_reply_attachments import (
    FeishuUploads,
    Workspace,
    _answer,
    _bot,
    _files_sent,
)
from tests.integration.test_steering import (
    SteerRelay,
    _cards,
    _notices,
    _seed,
    _start,
    _tell,
    fast,  # noqa: F401 不等真实的轮询间隔
)
from tests.integration.worker_helpers import build_ctx, seed_bot


async def _redo(session: AsyncSession, task: Task) -> Task:
    """这一轮断了，放回队列又被认领。"""
    row = await _row(session, task)
    row.status, row.finished_at = "queued", None
    await session.execute(delete(TaskStream).where(TaskStream.task_id == task.id))
    await session.commit()
    again = await _claim(session)
    assert again is not None and again.id == task.id
    return again


async def test_a_long_turn_announces_it_is_done_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)

    async def finish_slowly(task: Task) -> None:
        relay = FakeRelay("normal")
        ctx = build_ctx(db_engine, task, relay_client_factory=lambda _r: relay.client())
        handler = ChatTaskHandler()
        handler.LONG_TASK_SECONDS = 0
        await handler.run(ctx)
        await ctx.chat_logs.drain(5)
        assert len(relay.requests) == 1

    for told, asked in enumerate(("导出订单", "再导出库存"), start=1):
        task = await chat_task(db_session, bot, asked)
        await finish_slowly(task)
        await finish_slowly(await _redo(db_session, task))
        notices = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "send"))
        texts = [item.payload["markdown"] for item in notices]
        # 秒数随机器快慢变，只认它前面那半句。
        said = msg("long_task_done").partition("{seconds}")[0]
        assert said and len(texts) == told and all(text.startswith(said) for text in texts)


async def test_each_linked_file_is_sent_once(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    FeishuUploads(monkeypatch)
    Workspace(monkeypatch, lambda root, path: True)
    bot = await _bot(db_session)
    for asked in ("导出订单", "再导出一次"):
        task = await feishu_task(db_session, bot, asked)
        # 不同目录里的同名文件是两份。
        links = "[订单](out/a.csv)、[库存](out/b.csv)、[上月订单](old/a.csv)"
        relay = _answer(monkeypatch, _text(f"好了：{links}"))
        await run(db_engine, task, relay)
        await run(db_engine, await _redo(db_session, task), relay)

    names = [item.payload["_file"]["name"] for item in await _files_sent(db_session)]
    assert names == ["a.csv", "b.csv", "a.csv"] * 2


async def test_each_stale_batch_is_asked_about_once(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """两个群里都有等太久的消息：各问各的一次；同一个群里下回又等太久，再问一次。"""
    bot, _, _ = await seed_bot(db_session)
    relay = FakeRelay("normal")
    batches = [("group", "现在什么进展"), ("other", "库存对了吗"), ("group", "推荐码也删除")]
    for chat, asked in batches:
        first = await _say(db_session, bot, "先做这个", chat=chat)
        waiting = await _say(db_session, bot, asked, chat=chat)
        await _age(db_session, waiting, 25)
        await _done(db_session, first)
        head = await _claim(db_session)
        assert head is not None and head.id == waiting.id
        await run(db_engine, head, relay)
        # 他说不做了，免得挡住这个群里后面的。
        await tasks.finish(db_session, head.id, status="cancelled", error_code="user_dropped")
        await db_session.commit()

    assert relay.requests == []
    cards = [
        (item.target["chat_id"], json.dumps(item.payload["card"], ensure_ascii=False))
        for item in sorted(await _cards(db_session), key=lambda one: one.id)
        if ":stale_hold:" in item.dedupe_key
    ]
    assert [chat for chat, _ in cards] == [chat for chat, _ in batches]
    assert all(asked in shown for (_, asked), (_, shown) in zip(batches, cards, strict=True))


class RepeatingRelay(SteerRelay):
    """「模型读到了」的标记每条都带回两遍。"""

    async def _frames(self) -> AsyncIterator[bytes]:
        async for frame in super()._frames():
            yield frame
            if b'"steered"' in frame:
                yield frame


async def _card_shown(session: AsyncSession, count: int, turn: asyncio.Task[None]) -> OutboxItem:
    """等到第 `count` 张「还没读到」的卡排好。"""
    async with asyncio.timeout(10):
        while len(cards := await _notices(session)) < count:
            assert not turn.done()
            await asyncio.sleep(0.01)
    return cards[-1]


async def test_a_card_is_settled_once_for_each_note_that_was_read(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一轮断了重做、又补了一句也一样：两张卡都要换掉。"""
    monkeypatch.setattr(steering, "NOTICE_SECONDS", 0.0)
    bot = await _seed(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    head = None
    for nth in (1, 2):
        relay = RepeatingRelay(wait=99)
        if head is None:
            head, turn = await _start(db_engine, db_session, relay, bot)
        else:
            again = await _redo(db_session, head)
            turn = asyncio.create_task(run(db_engine, again, relay))
            await asyncio.wait_for(relay.streaming.wait(), 10)
        await _tell(db_engine, db_session, bot, f"补充 {nth}")
        card = await _card_shown(db_session, nth, turn)
        card.status, card.payload = "sent", {**card.payload, "_feishu_message_id": f"om_{nth}"}
        await db_session.commit()
        relay.release.set()
        await asyncio.wait_for(turn, 10)

    updates = await db_session.scalars(
        select(OutboxItem)
        .where(OutboxItem.dedupe_key.endswith(":steer_read"))
        .order_by(OutboxItem.id)
    )
    assert [item.target["message_id"] for item in updates] == ["om_1", "om_2"]


async def test_a_note_still_unread_after_a_redo_is_not_explained_again(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(steering, "NOTICE_SECONDS", 0.0)
    notices: list[int] = []
    noticed = asyncio.Event()
    original = steering.Steering._notice

    async def counted(self: steering.Steering, task_id: int, message_id: str | None) -> None:
        await original(self, task_id, message_id)
        notices.append(task_id)
        noticed.set()

    monkeypatch.setattr(steering.Steering, "_notice", counted)

    async def told(task: Task) -> None:
        """这一轮发现 `task` 还没读到，去说了一声。"""
        await asyncio.wait_for(noticed.wait(), 10)
        noticed.clear()
        assert notices[-1] == task.id

    # 带图的补充重做时不会并进开头那段话，还是排着、再送一次。
    bot = await _seed(db_session, media=True)
    media = FakeMedia()
    image = {"type": "image", "ref": {"url": media.add("/p1", PNG, aeskey=KEY), "aeskey": KEY}}
    relay = SteerRelay(wait=99, reads=False)
    head, turn = await _start(db_engine, db_session, relay, bot, media=media)
    note = await _tell(db_engine, db_session, bot, parts=[image])
    await told(note)
    relay.release.set()
    await asyncio.wait_for(turn, 10)

    again = await _redo(db_session, head)
    relay = SteerRelay(wait=99, reads=False)
    turn = asyncio.create_task(run_with_media(db_engine, again, relay, media))
    await told(note)
    relay.release.set()
    await asyncio.wait_for(turn, 10)
    assert len(await _notices(db_session)) == 1

    # 还是这一轮，换一条补充：照样告诉他一声。
    await tasks.finish(db_session, note.id, status="cancelled", error_code="user_dropped")
    await db_session.commit()
    again = await _redo(db_session, head)
    relay = SteerRelay(wait=99, reads=False)
    turn = asyncio.create_task(run_with_media(db_engine, again, relay, media))
    await asyncio.wait_for(relay.streaming.wait(), 10)
    other = await _tell(db_engine, db_session, bot, "按仓库分")
    await told(other)
    relay.release.set()
    await asyncio.wait_for(turn, 10)
    keys = [item.payload["card"]["task_id"] for item in await _notices(db_session)]
    assert len(keys) == 2 and str(note.id) in keys[0] and str(other.id) in keys[1]
