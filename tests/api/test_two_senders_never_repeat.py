"""两个进程同时在发（发布交接、一段执行被误判失联后又补排一段）：每一条、每一项只发出一次。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import outbox
from coreman.core.db.models import Task
from coreman.core.db.session import make_session_factory
from coreman.core.systems_catalog import batch, proxy
from coreman.runtime.worker.systems_batch_cards import SystemsBatchRunHandler
from tests.api import test_systems_batch_writes as batches
from tests.api.test_systems_batch_writes import fake, storage
from tests.integration.lockstep import TIMEOUT
from tests.integration.worker_helpers import build_ctx, seed_bot

# 沿用批量写用例的夹具。
__all__ = ["fake", "storage"]


async def test_two_gateways_never_claim_the_same_message(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, _ = await seed_bot(db_session)
    queued = [
        await outbox.add(
            db_session,
            bot_id=bot.id,
            platform="wecom",
            kind="send",
            dedupe_key=key,
            target={"chat_id": "c"},
            payload={"markdown": key},
        )
        for key in ("77:send:final", "77:card:0", "78:send:final")
    ]
    await db_session.commit()
    first, card, other = (item.id for item in queued if item is not None)
    factory = make_session_factory(db_engine)
    async with factory() as old, factory() as new:
        # 新网关领消息时不等旧网关：真等上了就在这里报锁超时。
        await new.execute(text("SET LOCAL lock_timeout = '1s'"))
        claimed = await outbox.claim_next(old, bot_id=bot.id)
        assert claimed is not None and claimed.id == first
        # 旧网关领了还没提交：新网关跳过它，也不抢发同一组里排在它后面的卡片。
        taken = await outbox.claim_next(new, bot_id=bot.id)
        assert taken is not None and taken.id == other
        assert await outbox.claim_next(new, bot_id=bot.id) is None
        await new.commit()
        await outbox.mark_sent(old, first)
        await old.commit()
        # 旧网关发完了那条，后面的卡片才轮到，同样只给一边。
        after = await outbox.claim_next(old, bot_id=bot.id)
        assert after is not None and after.id == card
        assert await outbox.claim_next(new, bot_id=bot.id) is None
        await old.commit()


async def test_a_batch_sends_each_item_once_while_two_stretches_overlap(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, user, task = await batches.turn(db_session, app)
    skus = [f"SKU-{n}" for n in range(1, 7)]
    await batches.submit(client, app, task, user, batches.lines(*(batches.row(s) for s in skus)))
    assert await batches.release(app, task)
    state = await batches.state_of(db_session)
    clicked = await batches.click(db_session, db_engine, bot, task, state.id, "confirm")
    assert clicked == "systems_batch_started"
    build, receive = proxy.build, fake.routes[("POST", "/api/stock/documents")]
    picked, go_on, others_sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> Any:
        """第一段选中第 1 项之后卡住，还没来得及记「正在发送」。"""
        if not picked.is_set():
            picked.set()
            await go_on.wait()
        return await build(*args, **kwargs)

    def received(request: Any) -> Any:
        reply = receive(request)
        if len(fake.sent) == len(skus) - 1:
            others_sent.set()
        return reply

    monkeypatch.setattr(proxy, "build", held)
    fake.routes[("POST", "/api/stock/documents")] = received

    async def stretch() -> None:
        async with make_session_factory(db_engine)() as session:
            queued = await session.scalar(
                select(Task).where(Task.kind == batch.RUN_KIND, Task.status == "queued")
            )
            assert queued is not None
            queued.status = "running"
            await session.commit()
        await SystemsBatchRunHandler().run(build_ctx(db_engine, queued))

    running = [asyncio.create_task(stretch())]
    try:
        async with asyncio.timeout(TIMEOUT):
            await picked.wait()
            # 平台把卡住的这一段当成失联，补排了一段；它其实还活着。
            async with make_session_factory(db_engine)() as session:
                await session.execute(
                    update(Task).where(Task.kind == batch.RUN_KIND).values(status="failed")
                )
                await session.commit()
                assert await batch.revive(session, batch.utcnow()) == 1
                await session.commit()
            running.append(asyncio.create_task(stretch()))
            # 补排的一段跳过被占着的第 1 项，先把其余的发完。
            await others_sent.wait()
            go_on.set()
            await asyncio.gather(*running)
    finally:
        for run in running:
            run.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    assert sorted(item["sku"] for item in fake.sent) == skus
    # 第 1 项的结果由先前那一段写回，没有哪一项被当成没执行。
    assert await batches.statuses(db_session) == ["ok"] * len(skus)
