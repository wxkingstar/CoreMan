"""从 Wiki 清除内容的那一轮出错：运行记录当场收尾、写明原因，要清的还记着，下次接着清。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.db.models import KnowledgeItem, KnowledgeRun
from coreman.core.db.session import make_session_factory
from coreman.core.kb import rounds, runner
from tests.integration.test_kb_runner import (
    LEAD_DIR,
    NOW,
    items,
    model,  # noqa: F401 假的模型
    node,  # noqa: F401 假的节点
    seed,
)


async def runs(engine: AsyncEngine) -> list[KnowledgeRun]:
    async with make_session_factory(engine)() as session:
        return list(await session.scalars(select(KnowledgeRun).order_by(KnowledgeRun.id)))


async def pending_purge(engine: AsyncEngine) -> tuple[runner.SettingsStore, KnowledgeItem]:
    """每日编译跑过一次，管理员要求清掉其中一条，还没清。"""
    store = await seed(engine)
    factory = make_session_factory(engine)
    assert (await runner.run(factory, store, NOW))["status"] == "ok"
    target = next(item for item in await items(engine) if item.source_ref == "T-1")
    assert await runner.purge_items(factory, store, [target.id]) == 1
    return store, target


@pytest.mark.parametrize("why", ["round", "node", "unexpected"])
async def test_a_failed_purge_is_closed_with_its_reason_and_can_be_run_again(
    db_engine: AsyncEngine,
    model,  # noqa: F811
    why: str,
) -> None:
    store, target = await pending_purge(db_engine)
    factory = make_session_factory(db_engine)
    wiki_files = model.node.files[LEAD_DIR]
    if why == "round":
        model.fail_with = rounds.RoundError("运行时报错：额度用完")
        reason = "运行时报错：额度用完"
    elif why == "node":
        # 节点断了：连 Wiki 都读不到，这一轮还没起就失败。
        del model.node.files[LEAD_DIR]
        reason = "Agent 连接失败（ConnectError）"
    else:
        model.fail_with, reason = RuntimeError("boom"), "RuntimeError"

    if why == "unexpected":
        # 没料到的错照样抛出去，让巡检记日志；但运行记录要先收好。
        with pytest.raises(RuntimeError, match="boom"):
            await runner.run_due(factory, store, NOW + timedelta(minutes=10))
    else:
        report = await runner.run_due(factory, store, NOW + timedelta(minutes=10))
        assert report is not None and report["mode"] == "purge"
        assert (report["status"], report["error"], report["purged"]) == ("failed", reason, 0)

    daily, failed = await runs(db_engine)
    assert (failed.mode, failed.status, failed.error) == ("purge", "failed", reason)
    assert failed.finished_at is not None
    shown = await runner.status(factory, store)
    # 管理员看得到失败和原因，也看得到还没清掉。
    assert (shown["runs"][0]["status"], shown["runs"][0]["error"]) == ("failed", reason)
    assert shown["purge_pending"] is True and f"K-{target.id}）" in wiki_files["docs/roles.md"]
    # 清除没成不算那天的每日编译没成。
    assert daily.status == "ok" and shown["last_run"]["status"] == "ok"

    # 不用等心跳判定失联：下一次巡检就接着清。
    model.fail_with, model.node.files[LEAD_DIR] = None, wiki_files
    again = await runner.run_due(factory, store, NOW + timedelta(minutes=20))
    assert again is not None and (again["status"], again["purged"]) == ("ok", 1)
    assert f"K-{target.id}）" not in wiki_files["docs/roles.md"]
    assert (await runner.status(factory, store))["purge_pending"] is False


async def test_a_failed_purge_does_not_hold_back_the_next_daily_run(
    db_engine: AsyncEngine,
    model,  # noqa: F811
) -> None:
    store, target = await pending_purge(db_engine)
    factory = make_session_factory(db_engine)
    model.fail_with = rounds.RoundError("运行时报错：节点离线")
    await runner.cleanup(factory, store, NOW + timedelta(minutes=10))
    model.fail_with = None

    daily = await runner.run(factory, store, NOW + timedelta(days=1))

    assert (daily["mode"], daily["status"], daily["purged"]) == ("daily", "ok", 1)
    assert f"K-{target.id}）" not in model.node.files[LEAD_DIR]["docs/roles.md"]
