"""知识库：同一批条目清两遍、同一次运行通知两遍，都只算一次。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import Bot, KnowledgeItem, OutboxItem, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.kb import notify, runner
from tests.integration.overlap import alongside, uncommitted
from tests.integration.test_kb_runner import (
    NOW,
    items,
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    seed,
    seed_admins,
)


async def test_an_item_already_purged_is_not_purged_again(
    db_engine: AsyncEngine,
    model: Any,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    gone, other, *_ = [item.id for item in await items(db_engine) if item.status != "purged"]
    assert await runner.purge_items(factory, store, [gone]) == 1
    report = await runner.cleanup(factory, store, NOW + timedelta(minutes=10))
    assert report is not None and report["status"] == "ok"

    # Wiki 已经清干净：再点一次不算又清了一条，也不再起一轮清除。
    assert await runner.purge_items(factory, store, [gone]) == 0
    assert (await runner.status(factory, store))["purge_pending"] is False
    # 和新的一条一起提交，只数新的。
    assert await runner.purge_items(factory, store, [gone, other]) == 1
    assert (await runner.status(factory, store))["purge_pending"] is True


async def test_two_managers_purging_one_item_together_count_it_once(
    db_engine: AsyncEngine,
    model: Any,  # noqa: F811
) -> None:
    store = await seed(db_engine)
    factory = make_session_factory(db_engine)
    await runner.run(factory, store, NOW)
    target = (await items(db_engine))[0].id
    async with uncommitted(db_engine) as first:
        await first.execute(
            update(KnowledgeItem).where(KnowledgeItem.id == target).values(status="purged", text="")
        )
        count, _ = await alongside(
            db_engine, first, lambda _: runner.purge_items(factory, store, [target])
        )
    assert count == 0


async def test_one_run_is_reported_once_to_each_administrator(db_engine: AsyncEngine) -> None:
    """通知已发、进度没记下时会再走一遍：同一次运行每人只收到一份，下一次运行另发。"""
    store = await seed(db_engine)
    await seed_admins(db_engine)
    factory = make_session_factory(db_engine)
    async with factory() as session:
        amy = User(login_name="amy", display_name="Amy", role="ai_committee", source="sync")
        session.add(amy)
        await session.flush()
        session.add(UserIdentity(user_id=amy.id, platform="feishu", platform_user_id="amy"))
        await session.commit()
        bot = (await session.scalars(select(Bot).order_by(Bot.created_at).limit(1))).one()

    async def review(run_id: int) -> None:
        report = {"status": "needs_review", "compiled": 1}
        await notify.review(
            factory, store, bot, report, run_id=run_id, mode="daily", day="2026-11-29", now=NOW
        )

    async def received() -> list[str]:
        async with factory() as session:
            rows = await session.scalars(select(OutboxItem).where(OutboxItem.kind == "notify"))
            return sorted(row.target["platform_user_id"] for row in rows)

    await review(7)
    await review(7)
    assert await received() == ["amy", "u_admin"]
    await review(8)
    assert await received() == ["amy", "amy", "u_admin", "u_admin"]
