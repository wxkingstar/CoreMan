"""别处的改动还没提交时又来一次：确认提醒、清理文件、换实例后的存档、已批准的写操作只算一次。"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import s3_store
from coreman.core import session_states as states
from coreman.core.chat import interactions
from coreman.core.db.models import (
    CronJob,
    InboundEvent,
    SessionState,
    StoredObject,
    Task,
    UserReached,
    WorkTaskEvent,
)
from coreman.core.db.session import make_session_factory
from coreman.core.reminders import handle_request
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from tests.api import test_s3_store as objects
from tests.api import test_self_reminders as reminders
from tests.api import test_session_states as archives
from tests.api import test_systems_approved_writes as approved
from tests.api.test_systems_approved_writes import fake, storage
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.lockstep import at_once

# 沿用已批准写操作用例的夹具。
__all__ = ["fake", "storage"]


async def test_a_reminder_that_just_expired_cannot_be_confirmed(
    db_session: AsyncSession, db_engine: AsyncEngine, app: Any
) -> None:
    _, _, task = await reminders.direct(db_session, app, "两小时后提醒我检查接口")
    now = datetime.now(UTC)
    assert "确认提醒" in str(await handle_request(db_session, task, app.state.cipher, now=now))
    await reminders.set_text(db_session, task, "确认提醒")

    async def confirm(session: AsyncSession) -> str | None:
        mine = await session.get(Task, task.id)
        assert mine is not None
        almost = now + timedelta(minutes=4, seconds=59)
        return await handle_request(session, mine, app.state.cipher, now=almost)

    async with uncommitted(db_engine) as first:
        # 卡着点确认：巡检已把它记成过期，正要提交。
        assert await interactions.expire_due(first, now + timedelta(minutes=5, seconds=1)) == 1
        reply, _ = await meanwhile(db_engine, first, confirm)
    assert "没有待确认的有效提醒" in str(reply)
    assert await db_session.scalar(select(CronJob)) is None


async def test_confirming_a_reminder_moves_the_known_private_chat_here(
    db_session: AsyncSession, app: Any
) -> None:
    bot, user, task = await reminders.direct(db_session, app, "两小时后提醒我检查接口")
    # 以前在另一个私聊里跟它说过话。
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_before"))
    await db_session.commit()
    await handle_request(db_session, task, app.state.cipher)
    await reminders.set_text(db_session, task, "确认提醒")
    assert "已设置" in str(await handle_request(db_session, task, app.state.cipher))
    await db_session.commit()
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    assert event is not None
    reached = (
        await db_session.scalars(select(UserReached).execution_options(populate_existing=True))
    ).one()
    assert reached.platform_chat_id == event.chat_id != "oc_before"
    assert len((await db_session.scalars(select(CronJob))).all()) == 1


async def test_two_cleanups_delete_each_expired_file_once(
    api_settings: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bucket = objects.FakeS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: bucket)
    cfg = objects.config(api_settings)
    store, now = S3ObjectStore(cfg), utcnow()
    keys = []
    for name, at in (("a.txt", now), ("b.txt", now + timedelta(hours=5))):
        saved = await store.put(
            db_session, objects.source(), filename=name, content_type="text/plain", now=at
        )
        keys.append(store.object_key(saved))
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        assert await store.cleanup(first, now + timedelta(hours=25)) == 1
        count, waited = await meanwhile(
            db_engine,
            first,
            lambda session: S3ObjectStore(cfg).cleanup(session, now + timedelta(hours=31)),
        )
    # 后来的不等前一个，只清它没占着的那个。
    assert (count, waited) == (1, False)
    assert [item["Key"] for item in bucket.deleted] == keys
    assert (await db_session.scalars(select(StoredObject.id))).all() == []


def test_threads_starting_together_share_one_storage_client(
    api_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    building, arrived, go = threading.Event(), threading.Event(), threading.Event()
    built: list[object] = []
    lock = threading.Lock()

    class Watched:
        """后来的线程停在锁上时报到。"""

        def __enter__(self) -> None:
            if lock.locked():
                arrived.set()
            lock.acquire()

        def __exit__(self, *_: object) -> None:
            lock.release()

    def build(_self: S3ObjectStore, _process: str | None) -> object:
        built.append(object())
        mine = built[-1]
        (arrived if building.is_set() else building).set()
        assert go.wait(10)
        return mine

    monkeypatch.setattr(s3_store, "_CLIENTS", {})
    monkeypatch.setattr(s3_store, "_CLIENTS_LOCK", Watched())
    monkeypatch.setattr(S3ObjectStore, "_build", build)
    cfg = objects.config(api_settings)
    with ThreadPoolExecutor(2) as pool:
        try:
            one = pool.submit(S3ObjectStore(cfg).client)
            assert building.wait(10)
            two = pool.submit(S3ObjectStore(cfg).client)
            assert arrived.wait(10)
        finally:
            go.set()
        assert one.result(10) is two.result(10)
    assert len(built) == 1


async def test_a_replaced_runtime_cannot_store_a_session_that_is_moving(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, relay, sid, open_turn, call, _, row = await archives.setup(
        client, app, db_session, monkeypatch
    )
    spec = await open_turn()
    slot = (await call(spec, "upload", size=10)).json()["data"]
    S3ObjectStore(app.state.settings).client().objects[slot["url"].rsplit("put_object/", 1)[1]] = 10
    item = {"area": "project", "path": f"{sid}.jsonl", "size": 10}
    body = {
        "turn": spec["turn"],
        "base": 0,
        "full": True,
        "ttl_hours": 72,
        "files": [item],
        "blob": {
            "id": slot["id"],
            "size": 10,
            "sha256": "a" * 64,
            "writes": [{**item, "offset": 0}],
        },
    }
    async with uncommitted(db_engine) as first:
        elsewhere = uuid.uuid4()
        await open_turn_on(first, bot, relay, sid, elsewhere)
        late, _ = await meanwhile(db_engine, first, lambda _session: call(spec, "commit", **body))
    assert late.status_code == 410
    after = await row()
    assert after.relay_id == elsewhere and after.turn == 2
    assert (after.generation, after.blobs, after.stored_turn) == (0, [], 0)


async def open_turn_on(
    session: AsyncSession, bot: Any, relay: Any, sid: uuid.UUID, relay_id: uuid.UUID
) -> dict[str, Any]:
    return await states.open_turn(
        session,
        bot_id=bot.id,
        backend=relay.model_provider,
        relay_session_id=sid,
        relay_id=relay_id,
        ttl_hours=72,
        now=utcnow(),
    )


async def test_turns_opened_at_the_same_moment_get_their_own_number(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, relay, sid, open_turn, *_ = await archives.setup(client, app, db_session, monkeypatch)
    assert (await open_turn())["turn"] == 1

    async def another() -> int:
        async with make_session_factory(db_engine)() as session:
            spec = await open_turn_on(session, bot, relay, sid, relay.id)
            await session.commit()
            return int(spec["turn"])

    turns = await at_once(db_engine, select(SessionState), another(), another())
    # 轮次撞号的话，节点分不清存下的内容覆盖到了哪一轮。
    assert turns == [2, 3]
    assert await db_session.scalar(select(SessionState.turn)) == 3


async def test_an_approved_write_submitted_twice_at_once_runs_once(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
) -> None:
    bot, user, task, row = await approved._ready(client, app, db_session)
    event = await approved._approve(db_session, bot, user, task, row, [approved.listed("SKU-1")])
    auth = approved.bearer(app, task, user)
    # 占着那次批准：两次提交都走到要用它的地方才放开。
    outs = await at_once(
        db_engine,
        select(WorkTaskEvent).where(WorkTaskEvent.id == event.id),
        *(approved.call(client, auth, "systems_call", approved.draft("SKU-1")) for _ in range(2)),
    )
    assert sorted(out.get("status") == "pending_confirmation" for out in outs) == [False, True]
    assert len(approved.posts(fake)) == 1
